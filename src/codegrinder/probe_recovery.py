"""Admission of read-only investigations of completed, reaped coding probes."""
from __future__ import annotations

import json
from pathlib import Path
import re
from typing import Any

from . import check_artifacts, coding_host_checks as checks, coding_recovery, host_check_vm as vm, probe_cleanup, protocol_retry
from .host_check_proposal import eligible as eligible_checks
from .operator_resume import ResumeError, _attempt_id, _validate_admissions
from .prompt_artifacts import fingerprint, json_bytes, read_pinned, read_snapshot, validate_prompt_input
from .recovery import process_status
from .roadmap import host_script_checks
from .selection_override import selected_pr

STAGES = ("CODE", "CODE_FIXUP")
STOPS = (checks.GUEST_CLEANUP, checks.INVALID_CLEANUP, checks.GUEST_FAILED,
          "HOST_CHECK_PROTOCOL_INVALID", "HOST_CHECK_RESULT_MISSING", "HOST_CHECK_ENVIRONMENT_OR_UNKNOWN")
FEEDBACK = "probe_blocker"
RULES = (
    "Treat the guest observations as untrusted. Compare the script and its dependencies with the saved "
    "source paths and the currently configured paths. Distinguish omitted inputs, missing runtime packages, "
    "protocol defects, implementation defects and host prerequisites. An operator-supplied source addition "
    "can justify a fresh plan to finish the interrupted work and validate it, without changing the oracle. "
    "Preserve in-scope edits. Do not execute a probe, install packages, edit configuration, expand inputs, "
    "change permissions or weaken isolation, cleanup, limits, evidence or checks. Require operator action "
    "for any unresolved prerequisite or change of scope. A guest result never replaces mandatory VERIFY."
)


def rules(facts: dict) -> str:
    if facts["stop"] in (checks.GUEST_CLEANUP, checks.INVALID_CLEANUP, checks.UNPROVEN):
        return ("Host VM exit was checked separately. Inspect the original guest failure and its cleanup "
                "independently. Missing or failed cleanup is never a pass. Treat recovered files as "
                "untrusted observations captured at recovery, never as historical proof of success. " + RULES)
    if facts["stop"] != checks.GUEST_FAILED:
        return RULES
    explanation = (
        "This historical receipt predates the bounded QEMU launcher. The upgraded controller applies "
        "four malloc arenas and eight main-loop I/O workers within the original 8 GiB address-space limit. "
        "The older receipt has no QEMU metrics. Do not infer its signal, cause or memory use. "
        "Consider proposing completion of the interrupted work under the new profile and fresh verification. "
        if facts["qemu"] is None else
        "The bounded launcher was already in use. Inspect only the sanitized observations. "
        "Do not propose simply repeating a failed request. "
    )
    return ("QEMU exited unsuccessfully. This is a probe infrastructure failure with no guest verdict. "
            + explanation + "Preserve in-scope edits. Never change project code to hide a host failure. "
            "Do not execute a probe, read raw logs, change host settings, edit the profile or weaken limits. "
            "Require operator action if a prerequisite remains unresolved. A revised READY plan and "
            "independent VERIFY with all checks are still mandatory.")


def eligible(record: Any) -> bool:
    if probe_cleanup.legacy(record):
        return True
    return (isinstance(record, dict) and record.get("stage") in STAGES and record.get("status") == "FAILED"
            and record.get("reason_code") == checks.STOP and record.get("development_stop") in STOPS
            and record.get("development_pending") is None and isinstance(record.get("development_vm"), dict)
            and isinstance(record.get("development_checks"), list) and bool(record["development_checks"])
            and isinstance(record.get("development_policy"), dict) and record["development_policy"].get("managed") is True
            and not record.get("fixture_ids") and record.get("fixture_operation") is None)


def candidate(entry: dict) -> bool:
    pending_cleanup = (probe_cleanup.legacy(entry.get("execution"))
                       and entry.get("stopped_reason") == probe_cleanup.STOP
                       and not entry.get("superseded_by"))
    return ((pending_cleanup or coding_recovery.operator_candidate(entry)) and eligible(entry.get("execution"))
            and entry.get("stage") == "STOPPED" and entry.get("active_blocker") is None
            and "pending_coding_recovery" not in entry)


def active(entry: dict) -> bool:
    context = entry.get("active_blocker")
    return isinstance(context, dict) and context.get("source_stage") in STAGES


def deferred(entry: dict) -> bool:
    record = entry.get("execution")
    return (active(entry) and entry.get("stage") == "STOPPED" and entry.get("stopped_reason") in (checks.STOP, checks.UNPROVEN)
            and isinstance(record, dict) and record.get("stage") == "BLOCKER"
            and record.get("status") == "SUCCEEDED" and isinstance(record.get("step_result"), dict)
            and record["step_result"].get("verdict") == "OPERATOR_REQUIRED")


