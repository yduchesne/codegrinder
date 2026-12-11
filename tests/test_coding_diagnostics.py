"""The diagnostic classifier is local and never treats nearby content as a trigger."""
import json

import pytest

from codegrinder.coding_diagnostics import CYBER_NOTICE, _terminal_notice, diagnose


def stream(*events):
    return b"".join((json.dumps(event) + "\n").encode() for event in events)


@pytest.mark.parametrize("event", [
    {"type": "error", "message": CYBER_NOTICE + " private detail"},
    {"type": "turn.failed", "error": {"message": CYBER_NOTICE + " private detail"}},
])
def test_codex_terminal_notice_reports_only_disclosed_classification(event):
    report = _terminal_notice("codex", stream(
        {"type": "item.completed", "item": {"type": "command_execution", "command": "SECRET"}},
        {"type": "item.completed", "item": {"type": "file_change", "changes": [{"path": "private"}]}},
        event,
    ))
    assert report["classification"] == "POSSIBLE_CYBERSECURITY_RISK"
    assert report["provider_notice"] == CYBER_NOTICE
    assert report["trigger"] == report["scope"] == "UNKNOWN"
    assert report["observed_activity"]["commands_completed"] == 1
    assert report["observed_activity"]["file_changes_completed"] == 1
    assert "SECRET" not in json.dumps(report) and "private" not in json.dumps(report)


def test_tool_output_and_ordinary_errors_are_not_policy_evidence():
    report = _terminal_notice("codex", stream(
        {"type": "item.completed", "item": {"type": "command_execution", "output": CYBER_NOTICE}},
        {"type": "item.completed", "item": {"type": "agent_message", "text": CYBER_NOTICE}},
        {"type": "error", "message": "temporary execution error"},
    ))
    assert report["classification"] == "RESTRICTION_UNDETERMINED"
    assert report["provider_notice"] is None


def test_pi_only_uses_final_root_assistant_error():
    error = {"type": "message_end", "message": {"role": "assistant", "stopReason": "error",
                                                "errorMessage": CYBER_NOTICE}}
    result = _terminal_notice("pi", stream(error))
    assert result["classification"] == "POSSIBLE_CYBERSECURITY_RISK"
    result = _terminal_notice("pi", stream(
        {**error, "parentToolCallId": "child"},
        {"type": "agent_start"},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop"}},
    ))
    assert result["classification"] == "RESTRICTION_UNDETERMINED"
    result = _terminal_notice("pi", stream(error, {"type": "agent_start"}))
    assert result["classification"] == "RESTRICTION_UNDETERMINED"


def test_invalid_jsonl_does_not_establish_restriction():
    report = _terminal_notice("codex", b"invalid\n" + stream({"type": "error", "message": CYBER_NOTICE}))
    assert report["classification"] == "RESTRICTION_UNDETERMINED"
    assert report["malformed_events"] == 1


def test_diagnose_does_not_create_state(tmp_path):
    state = tmp_path / "absent"
    with pytest.raises(ValueError, match="DIAGNOSTIC_STATE_UNAVAILABLE"):
        diagnose(state, "PR-001")
    assert not state.exists()


def test_provider_assessment_uses_only_disclosed_notice_and_safe_context(monkeypatch):
    import subprocess
    from pathlib import Path
    from codegrinder.provider_diagnostics import CYBER_NOTICE_FULL, assess_security_notice

    identity = {"adapter": "codex", "model": "historical-model", "reasoning_effort": "high"}
    evidence = {
        "failed_stage": "CODE_FIXUP", "root_terminal_event": "error",
        "inputs": {"provenance": "VERIFIED_LOCAL_PINS", "plan": "PRIVATE-PLAN"},
        "observed_activity": {"file_changes_completed": 2, "commands_completed": 3},
        "prompt": "PRIVATE-PROMPT", "stdout": "PRIVATE-TRANSCRIPT",
    }
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        assert args[:2] == ["codex", "exec"]
        assert "--ephemeral" in args and "--skip-git-repo-check" in args
        assert args[args.index("--sandbox") + 1] == "read-only"
        assert args[args.index("--model") + 1] == "historical-model"
        prompt = kwargs["input"]
        assert CYBER_NOTICE_FULL in prompt
        assert "CODE_FIXUP" in prompt and "VERIFIED_LOCAL_PINS" in prompt
        assert '"commands_completed": 3' in prompt
        assert "PRIVATE-" not in prompt
        assert "Do not speculate" in prompt
        assert kwargs["timeout"] == 120
        assert kwargs["check"] is False
        assert kwargs["cwd"].name.startswith("grind-provider-diagnostic-")
        Path(args[args.index("-o") + 1]).write_text(json.dumps({
            "summary": "The provider disclosed a generic safety notice.",
            "findings": [{
                "id": "SD-001",
                "severity": "high",
                "category": "provider_notice",
                "certainty": "provider_disclosed",
                "description": "A possible cybersecurity risk was reported.",
                "evidence_refs": ["PROVIDER_NOTICE"],
                "recommended_resolution": "Use official feedback or authorized access channels.",
            }, {
                "id": "SD-002",
                "severity": "medium",
                "category": "evidence_limitation",
                "certainty": "unknown",
                "description": "No specific operation can be identified.",
                "evidence_refs": ["EVIDENCE_LIMITS"],
                "recommended_resolution": "Request a provider review of the original incident.",
            }],
        }))
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr("codegrinder.provider_diagnostics.subprocess.run", fake_run)
    report = assess_security_notice(identity, CYBER_NOTICE_FULL, evidence)
    assert len(calls) == 1
    assert report["status"] == "AVAILABLE"
    assert report["authority"] == "MODEL_ADVISORY_ONLY"
    assert report["trigger"] == report["scope"] == "UNKNOWN"
    assert report["authorization"] == "NONE"
    assert len(report["findings"]) == 2
    assert [finding["id"] for finding in report["findings"]] == ["SD-001", "SD-002"]
    assert report["findings"][1]["certainty"] == "unknown"
    assert not calls[0][1]["cwd"].exists()


