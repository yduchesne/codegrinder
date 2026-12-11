"""Pytest gate for the mandatory real fixture-runtime cases.

The fixture gate is intentionally narrow: it refuses a run where any
explicitly required test ID was not collected, was skipped or xfailed, or
never reached a passing call phase. It never turns a failure into success.
"""
from __future__ import annotations

import pytest

_OPTION = "--fixture-required-test"


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        _OPTION,
        action="append",
        default=[],
        metavar="NODEID",
        help="Test node ID that must be collected and pass without skip/xfail.",
    )


def _required(config: pytest.Config) -> tuple[str, ...]:
    values = config.getoption(_OPTION)
    if not isinstance(values, list):
        return ()
    return tuple(dict.fromkeys(value for value in values if isinstance(value, str) and value))


_GATE: dict[str, object] | None = None


def pytest_configure(config: pytest.Config) -> None:
    global _GATE
    _GATE = {
        "required": _required(config),
        "collected": set(),
        "passed": set(),
        "rejected": set(),
    }


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    gate = _GATE
    if gate is None:
        return
    gate["collected"] = {item.nodeid for item in items}
    required = gate["required"]
    assert isinstance(required, tuple)
    missing = [nodeid for nodeid in required if nodeid not in gate["collected"]]
    if missing:
        pytest.exit(
            "mandatory fixture test ID was not collected: " + ", ".join(missing),
            returncode=2,
        )


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    gate = _GATE
    if gate is None:
        return
    required = gate["required"]
    assert isinstance(required, tuple)
    if report.nodeid not in required:
        return
    if report.skipped or getattr(report, "wasxfail", None):
        gate["rejected"].add(report.nodeid)
    elif report.failed:
        gate["rejected"].add(report.nodeid)
    elif report.when == "call" and report.passed:
        gate["passed"].add(report.nodeid)


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    gate = _GATE
    if gate is None:
        return
    required = gate["required"]
    assert isinstance(required, tuple)
    if not required:
        if session.exitstatus == 0:
            session.exitstatus = 1
        print("FIXTURE GATE: no mandatory runtime cases were registered")
        return
    missing = [nodeid for nodeid in required if nodeid not in gate["passed"]]
    rejected = sorted(gate["rejected"])
    if not missing and not rejected:
        return
    session.exitstatus = 1
    if missing:
        print("FIXTURE GATE: mandatory cases did not pass: " + ", ".join(missing))
    if rejected:
        print("FIXTURE GATE: mandatory cases skipped or failed: " + ", ".join(rejected))
