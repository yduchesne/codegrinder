"""Orchestrator-owned, durable recovery for model probes and coding outages.

A provider probe is not an admitted agent invocation. Failed attempts keep
their original journals and STOPPED history. Only existing recovery admission
may restore an agent stage or allocate a corrective plan.
"""
from __future__ import annotations

from dataclasses import asdict
import math
import random
import time
from typing import Any

from .coding_settings import BackoffSettings
from .interfaces import PreflightResult, PreflightTask
from .recovery import process_status
from . import publication
from .selection_override import selected_pr, selection_conflicts

TRANSIENT_CODES = frozenset({"PROVIDER_UNAVAILABLE", "PROVIDER_RATE_LIMITED", "PROVIDER_TIMEOUT",
                             "PROVIDER_CONNECTION_FAILED"})
CREDIT_EXHAUSTED = "PROVIDER_CREDIT_EXHAUSTED"
CODING_STAGES = frozenset({"CODE", "CODE_FIXUP"})
AGENT_STEPS = {"PLAN": "plan", "REPLAN": "plan", "CODE": "code",
               "CODE_FIXUP": "code", "REVIEW": "review", "BLOCKER": "blocker"}
PREFLIGHT_TRANSIENT_CODES = TRANSIENT_CODES | {"MODEL_PROBE_TIMEOUT"}


def supports_preflight(adapter: Any) -> bool:
    return getattr(adapter, "supports_preflight_backoff", False) is True


def preflight_policy(orch: Any) -> BackoffSettings:
    return orch.context.preflight_settings.policy(orch.context.coding_settings.backoff)


def journaled_preflight(orch: Any, adapter: Any) -> bool:
    # CLI contexts always supply a validated route table (even without
    # overrides). Preserve startup-only behavior for legacy library
    # callers that explicitly disabled the existing backoff policy.
    return supports_preflight(adapter) and (
        orch.attempt_routes is not None or preflight_policy(orch).enabled
    )


def probe_timeout(orch: Any) -> int:
    return min(orch.context.preflight_settings.timeout_seconds, orch.config["command_timeout_seconds"])


def _policy(orch: Any, record: dict) -> BackoffSettings:
    return preflight_policy(orch) if record.get("launch_state") == "NOT_STARTED" else orch.context.coding_settings.backoff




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
    return random.SystemRandom().uniform(delay / 2, delay) if settings.jitter else delay


def _metadata(record: object) -> dict | None:
    if not isinstance(record, dict) or record.get("status") != "FAILED" or record.get("stage") not in AGENT_STEPS:
        return None
    value = record.get("provider_failure")
    if value is None:
        return None
    allowed = (PREFLIGHT_TRANSIENT_CODES if record.get("launch_state") == "NOT_STARTED"
               else TRANSIENT_CODES | {CREDIT_EXHAUSTED} if record["stage"] in CODING_STAGES else frozenset())
    if (not isinstance(value, dict) or set(value) != {"code", "identity", "stop_reason"}
            or not isinstance(value.get("code"), str) or value["code"] not in allowed
            or not isinstance(value.get("identity"), dict) or not value["identity"]
            or any(not isinstance(k, str) or not isinstance(v, str) or not v
                   for k, v in value["identity"].items())
            or not isinstance(value.get("stop_reason"), str)):
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_METADATA_INVALID")
    # A credit failure is recorded for coding recovery, never a backoff window.
    return None if value["code"] == CREDIT_EXHAUSTED else value


def _valid_time(value: object) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and 0 <= value <= 2**53 and math.isfinite(value))


