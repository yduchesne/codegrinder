"""Orchestrator-owned, durable provider outage recovery for coding stages.

A provider probe is not a coding invocation. Failed attempts keep their
original journals and STOPPED history. Only the existing recovery admission
may restore the coding stage or allocate a corrective plan.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import math
import random
import time
from typing import Any

from .interfaces import PreflightResult, PreflightTask
from .recovery import process_status
from . import publication
from .selection_override import selected_pr, selection_conflicts

TRANSIENT_CODES = frozenset({"PROVIDER_UNAVAILABLE", "PROVIDER_RATE_LIMITED", "PROVIDER_TIMEOUT",
                             "PROVIDER_CONNECTION_FAILED"})
CODING_STAGES = frozenset({"CODE", "CODE_FIXUP"})


@dataclass(frozen=True)
class BackoffSettings:
    enabled: bool = True
    initial_delay_seconds: int = 15
    multiplier: float = 2.0
    max_delay_seconds: int = 300
    max_elapsed_seconds: int = 3600
    jitter: bool = True

    def __post_init__(self) -> None:
        if type(self.enabled) is not bool or type(self.jitter) is not bool:
            raise ValueError("BACKOFF_SETTINGS_INVALID: enabled and jitter must be booleans")
        if (any(type(n) is not int for n in (self.initial_delay_seconds, self.max_delay_seconds,
                                             self.max_elapsed_seconds))
                or not 1 <= self.initial_delay_seconds <= self.max_delay_seconds <= self.max_elapsed_seconds <= 86400
                or type(self.multiplier) not in (float, int)
                or not 1.0 < self.multiplier <= 10.0):
            raise ValueError("BACKOFF_SETTINGS_INVALID: require 1 <= initial <= max_delay <= max_elapsed <= 86400 "
                             "and 1 < multiplier <= 10")


@dataclass(frozen=True)
class CodingSettings:
    backoff: BackoffSettings = field(default_factory=BackoffSettings)


def supports(adapter: Any) -> bool:
    """Opt-in capability; existing third-party adapters need not change."""
    return getattr(adapter, "supports_provider_backoff", False) is True


def delay_seconds(settings: BackoffSettings, retries: int) -> float:
    """Saturating exponential delay, with optional equal jitter (50–100%)."""
    if type(retries) is not int or retries < 0:
        raise ValueError("BACKOFF_RETRY_COUNT_INVALID")
    delay = float(settings.initial_delay_seconds)
    # Saturate before exponentiation could overflow.
    for _ in range(retries):
        if delay >= settings.max_delay_seconds:
            break
        delay = min(settings.max_delay_seconds, delay * settings.multiplier)
    return random.uniform(delay / 2, delay) if settings.jitter else delay


def _metadata(record: object) -> dict | None:
    if not isinstance(record, dict) or record.get("status") != "FAILED" or record.get("stage") not in CODING_STAGES:
        return None
    value = record.get("provider_failure")
    if value is None:
        return None
    if (not isinstance(value, dict) or set(value) != {"code", "identity", "stop_reason"}
            or not isinstance(value.get("code"), str) or value["code"] not in TRANSIENT_CODES
            or not isinstance(value.get("identity"), dict) or not value["identity"]
            or any(not isinstance(k, str) or not isinstance(v, str) or not v
                   for k, v in value["identity"].items())
            or not isinstance(value.get("stop_reason"), str)):
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_METADATA_INVALID")
    return value


def _valid_time(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def _saved(entry: dict) -> tuple[dict, BackoffSettings] | None:
    record = entry.get("provider_backoff")
    if record is None:
        return None
    if (not isinstance(record, dict)
            or set(record) != {"source_attempt", "stage", "identity", "code", "settings", "started_at",
                               "deadline", "next_probe_at", "probes", "status"}
            or record.get("status") not in ("WAITING", "READY", "EXHAUSTED")
            or record.get("stage") not in CODING_STAGES
            or not isinstance(record.get("source_attempt"), str)
            or not isinstance(record.get("identity"), dict)
            or not isinstance(record.get("code"), str) or record["code"] not in TRANSIENT_CODES
            or not isinstance(record.get("settings"), dict)
            or set(record["settings"]) != set(asdict(BackoffSettings()))
            or type(record.get("probes")) is not int or record["probes"] < 0
            or any(not _valid_time(record.get(k)) for k in ("started_at", "deadline", "next_probe_at"))):
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_INVALID")
    settings = BackoffSettings(**record["settings"])
    if (not settings.enabled or record["deadline"] != record["started_at"] + settings.max_elapsed_seconds
            or not record["started_at"] <= record["next_probe_at"] <= record["deadline"]):
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_INVALID")
    return record, settings


def waiting(entry: dict) -> bool:
    value = entry.get("provider_backoff")
    return entry.get("stage") == "STOPPED" and isinstance(value, dict) and value.get("status") in (
        "WAITING", "EXHAUSTED",
    )


def failure_evidence(orch: Any, pid: str, adapter: Any, code: str, stop_reason: str) -> None:
    """Save sanitized adapter evidence before the ordinary failed journal closes."""
    if (supports(adapter) and code in TRANSIENT_CODES
            and orch.entry(pid).get("stage") in CODING_STAGES):
        record = orch.entry(pid).get("execution")
        if isinstance(record, dict) and record.get("status") == "RUNNING":
            orch._update_attempt(pid, provider_failure={"code": code, "identity": adapter.identity(),
                                                         "stop_reason": stop_reason})


def _prove(orch: Any, pr: dict) -> tuple[dict, dict]:
    """No probe until the failed journal and absence of surviving work are proven."""
    pid = pr["id"]
    entry = orch.entry(pid)
    record = entry.get("execution")
    info = _metadata(record)
    if info is None or record.get("pr_id") != pid or record.get("stage_after") != record["stage"]:
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_SOURCE_INVALID")
    counter = entry.get("attempt_counter")
    if (type(counter) is not int or counter < 1 or record.get("id") != f"{pid}-{counter:08d}"
            or record.get("recovery") is not None or not record.get("finished_at")
            or publication.read_audit(orch, pid, record["id"]) != record):
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_AUDIT_INVALID")
    selected_pr(orch.config, orch.state, pid)
    if any(c["pr_id"] != pid for c in selection_conflicts(orch.config, orch.state, pid)):
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_OTHER_PR_ACTIVE")
    if record.get("launch_state") == "LAUNCHED":
        if (process_status(record.get("process")) != "EXITED"
                or record.get("agent_identity") != info["identity"]):
            raise ValueError("RECOVERY_PROVIDER_BACKOFF_WORKER_UNPROVEN")
        from . import coding_recovery
        if entry.get("stage") == "STOPPED" and not coding_recovery.candidate(entry):
            raise ValueError("RECOVERY_PROVIDER_BACKOFF_CODING_STOP_INVALID")
    elif (record.get("launch_state") != "NOT_STARTED" or record.get("process") is not None
          or record.get("reason_code") != "ADAPTER_PREFLIGHT_FAILED"
          or record.get("preflight_reason") != info["code"] or record.get("attempt_budget") is not None):
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_LAUNCH_UNPROVEN")
    return record, info


def _new_window(settings: BackoffSettings, record: dict, info: dict) -> dict:
    now = time.time()
    deadline = now + settings.max_elapsed_seconds
    return {"source_attempt": record["id"], "stage": record["stage"], "identity": info["identity"],
            "code": info["code"], "settings": asdict(settings), "started_at": now, "deadline": deadline,
            "next_probe_at": min(deadline, now + delay_seconds(settings, 0)), "probes": 0, "status": "WAITING"}


def ensure_pending(orch: Any, pr: dict) -> bool:
    """Install the stopped checkpoint, also covering a crash before process() handles failure."""
    entry = orch.entry(pr["id"])
    source = entry.get("execution")
    info = _metadata(source)
    saved = _saved(entry)
    if info is None:
        if waiting(entry):
            raise ValueError("RECOVERY_PROVIDER_BACKOFF_SOURCE_INVALID")
        return False
    if entry.get("pending_coding_recovery") is not None:
        return False
    stage = entry.get("stage")
    if stage not in (source["stage"], "STOPPED"):
        return False
    if saved is not None and saved[0]["source_attempt"] == source["id"]:
        if saved[0]["identity"] != info["identity"] or saved[0]["stage"] != source["stage"]:
            raise ValueError("RECOVERY_PROVIDER_BACKOFF_IDENTITY_CHANGED")
        if stage != "STOPPED" and saved[0]["status"] != "READY":
            raise ValueError("RECOVERY_PROVIDER_BACKOFF_STAGE_INVALID")
        return waiting(entry)
    settings = orch.context.coding_settings.backoff
    if not settings.enabled:
        return False
    record, info = _prove(orch, pr)
    if stage == "STOPPED" and entry.get("stopped_reason") != info["stop_reason"]:
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_STOP_INVALID")
    if saved is not None and saved[0]["status"] != "READY":
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_SOURCE_CHANGED")
    if saved is not None and saved[0]["identity"] == info["identity"]:
        old, policy = saved
        value = {**old, "source_attempt": record["id"], "stage": record["stage"], "code": info["code"],
                 "status": "WAITING", "next_probe_at": min(old["deadline"],
                     time.time() + delay_seconds(policy, old["probes"]))}
    else:
        value = _new_window(settings, record, info)
    entry["provider_backoff"] = value
    if stage != "STOPPED":
        entry["stopped_reason"] = info["stop_reason"]
        orch.transition(pr["id"], "STOPPED", info["stop_reason"], disposition="FAILED")
    else:
        orch.save()
    orch.logs.emit("PROVIDER_BACKOFF_START", pr_id=pr["id"], step="code", state="STOPPED",
                   disposition="PENDING", level="WARNING", error_code=info["code"])
    return True


def await_provider(orch: Any, pr: dict, *, restart_exhausted: bool) -> bool:
    """True means normal locked recovery may proceed, never that code has succeeded."""
    pid = pr["id"]
    entry = orch.entry(pid)
    saved = _saved(entry)
    if saved is None or not waiting(entry):
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_INVALID")
    record, info = _prove(orch, pr)
    value, settings = saved
    if (value["source_attempt"] != record["id"] or value["identity"] != info["identity"]
            or value["stage"] != record["stage"] or entry.get("stopped_reason") != info["stop_reason"]):
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_SOURCE_CHANGED")
    orch._check_attempt_budget(pid, "code")
    adapter, _, _ = orch._selected_adapter(pid, "code")
    # Respect ordinary one-based routing. Never choose a fallback ourselves.
    if (not orch.context.coding_settings.backoff.enabled or not supports(adapter)
            or adapter.identity() != value["identity"]):
        value["status"] = "READY"
        orch.save()
        orch.logs.emit("PROVIDER_BACKOFF_BYPASSED", pr_id=pid, step="code", state="STOPPED",
                       disposition="SUCCEEDED")
        return True
    if value["status"] == "EXHAUSTED":
        if not restart_exhausted:
            return False
        settings = orch.context.coding_settings.backoff
        value = _new_window(settings, record, info)
        entry["provider_backoff"] = value
        orch.save()
    # Persist wall-clock deadlines for restart; use monotonic time during this
    # invocation so a backwards clock change cannot extend the window.
    now = time.time()
    if now < value["started_at"]:
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_CLOCK_CHANGED")
    deadline = time.monotonic() + max(0.0, value["deadline"] - now)
    while True:
        remaining = min(value["deadline"] - time.time(), deadline - time.monotonic())
        if remaining < 1:
            value["status"] = "EXHAUSTED"
            orch.save()
            orch.logs.emit("PROVIDER_BACKOFF_EXHAUSTED", pr_id=pid, step="code", state="STOPPED",
                           disposition="FAILED", level="ERROR", error_code=value["code"])
            return False
        wait = min(remaining, max(0.0, value["next_probe_at"] - time.time()))
        if wait > 0:
            orch.logs.emit("PROVIDER_BACKOFF_WAIT", pr_id=pid, step="code", state="STOPPED",
                           disposition="PENDING", duration_ms=int(wait * 1000), error_code=value["code"])
            time.sleep(wait)
        remaining = min(value["deadline"] - time.time(), deadline - time.monotonic())
        if remaining < 1:
            continue
        value["probes"] += 1
        # Schedule the next opportunity before starting the probe, so even
        # interruption during a probe cannot reset its delay or count.
        value["next_probe_at"] = min(value["deadline"], time.time() + delay_seconds(settings, value["probes"]))
        orch.save()
        result = adapter.preflight(PreflightTask(
            repo=orch.repo, phase="code", timeout_seconds=min(int(remaining), orch.config["command_timeout_seconds"]),
        ))
        if not isinstance(result, PreflightResult):
            raise ValueError("RECOVERY_PROVIDER_BACKOFF_PROBE_INVALID")
        if result.ok:
            if min(value["deadline"] - time.time(), deadline - time.monotonic()) <= 0:
                continue
            value["status"] = "READY"
            orch.save()
            orch.logs.emit("PROVIDER_RECOVERED", pr_id=pid, step="code", state="STOPPED",
                           disposition="SUCCEEDED")
            return True
        from .preflight import safe_preflight_code, preflight_failure_message
        code = safe_preflight_code(result.code)
        orch._check_preflight_auth_error(adapter.identity(), code)
        if code not in TRANSIENT_CODES:
            raise ValueError(preflight_failure_message("code", adapter.identity(), code))
        value["code"] = code
        # Measure each delay after the failed probe, not concurrently with it.
        value["next_probe_at"] = min(value["deadline"], time.time() + delay_seconds(settings, value["probes"]))
        orch.save()
