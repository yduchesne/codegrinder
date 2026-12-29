"""Test-only public CLI child for fixture workflow checkpoint/cancellation tests.

The child executes the ordinary public ``cli.main`` entry point under the
test's prewritten public configuration, roadmap, guide and supplemental
prompts.  Its only fault-injection point wraps the existing attempt-update
callback immediately before VERIFY admission is persisted: it proves the
current VERIFY attempt's fixture operation is READY with an unlaunched
workload, writes a private one-shot boundary marker, then delivers SIGINT to
itself.  It never constructs a private WorkflowContext, fabricates state or
substitutes for the installed coding agent or fixture provider.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import signal
import stat
import sys
import time
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
for _extra in (_ROOT / "src", _ROOT / "tests", _ROOT / "scripts"):
    if str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from fixture_child_diagnostics import (  # noqa: E402
    emit_child_diagnostic,
    emit_child_return,
)

from fixture_e2e_schema import (  # noqa: E402
    FIXTURE_ERROR_CODES,
    WORKFLOW_STAGES,
    parse_workflow_stop_code,
    workflow_attempt_id_valid,
)

from codegrinder import cli, engine  # noqa: E402
from codegrinder.fixture_lifecycle import FixtureStore  # noqa: E402

OUTPUT_LIMIT = 32 * 1024
MARKER_LIMIT = 1024
BOUNDARY = "before_verify_admission"
_SIGNAL_FAULT = "signal_before_verify_admission"


class _BoundedBuffer:
    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._text = ""
        self._truncated = False

    def write(self, value: object) -> int:
        text = value if isinstance(value, str) else str(value)
        combined = self._text + text
        if len(combined) > self._limit:
            self._truncated = True
            self._text = combined[-self._limit:]
        else:
            self._text = combined
        return len(text)

    def flush(self) -> None:
        return None

    def text(self) -> str:
        return self._text

    def truncated(self) -> bool:
        return self._truncated


def _state_indicators(
    roadmap_arg: str,
) -> tuple[Path | None, str | None, str | None]:
    try:
        repo = Path(os.path.realpath(cli._repo_root()))
        roadmap = Path(roadmap_arg).expanduser().resolve()
        state_dir = cli.state_directory(repo, roadmap)
        data = json.loads((state_dir / "state.json").read_text(encoding="utf-8"))
    except Exception:
        return None, None, None
    if not isinstance(data, dict):
        return None, None, None
    prs = data.get("prs")
    entry = prs.get("P1") if isinstance(prs, dict) else None
    if not isinstance(entry, dict):
        return state_dir, None, None
    execution = entry.get("execution")
    stage = None
    attempt_id = None
    if isinstance(execution, dict):
        candidate = execution.get("stage")
        if isinstance(candidate, str) and candidate in WORKFLOW_STAGES:
            stage = candidate
        candidate = execution.get("id")
        if workflow_attempt_id_valid(candidate):
            attempt_id = candidate
    if stage is None:
        candidate = entry.get("stage")
        if isinstance(candidate, str) and candidate in WORKFLOW_STAGES:
            stage = candidate
    return state_dir, stage, attempt_id


def parse_cli_error_code(output: str) -> str | None:
    """Extract only an exact allowlisted prefix from ordinary CLI output."""
    for line in output.splitlines():
        stripped = line.strip()
        for prefix in ("STOP: ", "StepExecutionError: ", "VERIFY: "):
            if not stripped.startswith(prefix):
                continue
            token = stripped[len(prefix):].split(":", 1)[0].strip()
            if not token:
                continue
            token = token.split()[0]
            if token in FIXTURE_ERROR_CODES:
                return token
    return None


def _write_boundary_marker(destination: Path, payload: dict[str, object]) -> None:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    encoded = raw.encode("utf-8")
    if len(encoded) > MARKER_LIMIT:
        raise AssertionError("boundary marker exceeds its byte bound")
    if not destination.is_absolute():
        raise AssertionError("boundary marker path must be absolute")
    parent_path = destination.parent
    try:
        parent = os.open(
            os.fspath(parent_path),
            os.O_RDONLY
            | getattr(os, "O_DIRECTORY", 0)
            | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        raise AssertionError("boundary marker directory is unavailable") from None
    try:
        info = os.fstat(parent)
        if (
            not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise AssertionError("boundary marker directory is not private")
        try:
            os.stat(destination.name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise AssertionError("boundary marker already exists")
        descriptor = os.open(
            destination.name,
            os.O_WRONLY
            | os.O_CREAT
            | os.O_EXCL
            | getattr(os, "O_NOFOLLOW", 0),
            0o600,
            dir_fd=parent,
        )
        try:
            os.fchmod(descriptor, 0o600)
            offset = 0
            while offset < len(encoded):
                offset += os.write(descriptor, encoded[offset:])
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.fsync(parent)
    finally:
        os.close(parent)


def _install_pre_verify_fault(marker: Path) -> None:
    original = engine.DefaultOrchestrator._update_attempt
    fired = False

    def update(self, pid: str, **fields):
        nonlocal fired
        if (
            not fired
            and isinstance(fields.get("fixture_verify_admission"), dict)
            and fields.get("fixture_verify_admission", {}).get("operation_id")
            is not None
        ):
            record = self.entry(pid).get("execution")
            attempt_id = record.get("id") if isinstance(record, dict) else None
            admission = fields.get("fixture_verify_admission")
            if not (
                isinstance(record, dict)
                and record.get("status") == "RUNNING"
                and record.get("stage") == "VERIFY"
                and record.get("launch_state") in (None, "NOT_STARTED")
                and record.get("process") is None
                and isinstance(attempt_id, str)
                and attempt_id
                and isinstance(admission, dict)
                and admission.get("operation_id") == attempt_id
            ):
                raise AssertionError("pre-VERIFY attempt guard failed")
            try:
                operation = FixtureStore(self.state_dir).read_operation(attempt_id)
            except Exception:
                operation = None
            if not (
                isinstance(operation, dict)
                and operation.get("operation_id") == attempt_id
                and operation.get("pr_id") == pid
                and operation.get("stage") == "VERIFY"
                and operation.get("phase") == "READY"
                and operation.get("workload")
                == {"launched": False, "process": None}
            ):
                raise AssertionError("pre-VERIFY fixture operation guard failed")
            payload = {
                "version": 1,
                "boundary": BOUNDARY,
                "pr_id": pid,
                "attempt_id": attempt_id,
                "stage": "VERIFY",
                "operation_id": attempt_id,
                "operation_phase": "READY",
                "workload_launched": False,
            }
            _write_boundary_marker(marker, payload)
            fired = True
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(30)
            raise AssertionError("pre-VERIFY interruption was not delivered")
        return original(self, pid, **fields)

    engine.DefaultOrchestrator._update_attempt = update  # type: ignore[method-assign]


def _install_publication_sentinel(destination: Path) -> None:
    def publish(self, pr, wt, branch):
        try:
            destination.write_text("PUBLISHED\n", encoding="utf-8")
        except OSError:
            pass
        raise engine.publication.PublicationError(
            "QUALIFICATION_PUBLICATION_REACHED"
        )

    engine.DefaultOrchestrator.publish = publish  # type: ignore[method-assign]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--roadmap", required=True)
    parser.add_argument("--guide", required=True)
    parser.add_argument("--diagnostic-file", default="")
    parser.add_argument("--invocation-id", default="")
    parser.add_argument("--invocation-fixtures", default="")
    parser.add_argument(
        "--fault", choices=("none", _SIGNAL_FAULT), default="none",
    )
    parser.add_argument("--marker", default="")
    parser.add_argument("--publication-sentinel", default="")
    parser.add_argument("--fixtures", default=None)
    parser.add_argument("--ordinary-run", action="store_true")
    args = parser.parse_args(argv)

    if args.ordinary_run and (
        args.fault != "none" or args.fixtures is not None
    ):
        return 2
    if args.fault == _SIGNAL_FAULT:
        if not args.marker:
            return 2
        _install_pre_verify_fault(Path(args.marker))
    if args.publication_sentinel:
        _install_publication_sentinel(Path(args.publication_sentinel))

    if args.ordinary_run:
        command = [
            "run", "--conf", args.config,
            "-r", args.roadmap, "-g", args.guide,
        ]
    else:
        command = [
            "run", "--pr", "P1", "--conf", args.config,
            "-r", args.roadmap, "-g", args.guide,
        ]
    if args.fixtures is not None:
        command.extend(["--fixtures", args.fixtures])
    stdout = _BoundedBuffer(OUTPUT_LIMIT)
    stderr = _BoundedBuffer(OUTPUT_LIMIT)
    invocation_observer = None
    if args.invocation_id:
        from fixture_public_invocation_observer import (
            PublicInvocationObserver,
        )

        expected_repo = None
        expected_state = None
        try:
            expected_repo = Path(os.path.realpath(cli._repo_root()))
            expected_state = cli.state_directory(
                expected_repo,
                Path(args.roadmap).expanduser().resolve(),
            )
        except Exception:
            expected_repo = None
            expected_state = None
        fixtures = tuple(
            item for item in args.invocation_fixtures.split(",") if item
        )
        invocation_observer = PublicInvocationObserver(
            case="P28", subcase="WORKFLOW_CANCELLATION", command="RUN",
            invocation_id=args.invocation_id,
            config_path=Path(args.config).expanduser().resolve(),
            roadmap_path=Path(args.roadmap).expanduser().resolve(),
            guide_path=Path(args.guide).expanduser().resolve(),
            expected_state_dir=expected_state,
            expected_repo=expected_repo,
            expected_fixtures=fixtures,
        )
    try:
        if invocation_observer is not None:
            with invocation_observer:
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    try:
                        code = cli.main(command)
                    except SystemExit:
                        raise
                    invocation_observer.record_return(code)
        else:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(command)
    except SystemExit as exc:
        actual = exc.code
        if type(actual) is not int:
            actual = 0 if actual is None else 1
        public_invocation = (
            invocation_observer.payload()
            if invocation_observer is not None else None
        )
        state_dir, stage, attempt_id = _state_indicators(args.roadmap)
        emit_child_diagnostic(
            args.diagnostic_file,
            exc,
            state_dir=state_dir,
            operation_id=attempt_id,
            child_exit_code=actual,
            workflow_stage=stage,
            attempt_id=attempt_id,
            public_invocation=public_invocation,
        )
        return actual
    except BaseException as exc:
        public_invocation = (
            invocation_observer.payload()
            if invocation_observer is not None else None
        )
        state_dir, stage, attempt_id = _state_indicators(args.roadmap)
        emit_child_diagnostic(
            args.diagnostic_file,
            exc,
            state_dir=state_dir,
            operation_id=attempt_id,
            child_exit_code=1,
            workflow_stage=stage,
            attempt_id=attempt_id,
            public_invocation=public_invocation,
        )
        return 1
    if type(code) is not int:
        return 1
    if code != 0:
        _state_dir, stage, attempt_id = _state_indicators(args.roadmap)
        combined_output = stderr.text() + "\n" + stdout.text()
        error_code = parse_cli_error_code(combined_output)
        stop_code = parse_workflow_stop_code(
            stderr.text(), truncated=stderr.truncated(),
        )
        public_invocation = (
            invocation_observer.payload()
            if invocation_observer is not None else None
        )
        if args.diagnostic_file:
            emit_child_return(
                args.diagnostic_file,
                child_exit_code=code,
                error_code=error_code,
                workflow_stage=stage,
                attempt_id=attempt_id,
                stop_code=stop_code,
                public_invocation=public_invocation,
            )
    return code


if __name__ == "__main__":
    raise SystemExit(main())