def _saved(entry: dict) -> tuple[dict, BackoffSettings] | None:
    record = entry.get("provider_backoff")
    if record is None:
        return None
    if (not isinstance(record, dict)
            or set(record) != {"source_attempt", "stage", "identity", "code", "settings", "started_at",
                               "deadline", "next_probe_at", "probes", "status"}
            or record.get("status") not in ("WAITING", "READY", "EXHAUSTED")
            or record.get("stage") not in AGENT_STEPS
            or not isinstance(record.get("source_attempt"), str)
            or not isinstance(record.get("identity"), dict)
            or not isinstance(record.get("code"), str) or record["code"] not in PREFLIGHT_TRANSIENT_CODES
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
    if (supports(adapter) and code in TRANSIENT_CODES | {CREDIT_EXHAUSTED}
            and orch.entry(pid).get("stage") in CODING_STAGES):
        record = orch.entry(pid).get("execution")
        if isinstance(record, dict) and record.get("status") == "RUNNING":
            orch._update_attempt(pid, provider_failure={"code": code, "identity": adapter.identity(),
                                                         "stop_reason": stop_reason})


def preflight_failure_evidence(orch: Any, pid: str, adapter: Any, code: str, stop_reason: str) -> None:
    """A transient readiness failure never represents an admitted agent attempt."""
    entry = orch.entry(pid)
    record = entry.get("execution")
    if ((supports_preflight(adapter) or supports(adapter)) and code in PREFLIGHT_TRANSIENT_CODES
            and entry.get("stage") in AGENT_STEPS and isinstance(record, dict)
            and record.get("status") == "RUNNING" and record.get("launch_state") == "NOT_STARTED"
            and record.get("attempt_budget") is None and record.get("process") is None):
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
    if record.get("launch_state") == "NOT_STARTED":
        # Use the normal recovery proof before even probing. This does not
        # restore the stage, grant admission or write to the historical audit.
        from .recovery_runner import RecoveryCoordinator
        RecoveryCoordinator(orch).retry_failed_stage(pr, record, proof_only=True)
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
        if waiting(entry):
            _prove(orch, pr)
            return True
        return False
    settings = _policy(orch, source)
    if not settings.enabled:
        return False
    record, info = _prove(orch, pr)
    if stage == "STOPPED" and entry.get("stopped_reason") != info["stop_reason"]:
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_STOP_INVALID")
    if saved is not None and saved[0]["status"] != "READY":
        raise ValueError("RECOVERY_PROVIDER_BACKOFF_SOURCE_CHANGED")
    if (saved is not None and saved[0]["identity"] == info["identity"]
            and AGENT_STEPS[saved[0]["stage"]] == AGENT_STEPS[record["stage"]]):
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
    orch.logs.emit("PROVIDER_BACKOFF_START", pr_id=pr["id"], step=AGENT_STEPS[record["stage"]], state="STOPPED",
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
    step = AGENT_STEPS[record["stage"]]
    is_preflight = record.get("launch_state") == "NOT_STARTED"
    orch._check_attempt_budget(pid, step)
    adapter, _, _ = orch._selected_adapter(pid, step)
    # Respect ordinary one-based routing. Never choose a fallback ourselves.
    capable = (supports_preflight(adapter) or supports(adapter)) if is_preflight else supports(adapter)
    if (not _policy(orch, record).enabled or not capable
            or adapter.identity() != value["identity"]):
        value["status"] = "READY"
        orch.save()
        orch.logs.emit("PROVIDER_BACKOFF_BYPASSED", pr_id=pid, step=step, state="STOPPED",
                       disposition="SUCCEEDED")
        return True
    if value["status"] == "EXHAUSTED":
        if not restart_exhausted:
            return False
        settings = _policy(orch, record)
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
            orch.logs.emit("PROVIDER_BACKOFF_EXHAUSTED", pr_id=pid, step=step, state="STOPPED",
                           disposition="FAILED", level="ERROR", error_code=value["code"])
            return False
        wait = min(remaining, max(0.0, value["next_probe_at"] - time.time()))
        if wait > 0:
            orch.logs.emit("PROVIDER_BACKOFF_WAIT", pr_id=pid, step=step, state="STOPPED",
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
            repo=orch.repo, phase=step, timeout_seconds=min(int(remaining), probe_timeout(orch)),
        ))
        if not isinstance(result, PreflightResult):
            raise ValueError("RECOVERY_PROVIDER_BACKOFF_PROBE_INVALID")
        if min(value["deadline"] - time.time(), deadline - time.monotonic()) < 1:
            continue
        if result.ok:
            value["status"] = "READY"
            orch.save()
            orch.logs.emit("PROVIDER_RECOVERED", pr_id=pid, step=step, state="STOPPED",
                           disposition="SUCCEEDED")
            return True
        from .preflight import safe_preflight_code, preflight_failure_message
        code = safe_preflight_code(result.code)
        orch._check_preflight_auth_error(adapter.identity(), code)
        if code not in PREFLIGHT_TRANSIENT_CODES:
            raise ValueError(preflight_failure_message(step, adapter.identity(), code))
        value["code"] = code
        # Measure each delay after the failed probe, not concurrently with it.
        value["next_probe_at"] = min(value["deadline"], time.time() + delay_seconds(settings, value["probes"]))
        orch.save()
