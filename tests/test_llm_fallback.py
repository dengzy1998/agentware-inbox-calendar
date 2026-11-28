"""LLM client + fallback rails (T6): malformed LLM output, failed LLM
calls, and the in-file fallback implementations of the safety rails."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from inbox_agent.agent import (  # noqa: E402
    _FallbackApprovalQueue, _FallbackAuditLog, _FallbackKillSwitch,
    make_approval, make_audit, make_killswitch,
)
from inbox_agent.llm import LlmClient  # noqa: E402


def _mail():
    return {"id": "llm-1", "sender": "Alex <alex@acme.example>",
            "subject": "URGENT: Board deck needed by EOD",
            "body": "Please send the updated board deck by end of day.",
            "received_at": "2026-11-28T11:00:00"}


class _ScriptedLlm(LlmClient):
    """LlmClient whose chat() returns/raises a scripted value."""

    def __init__(self, script):
        super().__init__(api_key="test-key")
        self._script = script

    def chat(self, messages, temperature=0.0, timeout=30):
        if isinstance(self._script, Exception):
            raise self._script
        return self._script


def test_llm_empty_json_falls_back_to_local():
    llm = _ScriptedLlm("{}")
    result = llm.classify_mail(_mail())
    assert result["engine"].startswith("local-heuristic")
    assert result["category"] == "urgent"
    assert result["action"] == "reply"


def test_llm_unknown_action_falls_back_to_local():
    llm = _ScriptedLlm(
        '{"category": "urgent", "priority": "high", "action": "explode", '
        '"reason": "boom"}')
    result = llm.classify_mail(_mail())
    assert result["engine"].startswith("local-heuristic")
    assert result["action"] == "reply"


def test_llm_garbage_json_falls_back_to_local():
    llm = _ScriptedLlm("this is not json at all")
    result = llm.classify_mail(_mail())
    assert result["engine"].startswith("local-heuristic")
    assert result["category"] == "urgent"


def test_llm_raising_falls_back_to_local():
    llm = _ScriptedLlm(RuntimeError("LLM request failed: HTTP 500"))
    result = llm.classify_mail(_mail())
    assert result["engine"].startswith("local-heuristic")
    assert result["category"] == "urgent"


def test_llm_valid_json_is_used():
    llm = _ScriptedLlm(
        '```json\n{"category": "billing", "priority": "medium", '
        '"action": "reply", "reason": "Invoice question."}\n```')
    result = llm.classify_mail(_mail())
    assert result["engine"] == "llm"
    assert result["category"] == "billing"


def test_llm_empty_rewrite_keeps_template_body():
    llm = _ScriptedLlm("   ")
    draft = llm.draft_reply(_mail(), {"category": "urgent",
                                      "priority": "high", "action": "reply"})
    assert draft["body"].strip()
    assert draft["engine"] == "local-heuristic"


def test_fallback_audit_verify_chain_returns_tuple(tmp_path):
    log = _FallbackAuditLog(tmp_path / "audit.jsonl")
    log.log_event("agent", "READ", "listed inbox")
    log.log_event("agent", "SEND_REQUESTED", "draft #1 queued")
    assert log.verify_chain() == (True, None)


def test_fallback_approval_pending_only_and_numeric_ids(tmp_path):
    queue = _FallbackApprovalQueue(tmp_path / "approvals.json")
    item_id = queue.submit("SEND", {"to": "a@example.test"})
    assert isinstance(item_id, int)
    queue.approve(item_id)
    assert queue.get(item_id)["status"] == "approved"
    # A rejected item can never be flipped to approved (M18).
    item2 = queue.submit("SEND", {"to": "b@example.test"})
    queue.reject(item2)
    try:
        queue.approve(item2)
    except ValueError:
        pass
    else:
        raise AssertionError("approve after reject must raise")
    assert queue.get(item2)["status"] == "rejected"
    # mark_executed only from approved.
    queue.mark_executed(item_id)
    assert queue.get(item_id)["status"] == "executed"


def test_fallback_approval_submit_validates_kind(tmp_path):
    queue = _FallbackApprovalQueue(tmp_path / "approvals.json")
    try:
        queue.submit("READ", {"query": "inbox"})
    except ValueError:
        pass
    else:
        raise AssertionError("submit(READ) must raise")


def test_fallback_killswitch_flag_format_matches_real(tmp_path):
    from inbox_agent.killswitch import KillSwitch
    flag = tmp_path / "flag"
    fallback = _FallbackKillSwitch(flag)
    fallback.engage()
    assert flag.read_text().strip() == "ENGAGED"
    # A flag written by the fallback is recognised by the real switch.
    assert KillSwitch(flag).is_engaged() is True


def test_fallback_processed_ledger(tmp_path):
    queue = _FallbackApprovalQueue(tmp_path / "approvals.json")
    assert queue.was_processed("m1") is False
    queue.record_processed("m1", "executed")
    assert queue.was_processed("m1") is True
    queue.record_processed("m1", "archived")  # first outcome wins
    assert queue.was_processed("m1") is True


def test_make_factories_prefer_real_modules(tmp_path):
    assert isinstance(make_approval(tmp_path / "a.db"),
                      type(make_approval(tmp_path / "a2.db")))
    assert make_audit(tmp_path / "b.db").verify_chain() == (True, None)
    ks = make_killswitch(tmp_path / "flag")
    assert ks.is_engaged() is False
