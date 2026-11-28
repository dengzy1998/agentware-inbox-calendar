"""Draft: templates render, never empty, correct subjects."""

from inbox_agent.draft import build_draft, pick_template


def mail(subject="Q4 sync", body="Hi", sender="Priya Nair <priya@acme.example>"):
    return {"id": "t1", "sender": sender, "subject": subject, "body": body}


def test_acknowledge_template_renders():
    d = build_draft(mail(), {"category": "urgent", "priority": "high", "action": "reply"})
    assert d["to"] == "Priya Nair <priya@acme.example>"
    assert d["subject"] == "Re: Q4 sync"
    assert d["body"].strip()
    assert "Priya" in d["body"]


def test_subject_not_double_prefixed():
    d = build_draft(mail(subject="Re: Q4 sync"), {"action": "reply", "category": "general"})
    assert d["subject"] == "Re: Q4 sync"


def test_propose_times_lists_slots():
    slot = ("2026-12-01T10:00:00", "2026-12-01T10:30:00")
    d = build_draft(mail(), {"category": "meeting", "priority": "medium",
                             "action": "schedule"}, slots=[slot])
    assert d["template"] == "propose-times"
    assert "December 01" in d["body"] or "December 1" in d["body"]
    assert "10:00" in d["body"]


def test_propose_times_without_slots_asks_for_availability():
    d = build_draft(mail(), {"category": "meeting", "priority": "medium",
                             "action": "schedule"})
    assert "let me know" in d["body"].lower()
    assert d["body"].strip()


def test_clarify_template_for_malformed_meeting():
    d = build_draft(mail(), {"category": "meeting", "priority": "medium",
                             "action": "follow_up"})
    assert d["template"] == "followup-clarify"
    assert "date" in d["body"].lower() or "time" in d["body"].lower()


def test_followup_reply_template():
    d = build_draft(mail(), {"category": "follow_up", "priority": "medium",
                             "action": "follow_up"})
    assert d["template"] == "followup-reply"
    assert d["body"].strip()


def test_no_empty_body_for_any_action():
    for action in ("reply", "schedule", "follow_up", "archive", "ignore"):
        d = build_draft(mail(), {"category": "general", "priority": "low",
                                 "action": action})
        assert d["body"].strip(), f"empty body for action {action}"
        assert d["to"] and d["subject"]


def test_pick_template_routing():
    assert pick_template({"action": "schedule"}) == "propose-times"
    assert pick_template({"action": "reply"}) == "acknowledge"
    assert pick_template({"action": "follow_up", "category": "meeting"}) == "followup-clarify"
    assert pick_template({"action": "follow_up", "category": "follow_up"}) == "followup-reply"