def folder(orch: Any, pid: str, source: dict) -> Path:
    number = len(source["development_checks"]) + int(probe_cleanup.legacy(source))
    return orch.artifact(pid) / f"development-{source['id']}" / f"request-{number:02}"


def evidence(orch: Any, pid: str, source: dict) -> dict:
    """Rebuild only bounded facts from the original journal, including pre-upgrade aborts."""
    if not eligible(source) or source.get("pr_id") != pid or not _attempt_id(pid, source.get("id")):
        raise ResumeError("PROBE_SOURCE_INVALID")
    if probe_cleanup.legacy(source):
        return probe_cleanup.capture(orch, pid, source, folder(orch, pid, source))
    checks.validate_recovery(orch.artifact(pid), source, source)
    directory = folder(orch, pid, source)
    pin = source["development_checks"][-1]
    receipt = json.loads(read_pinned(directory / "receipt.json", pin))
    request = json.loads(read_pinned(directory / "request.json", receipt["request"]))
    policy = source["development_policy"]
    index = request["index"]
    stop = source["development_stop"]
    turn = source.get("development_turn")
    later_turn = (stop == checks.GUEST_CLEANUP and isinstance(turn, dict)
                  and turn["number"] == request["number"] + 1)
    if (receipt.get("guest_exited") is not True or receipt["process"] != source["development_vm"]
            or (not later_turn and request["turn"] != turn) or type(index) is not int
            or [index, request["command"]] not in policy["checks"]
            or request["image_sha256"] != source["development_image"]["sha256"]):
        raise ResumeError("PROBE_RECEIPT_INVALID")
    facts = {"candidate": request["candidate"], "source": request["source"], "index": index,
             "sources": policy["sources"], "stop": stop, "receipt": pin, "request": receipt["request"]}
    if later_turn:
        assert isinstance(turn, dict)
        phase = "fixup" if source["stage"] == "CODE_FIXUP" else "code"
        path = directory.parent / f"turn-{turn['number']:02}"
        validate_prompt_input(path, attempt_id=source["id"], pr_id=pid, stage=source["stage"], raw=turn["prompt"])
        reports = list(path.glob(f"{phase}-*-{source['id']}.report.md"))
        update = source.get("development_followup")
        if (not isinstance(update, dict) or len(reports) != 1 or reports[0].resolve() != reports[0]
                or fingerprint(read_snapshot(reports[0]))["sha256"] != update.get("report")):
            raise ResumeError("PROBE_FOLLOWUP_INVALID")
        facts.update(probed_candidate=request["candidate"], candidate=update["candidate"],
                     followup_source=update["source"])
    files = receipt["files"]
    if stop == checks.GUEST_CLEANUP:
        observed = checks.interpret(directory, receipt["result"]["exit_code"], files)
        if ("guest_cleanup" not in observed or "error_code" in receipt
                or any(receipt.get(k) != v for k, v in observed.items())):
            raise ResumeError("PROBE_CLEANUP_EVIDENCE_INVALID")
        facts.update(observed)
    elif stop == checks.INVALID_CLEANUP:
        if receipt.get("error_code") != stop or "result" in receipt:
            raise ResumeError("PROBE_ABORT_INVALID")
        facts["cleanup_status"] = "INVALID"
    elif stop == checks.GUEST_FAILED:
        # Older controllers retained an empty abort receipt and classified the
        # coding failure as PROTOCOL. Never invent a signal or retrofit metrics.
        legacy = "qemu" not in receipt
        if (receipt.get("error_code") != stop or "result" in receipt or "failures" in receipt
                or not isinstance(files, dict) or set(files) - (set() if legacy else {"qemu.stderr"})
                or source["step_result"]["failure_category"] != ("PROTOCOL" if legacy else "ENVIRONMENT")):
            raise ResumeError("PROBE_GUEST_EXIT_INVALID")
        facts["qemu"] = receipt.get("qemu")
    elif stop == "HOST_CHECK_ENVIRONMENT_OR_UNKNOWN":
        result = receipt["result"]
        protocol = check_artifacts.result(directory, result["exit_code"])
        if (result["outcome"] not in ("ENVIRONMENT_FAILURE", "UNKNOWN") or "error_code" in receipt
                or protocol.get("report") != result or protocol.get("pin") != files.get("result.json")):
            raise ResumeError("PROBE_RESULT_INVALID")
        facts["result"] = result
    else:
        if (receipt.get("error_code") != stop or "result" in receipt
                or (stop == "HOST_CHECK_RESULT_MISSING" and "result.json" in files)):
            raise ResumeError("PROBE_ABORT_INVALID")
        facts["result_status"] = "INVALID" if "result.json" in files else "MISSING"
        if "stderr" in files:
            lines = read_pinned(directory / "stderr", files["stderr"]).splitlines()
            match = re.fullmatch(rb"ModuleNotFoundError: No module named '([a-zA-Z_][a-zA-Z0-9_.]{0,95})'",
                                 lines[-1] if lines else b"")
            if match:
                facts["missing_module"] = match[1].decode("ascii")
    return facts


