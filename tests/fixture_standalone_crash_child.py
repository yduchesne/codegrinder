"""Disposable child process for standalone lifecycle crash-window qualification.

The child holds the real standalone lease, performs real Podman effects through
the standalone controller and exits with status 73 at one selected durable
boundary. The parent independently observes and recovers with a fresh
controller/provider instance.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import NoReturn

from codegrinder.fixture_compose import RestrictedComposeCompiler, TrustedBindingAllocator
from codegrinder.fixture_lifecycle import FixturePhase, FixtureRegistry
from codegrinder.fixture_podman import PodmanComposeFixtureProvider, SubprocessPodmanRunner
from codegrinder.fixture_standalone import StandaloneFixtureController

from fixture_podman_support import GitRepo, spec_for

EXIT_CODE = 73
MISSED_FAULT_EXIT_CODE = 74


def _crash() -> NoReturn:
    os._exit(EXIT_CODE)


class _CrashRunner:
    def __init__(self, runner: SubprocessPodmanRunner, fault: str):
        self._runner = runner
        self._fault = fault

    def run(self, argv, *, deadline: float):
        command = tuple(argv)
        if self._fault == "resource-create" and command[:2] == ("volume", "create"):
            self._runner.run(command, deadline=deadline)
            _crash()
        if self._fault == "cleanup" and command[:2] == ("network", "rm"):
            _crash()
        return self._runner.run(command, deadline=deadline)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--state", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--fixture-id", required=True)
    parser.add_argument("--fault", required=True)
    parser.add_argument("--ports", required=True)
    args = parser.parse_args()
    ports = [int(item) for item in args.ports.split(",") if item]
    fixture_id = args.fixture_id
    repo = GitRepo(Path(args.repo))
    raw_runner = SubprocessPodmanRunner()
    runner = _CrashRunner(raw_runner, args.fault)
    provider = PodmanComposeFixtureProvider(runner=runner)
    registry = FixtureRegistry(
        {"podman-compose": provider}, v2_only={"podman-compose"},
    )
    spec = spec_for(
        fixture_id,
        export_prefix=("RUSTFS_" if fixture_id == "rustfs" else fixture_id.upper() + "_"),
    )
    controller = StandaloneFixtureController(
        state_dir=Path(args.state),
        repository=repo.root,
        base_branch="main",
        specs={fixture_id: spec},
        registry=registry,
        attestor=RestrictedComposeCompiler(),
        allocator=TrustedBindingAllocator(lambda variables: list(ports)),
        source_selector=lambda _root, _branch: repo.selection(),
    )
    if args.fault == "intent":
        def crash_private(_operation_id, _instance_id):
            _crash()
        controller.store.private_directory = crash_private  # type: ignore[method-assign]
    if args.fault == "receipt":
        real_write = controller.store.write_instance

        def crash_after_handle(record):
            real_write(record)
            if (
                record.get("phase") == FixturePhase.PROVISIONED.value
                and record.get("handle") is not None
            ):
                _crash()
        controller.store.write_instance = crash_after_handle  # type: ignore[method-assign]
    controller.start([fixture_id])
    if args.fault == "cleanup":
        controller.stop([fixture_id])
    os._exit(MISSED_FAULT_EXIT_CODE)


if __name__ == "__main__":
    sys.exit(main())