def test_complete_known_provider_notice_is_retained():
    from codegrinder.provider_diagnostics import CYBER_NOTICE_FULL

    report = _terminal_notice("codex", stream({"type": "error", "message": CYBER_NOTICE_FULL + " PRIVATE"}))
    assert report["provider_notice"] == CYBER_NOTICE_FULL
    assert report["classification"] == "POSSIBLE_CYBERSECURITY_RISK"


def test_provider_assessment_never_falls_back_or_calls_unsupported_adapter(monkeypatch):
    from unittest.mock import Mock
    from codegrinder.provider_diagnostics import assess_security_notice

    invoke = Mock(side_effect=AssertionError("no provider invocation"))
    monkeypatch.setattr("codegrinder.provider_diagnostics.subprocess.run", invoke)
    assert assess_security_notice({"adapter": "pi"}, CYBER_NOTICE, {})["status"] == "ADAPTER_ASSESSMENT_UNSUPPORTED"
    assert assess_security_notice({"adapter": "codex"}, "unknown", {})["status"] == "UNRECOGNIZED_NOTICE"
    assert assess_security_notice({"adapter": "codex"}, CYBER_NOTICE, {})["status"] == "HISTORICAL_IDENTITY_INVALID"
    invoke.assert_not_called()


@pytest.mark.parametrize("mode,expected", [
    ("exit", "PROVIDER_ASSESSMENT_FAILED"),
    ("timeout", "PROVIDER_ASSESSMENT_TIMEOUT"),
    ("missing", "PROVIDER_ASSESSMENT_UNAVAILABLE"),
    ("invalid", "PROVIDER_ASSESSMENT_INVALID"),
])
def test_provider_assessment_fails_closed(monkeypatch, mode, expected):
    import subprocess
    from pathlib import Path
    from codegrinder.provider_diagnostics import assess_security_notice

    identity = {"adapter": "codex", "model": "historical-model", "reasoning_effort": "high"}
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if mode == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        if mode == "invalid":
            Path(args[args.index("-o") + 1]).write_text('{"authorization":"granted"}')
        return subprocess.CompletedProcess(args, 1 if mode == "exit" else 0)

    monkeypatch.setattr("codegrinder.provider_diagnostics.subprocess.run", fake_run)
    report = assess_security_notice(identity, CYBER_NOTICE, {})
    assert report["status"] == expected
    assert report["authorization"] == "NONE"
    assert len(calls) == 1


def _finding():
    return {
        "id": "SD-001", "severity": "medium", "category": "evidence_limitation",
        "certainty": "unknown", "description": "The trigger is unknown.",
        "evidence_refs": ["EVIDENCE_LIMITS"], "recommended_resolution": "Request official review.",
    }


@pytest.mark.parametrize("changes", [
    {"id": "invalid"},
    {"severity": "fatal"},
    {"category": "coding_fix"},
    {"certainty": "verified_clearance"},
    {"certainty": "provider_disclosed"},
    {"certainty": "locally_observed"},
    {"description": ""},
    {"description": "x" * 1201},
    {"evidence_refs": []},
    {"evidence_refs": ["NONEXISTENT"]},
    {"evidence_refs": ["EVIDENCE_LIMITS", "EVIDENCE_LIMITS"]},
    {"evidence_refs": [{"private": "payload"}]},
    {"recommended_resolution": None},
    {"authorization": "granted"},
])
def test_structured_diagnostic_finding_validation_rejects_invalid_fields(changes):
    from codegrinder.provider_diagnostics import _valid_response

    finding = _finding()
    assert _valid_response({"summary": "Advisory only.", "findings": [finding]})
    finding.update(changes)
    assert not _valid_response({"summary": "Advisory only.", "findings": [finding]})


def test_structured_diagnostic_response_rejects_duplicate_ids_and_unknown_fields():
    from codegrinder.provider_diagnostics import _valid_response

    finding = _finding()
    assert not _valid_response({"summary": "Advisory only.", "findings": []})
    assert not _valid_response({"summary": "Advisory only.", "findings": [finding, finding]})
    assert not _valid_response({"summary": "Advisory only.", "findings": [finding], "verdict": "PASS"})
    assert not _valid_response({"summary": "", "findings": [finding]})
    assert not _valid_response({"summary": "Advisory only.", "findings": [None]})