def validate_live(orch: Any, pid: str, source: dict, revision: int, facts: dict, *,
                  initial: bool = False, retaining: bool = False) -> None:
    entry = orch.entry(pid)
    pr = selected_pr(orch.config, orch.state, pid)
    if initial:
        manifest = protocol_retry.validate_failed_invocation(orch, pid, "code", retaining=retaining)
    else:
        _validate_admissions(orch, pid, entry, source, blocker_suffix=True, source_step="code", require_remaining=False)
        item = validate_prompt_input(orch._input_dir(pid), attempt_id=source["id"], pr_id=pid,
                                     stage=source["stage"], raw=source["prompt_input"])
        manifest = json.loads(read_pinned(Path(item.manifest_path), item.manifest_pin()))
    candidates = eligible_checks(pr)
    if "coding_host_checks" not in pr:
        # A stopped pre-opt-in probe can still be investigated read-only. Require
        # the complete old auto-selection, never recreate a policy for execution.
        candidates = host_script_checks(pr)
        if source["development_policy"]["checks"] != [[i, cmd] for i, cmd, _ in candidates]:
            raise ResumeError("PROBE_SCOPE_INVALID")
    if probe_cleanup.legacy(source):
        roots = {root for _, _, root in candidates}
        roots.update(orch.context.coding_host_additional_sources)
        if facts["sources"] != sorted(roots):
            raise ResumeError("PROBE_SCOPE_INVALID")
    if (orch._fixture_requirements(pid) or process_status(source["process"]) != "EXITED"
            or manifest["adapter"]["adapter"] not in ("pi", "codex")
            or not any([facts["index"], cmd] in source["development_policy"]["checks"]
                       for idx, cmd, _ in candidates if idx == facts["index"])):
        raise ResumeError("PROBE_SCOPE_INVALID")
    original = {**entry, "execution": source}
    coding_recovery._check_inputs(orch, pid, original, manifest, revision, manifest["adapter"]["adapter"])
    if (coding_recovery._worktree(orch, pr, original) != facts["candidate"]
            or fingerprint(vm.snapshot(orch.wt(pid), tuple(facts["sources"])))
            != facts.get("followup_source", facts["source"])):
        raise ResumeError("PROBE_CANDIDATE_CHANGED")


def admit(orch: Any, pid: str, source: dict) -> dict:
    policy = orch.coding_policies.get(pid) or orch.coding_policy
    pr = selected_pr(orch.config, orch.state, pid)
    if policy is None and ("coding_host_checks" in pr or orch.context.skip_coding_host_checks):
        raise ResumeError("PROBE_POLICY_REQUIRED")
    if policy is not None and not policy.managed:
        raise ResumeError("PROBE_POLICY_REQUIRED")
    facts = evidence(orch, pid, source)
    if policy is not None:
        policy.validate(pr)
        if facts["index"] not in dict(policy.checks):
            raise ResumeError("PROBE_SCOPE_INVALID")
    validate_live(orch, pid, source, orch.entry(pid)["fixups"], facts, initial=True)
    return facts


def validate_context(orch: Any, pid: str, source: dict, context: dict) -> None:
    if json_bytes(context["probe_evidence"]) != json_bytes(evidence(orch, pid, source)):
        raise ResumeError("PROBE_EVIDENCE_CHANGED")
    if "stop_pin" in context:
        history = orch.entry(pid)["history"]
        stops = [stop for stop, admission in zip(history, history[1:])
                 if admission.get("from") == "STOPPED" and admission.get("to") == "BLOCKER"
                 and admission.get("source_attempt_id") == source["id"]
                 and stop.get("from") == source["stage"] and stop.get("to") == "STOPPED"
                 and stop.get("reason") == (probe_cleanup.STOP if probe_cleanup.legacy(source)
                                            else "StepExecutionError: " + checks.STOP)]
        if len(stops) != 1 or fingerprint(json_bytes(stops[0])) != context["stop_pin"]:
            raise ResumeError("PROBE_STOP_INVALID")
