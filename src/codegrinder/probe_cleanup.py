"""Read-only proof for an older managed probe left pending after guest teardown failed."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import stat
from typing import Any

from . import check_artifacts, coding_host_checks as checks
from .operator_resume import ResumeError
from .prompt_artifacts import fingerprint, read_snapshot, valid_fingerprint, validate_prompt_input
from .recovery import process_status

STOP = "CheckRefused: " + checks.UNPROVEN


def legacy(record: Any) -> bool:
    """Shape only. A request pin alone never proves launch, exit or a test verdict."""
    return (isinstance(record, dict) and record.get("stage") in ("CODE", "CODE_FIXUP")
            and record.get("status") == "FAILED" and record.get("reason_code") == checks.UNPROVEN
            and record.get("development_stop") == checks.UNPROVEN
            and valid_fingerprint(record.get("development_pending"))
            and isinstance(record.get("development_checks"), list)
            and isinstance(record.get("development_vm"), dict)
            and isinstance(record.get("development_policy"), dict)
            and record["development_policy"].get("managed") is True
            and not record.get("fixture_ids") and record.get("fixture_operation") is None)


def _require(ok: object) -> None:
    if not ok:
        raise ResumeError("PROBE_CLEANUP_EVIDENCE_INVALID")


def _exited(identity: dict) -> None:
    pid = identity.get("pid")
    if (type(pid) is not int or not 1 < pid < 2**31 or process_status(identity) != "EXITED"
            or not isinstance(identity.get("start_ticks"), str) or not identity["start_ticks"].isdigit()
            or not re.fullmatch("[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}", str(identity.get("boot_id")))):
        raise ResumeError(checks.UNPROVEN)
    # Check the process group independently, even if the leader PID has been reused.
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return
    except OSError as exc:
        raise ResumeError(checks.UNPROVEN) from exc
    raise ResumeError(checks.UNPROVEN)


def _private(path: Path, limit: int) -> bytes:
    info = path.lstat()
    _require(path.resolve() == path and stat.S_ISREG(info.st_mode) and info.st_uid == os.getuid()
             and not info.st_mode & 0o077 and info.st_nlink == 1)
    return read_snapshot(path, limit=limit)


def capture(orch: Any, pid: str, source: dict, folder: Path) -> dict:
    """Freeze previously unpinned files for investigation only. Never create a guest receipt."""
    try:
        return _capture(orch, pid, source, folder)
    except ResumeError:
        raise
    except (OSError, TypeError, ValueError, KeyError, RecursionError, OverflowError) as exc:
        raise ResumeError("PROBE_CLEANUP_EVIDENCE_INVALID") from exc


def _capture(orch: Any, pid: str, source: dict, folder: Path) -> dict:
    _exited(source["development_vm"])
    checks.validate_completed(orch.artifact(pid), source)
    check_artifacts._private_directory(folder.parent)
    check_artifacts._private_directory(folder)
    names = {item.name for item in folder.iterdir()}
    _require({"request.json", "result.json", "cases.json"} <= names <= {"request.json", *checks.OUTPUT_LIMITS})
    raw = _private(folder / "request.json", 65536)
    _require(fingerprint(raw) == source["development_pending"])
    request = json.loads(raw, object_pairs_hook=check_artifacts._unique_object)
    policy = source["development_policy"]
    aid = source["id"]
    number = len(source["development_checks"]) + 1
    _require(isinstance(request, dict) and request.get("attempt_id") == aid and request.get("pr_id") == pid
             and type(request.get("number")) is int and request["number"] == number
             and number <= policy["max_requests"] <= 8 and policy["pr_id"] == pid
             and type(request.get("index")) is int and [request["index"], request["command"]] in policy["checks"]
             and request.get("image_sha256") == source["development_image"]["sha256"]
             and request.get("turn") == source.get("development_turn") and request["turn"]["number"] == number
             and valid_fingerprint(request.get("source")))
    turn = folder.parent / f"turn-{number:02}"
    prompt = request["turn"]["prompt"]
    _require(number != 1 or prompt == source["prompt_input"])
    validate_prompt_input(orch._input_dir(pid) if number == 1 else turn, attempt_id=aid, pr_id=pid,
                          stage=source["stage"], raw=prompt)
    phase = "fixup" if source["stage"] == "CODE_FIXUP" else "code"
    reports = list(turn.glob(f"{phase}-*-{aid}.report.md"))
    _require(len(reports) == 1 and reports[0].resolve() == reports[0])
    report = _private(reports[0], 65536)
    _require(fingerprint(report)["sha256"] == request["request_report"]
             and checks._request(report.decode("utf-8")) == request["index"])
    outputs = {name: _private(folder / name, limit) for name, limit in checks.OUTPUT_LIMITS.items() if name in names}
    files = {name: fingerprint(data) for name, data in outputs.items()}
    result = json.loads(outputs["result.json"], object_pairs_hook=check_artifacts._unique_object)
    _require(isinstance(result, dict) and type(result.get("exit_code")) is int)
    evidence = checks.interpret(folder, result["exit_code"], files)
    _require("guest_cleanup" in evidence and result["exit_code"] > 0
             and source.get("development_followup") is None)
    return {"candidate": request["candidate"], "source": request["source"], "index": request["index"],
            "sources": policy["sources"], "stop": checks.UNPROVEN, "request": source["development_pending"],
            "recovered_files": files, "result": evidence["result"], "failures": evidence["failures"],
            "guest_cleanup": evidence["guest_cleanup"]}
