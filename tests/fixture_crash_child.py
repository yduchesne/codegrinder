"""Disposable child process for real fixture crash-window qualification.

The child is deliberately a separate process: it holds the real single-runner
lock, performs real Podman effects and exits with status 73 at one selected
boundary. The parent then observes the real runtime independently and starts a
fresh manager/provider/recovery instance under a newly acquired lock.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from codegrinder import engine, fixture_external, fixture_podman
from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_external import ExternalFixtureProvider
from codegrinder.fixture_lifecycle import (
    FixtureManager,
    FixturePhase,
    FixtureRegistry,
    FixtureStore,
    process_status,
)
from codegrinder.fixture_podman import PodmanComposeFixtureProvider, SubprocessPodmanRunner
from codegrinder.fixture_spec import parse_fixture_specs
from codegrinder.recovery import process_identity

from fixture_podman_support import GitRepo, spec_for

EXIT_CODE = 73


def _crash() -> None:
    os._exit(EXIT_CODE)


def _create_kind(command: tuple[str, ...]) -> str | None:
    if command[:2] == ("volume", "create"):
        return "volume"
    if command[:2] == ("network", "create"):
        return "network"
    if command[:1] == ("create",):
        return "container"
    return None


class CrashRunner:
    """Delegate to the real runner and exit at one selected command boundary."""

    def __init__(self, runner: SubprocessPodmanRunner, fault: str):
        self._runner = runner
        self._fault = fault

    def run(self, argv, *, deadline: float):
        command = tuple(argv)
        kind = _create_kind(command)
        if kind is not None and self._fault == f"before_create_{kind}":
            _crash()
        if command[:1] == ("stop",) and self._fault == "before_stop":
            _crash()
        if command[:2] == ("container", "rm") and self._fault == "before_remove_container":
            _crash()
        if command[:2] == ("network", "rm") and self._fault == "before_remove_network":
            _crash()
        if command[:2] == ("volume", "rm") and self._fault == "before_remove_volume":
            _crash()
        result = self._runner.run(command, deadline=deadline)
        if kind is not None and self._fault == f"after_create_{kind}":
            _crash()
        if command[:1] == ("stop",) and self._fault == "after_stop":
            _crash()
        if command[:2] == ("container", "rm") and self._fault == "after_remove_container":
            _crash()
        if command[:2] == ("network", "rm") and self._fault == "after_remove_network":
            _crash()
        if command[:2] == ("volume", "rm") and self._fault == "after_remove_volume":
            _crash()
        return result


def _install_store_crashes(store: FixtureStore, fault: str) -> None:
    real_write_instance = store.write_instance
    real_write_operation = store.write_operation

    def write_instance(record: dict) -> None:
        phase = record.get("phase")
        if fault == "before_handle" and record.get("handle") is not None and phase == FixturePhase.PROVISIONED.value:
            _crash()
        if fault == "before_cleanup_write" and phase == FixturePhase.CLEANED.value:
            _crash()
        real_write_instance(record)
        if fault == "after_handle" and record.get("handle") is not None and phase == FixturePhase.PROVISIONED.value:
            _crash()
        if fault == "after_ready" and phase == FixturePhase.READY.value:
            _crash()

    def write_operation(operation: dict) -> None:
        real_write_operation(operation)
        if fault == "after_operation_ready" and operation.get("phase") == FixturePhase.READY.value:
            _crash()
        if fault == "active_workload" and operation.get("phase") == FixturePhase.ACTIVE.value:
            _crash()

    # Instance-level method replacement delegates to the original descriptor.
    store.write_instance = write_instance  # type: ignore[method-assign]
    store.write_operation = write_operation  # type: ignore[method-assign]


def _repo(repo_path: str) -> GitRepo:
    return GitRepo(Path(repo_path))


def _owned(args: argparse.Namespace) -> None:
    ports = [int(value) for value in args.ports.split(",") if value]
    real = SubprocessPodmanRunner()
    runner = CrashRunner(real, args.fault)

    def receipt_sink(context, receipt) -> None:
        fixture_podman._write_receipt(context, receipt)
        if args.fault == "after_receipt_volume" and receipt.resource("volume") is not None and receipt.pending is None:
            _crash()
        if args.fault == "after_receipt_network" and receipt.resource("network") is not None and receipt.pending is None:
            _crash()
        if args.fault == "after_receipt_container" and receipt.resource("container") is not None and receipt.pending is None:
            _crash()

    provider = PodmanComposeFixtureProvider(runner=runner, receipt_sink=receipt_sink)
    registry = FixtureRegistry({"podman-compose": provider}, v2_only={"podman-compose"})
    manager = FixtureManager(state_dir=Path(args.state), registry=registry)
    _install_store_crashes(manager.store, args.fault)

    real_head = fixture_podman.probe_s3_head_absent

    def head(*values, **keywords):
        result = real_head(*values, **keywords)
        if args.fault == "after_readiness":
            _crash()
        return result

    fixture_podman.probe_s3_head_absent = head

    spec = spec_for(args.fixture_id)
    repo = _repo(args.repo)
    allocator = TrustedBindingAllocator(lambda variables: list(ports))
    with engine.single_runner(Path(args.state)):
        session = manager.prepare_v2(
            operation_id=args.operation_id,
            pr_id="FIXTURE-03-E",
            stage="CODE",
            fixture_ids=[spec.fixture_id],
            specs={spec.fixture_id: spec},
            selection=repo.selection(),
            attestor=RestrictedComposeCompiler(),
            allocator=allocator,
        )
        if args.fault.startswith("cleanup_") or args.fault in {
            "before_stop", "after_stop", "before_remove_container",
            "after_remove_container", "before_remove_network", "after_remove_network",
            "before_remove_volume", "after_remove_volume", "before_cleanup_write",
        }:
            session.abort()
        elif args.fault == "active_workload":
            def launch():
                process = subprocess.Popen(
                    ["sleep", "300"], start_new_session=True,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return process_identity(process.pid)
            session.run_workload(
                qualify=lambda connections: None,
                admit=lambda: None,
                launch=launch,
                quiesce=lambda identity, timeout: identity.terminate(),
                observe=process_status,
            )
        else:
            # The requested boundary did not fire; make the missing injection
            # visible instead of leaving a healthy session behind.
            _crash()
    _crash()


def _external(args: argparse.Namespace) -> None:
    real_list = fixture_external.probe_s3_list
    real_head = fixture_external.probe_s3_head_absent

    def list_buckets(*values, **keywords):
        result = real_list(*values, **keywords)
        if args.fault == "after_external_list":
            _crash()
        return result

    def head(*values, **keywords):
        result = real_head(*values, **keywords)
        if args.fault == "after_external_head":
            _crash()
        return result

    fixture_external.probe_s3_list = list_buckets
    fixture_external.probe_s3_head_absent = head
    provider = ExternalFixtureProvider()
    registry = FixtureRegistry({"external": provider}, v2_only={"external"})
    manager = FixtureManager(state_dir=Path(args.state), registry=registry)
    spec = parse_fixture_specs({"rustfs": {
        "provider": "external",
        "startup_timeout_seconds": 60,
        "settings": {
            "environment": [
                "FIXTURE_ENDPOINT", "FIXTURE_REGION",
                "FIXTURE_ACCESS_KEY", "FIXTURE_SECRET_KEY",
            ],
            "isolation": {"mode": "s3-bucket", "namespace_export": "FIXTURE_BUCKET"},
        },
        "readiness": {
            "type": "s3",
            "health_path": "/health",
            "endpoint": "${env.FIXTURE_ENDPOINT}",
            "region": "${env.FIXTURE_REGION}",
            "access_key": "${env.FIXTURE_ACCESS_KEY}",
            "secret_key": "${env.FIXTURE_SECRET_KEY}",
        },
        "exports": {
            "FIXTURE_ENDPOINT": "${env.FIXTURE_ENDPOINT}",
            "FIXTURE_REGION": "${env.FIXTURE_REGION}",
            "FIXTURE_BUCKET": "${namespace}",
            "FIXTURE_ACCESS_KEY": "${env.FIXTURE_ACCESS_KEY}",
            "FIXTURE_SECRET_KEY": "${env.FIXTURE_SECRET_KEY}",
        },
    }})["rustfs"]
    ambient = {
        "FIXTURE_ENDPOINT": args.endpoint,
        "FIXTURE_REGION": args.region,
        "FIXTURE_ACCESS_KEY": args.access_key,
        "FIXTURE_SECRET_KEY": args.secret_key,
    }
    store = manager.store
    with engine.single_runner(Path(args.state)):
        original = store.new_instance_id
        store.new_instance_id = lambda reserved=None: args.instance_id  # type: ignore[method-assign]
        try:
            manager.prepare_v2(
                operation_id=args.operation_id,
                pr_id="FIXTURE-03-E",
                stage="CODE",
                fixture_ids=[spec.fixture_id],
                specs={spec.fixture_id: spec},
                selection=_repo(args.repo).selection(),
                ambient=ambient,
            )
        finally:
            store.new_instance_id = original  # type: ignore[method-assign]
    _crash()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("owned", "external"))
    parser.add_argument("--state", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--operation-id", default="CRASH-OP")
    parser.add_argument("--fixture-id", default="rustfs")
    parser.add_argument("--fault", required=True)
    parser.add_argument("--ports", default="")
    parser.add_argument("--endpoint", default="")
    parser.add_argument("--region", default="us-east-1")
    parser.add_argument("--access-key", default="")
    parser.add_argument("--secret-key", default="")
    parser.add_argument("--instance-id", default="")
    args = parser.parse_args(argv)
    if args.mode == "owned":
        _owned(args)
    else:
        _external(args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
