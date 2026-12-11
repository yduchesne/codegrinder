"""Isolated one-shot probe worker for FIXTURE-03-B.

The parent passes a bounded request on stdin. This process performs exactly
one operation and writes only a fixed success/failure result to stdout.
Credentials never enter argv, the process environment or diagnostic text.
"""
from __future__ import annotations

import json
import sys

from .fixture_probes import FixtureProbeError, _MAX_REQUEST_BYTES, _perform_request

_MAX_STDIN_BYTES = _MAX_REQUEST_BYTES + 1


def _emit(ok: bool, code: str) -> None:
    sys.stdout.write(
        json.dumps(
            {"version": 1, "ok": ok, "code": code},
            sort_keys=True,
            separators=(",", ":"),
        )
    )
    sys.stdout.flush()


def main() -> int:
    try:
        payload = sys.stdin.buffer.read(_MAX_STDIN_BYTES)
        if len(payload) > _MAX_REQUEST_BYTES:
            raise FixtureProbeError()
        request = json.loads(payload.decode("utf-8"))
        _perform_request(request)
    except FixtureProbeError as exc:
        _emit(False, exc.code)
        return 1
    except BaseException:
        _emit(False, "FIXTURE_READINESS_FAILED")
        return 1
    _emit(True, "OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
