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
