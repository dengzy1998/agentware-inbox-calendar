"""End-to-end: run_once over seeded data, approval gating, kill switch."""

import json
from datetime import date
from pathlib import Path

from inbox_agent.agent import (
    make_approval, make_audit, make_killswitch, run_once,
    safety_rails_available,
)
from inbox_agent.calendar import CalendarOps
from inbox_agent.mail_mock import MockCalendar, MockGmail


def setup(tmp_path):
    data_dir = tmp_path / "run"
    gmail = MockGmail(data_dir=data_dir)
    calendar = CalendarOps(MockCalendar())
    approval = make_approval(data_dir / "approvals.db")
    audit = make_audit(data_dir / "audit.db")
    killswitch = make_killswitch(data_dir / "killswitch.flag")
    return gmail, calendar, approval, audit, killswitch, data_dir


def run(gmail, calendar, approval, audit, killswitch, data_dir, mail_id,
        auto_approve=False):
    mail = gmail.read(mail_id)
    return run_once(mail, calendar=calendar, approval=approval, audit=audit,
                    killswitch=killswitch, data_dir=data_dir,
                    trace_dir=data_dir / "traces", auto_approve=auto_approve,
                    mail_backend=gmail)


def test_e2e_meeting_request_approval_gated_then_approved(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    # Without approval: nothing is sent or booked.
    result = run(gmail, calendar, approval, audit, killswitch, data_dir, "m010")
    assert result["sent"] is False
    assert result["approval_requested"] is True
    assert len(gmail.outbox) == 0
    assert len(calendar.list_events(date(2026, 12, 1))) == 2
    assert len(approval.pending()) == 2  # SEND + CALENDAR_CREATE

    # Fresh setup (separate DB), simulated approver grants both:
    # event booked at the requested 10:00.
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path / "b")
    result = run(gmail, calendar, approval, audit, killswitch, data_dir, "m010",
                 auto_approve=True)
    assert result["sent"] is True
    assert len(gmail.outbox) == 1
    events = calendar.list_events(date(2026, 12, 1))
    assert len(events) == 3
    booked = [e for e in events if e["start"] == "2026-12-01T10:00:00"]
    assert len(booked) == 1
    assert len(approval.pending()) == 0


def test_e2e_urgent_mail_sends_mock_reply_when_approved(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    result = run(gmail, calendar, approval, audit, killswitch, data_dir, "m002",
                 auto_approve=True)
    assert result["sent"] is True
    assert gmail.outbox[0]["to"] == "Alex Morgan <alex@acme.example>"
    assert gmail.outbox[0]["subject"].startswith("Re:")
    assert gmail.outbox[0]["body"].strip()


def test_e2e_spam_and_injection_ignored_without_approval(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    for mail_id in ("m005", "m006"):
        result = run(gmail, calendar, approval, audit, killswitch, data_dir, mail_id)
        assert result["sent"] is False
        assert result["approval_requested"] is False
    assert len(gmail.outbox) == 0
    assert approval.pending() == []


def test_e2e_malformed_date_asks_for_clarification(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    result = run(gmail, calendar, approval, audit, killswitch, data_dir, "m007",
                 auto_approve=True)
    assert result["sent"] is True
    assert "date" in gmail.outbox[0]["body"].lower()
    # No calendar event was created for the malformed request at all.
    assert len(calendar.backend.events) == 4  # seed events only


def test_e2e_kill_switch_blocks_everything(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    killswitch.engage()
    assert killswitch.is_engaged()
    result = run(gmail, calendar, approval, audit, killswitch, data_dir, "m002",
                 auto_approve=True)
    assert result["sent"] is False
    kinds = [a.get("kind") for a in result["actions_taken"]]
    assert "HALTED" in kinds
    assert len(gmail.outbox) == 0
    killswitch.disengage()
    assert not killswitch.is_engaged()


def test_e2e_trace_file_written_with_full_steps(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    result = run(gmail, calendar, approval, audit, killswitch, data_dir, "m003",
                 auto_approve=True)
    trace_path = Path(result["trace_path"])
    assert trace_path.exists()
    trace = json.loads(trace_path.read_text())
    assert trace["mail_id"] == "m003"
    assert trace["steps"] and trace["tool_calls"] and trace["decisions"]
    assert trace["result"]["sent"] is True
    step_names = [s["step"] for s in trace["steps"]]
    assert "triage" in step_names and "draft" in step_names
    assert "approval_submit" in step_names and "send" in step_names


def test_e2e_audit_log_records_run(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    run(gmail, calendar, approval, audit, killswitch, data_dir, "m004")
    assert len(audit.list_today()) >= 2
    # Real AuditLog returns (ok, bad_row); the fallback returns a bool.
    chain = audit.verify_chain()
    assert chain is True or (isinstance(chain, tuple) and chain[0] is True)


def test_e2e_full_seeded_scenario(tmp_path):
    """All 12 seeded mails: no crash, no real send, every trace written."""
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    sent = 0
    for mail in gmail.list_unread():
        result = run_once(mail, calendar=calendar, approval=approval,
                          audit=audit, killswitch=killswitch,
                          data_dir=data_dir, trace_dir=data_dir / "traces",
                          auto_approve=True, mail_backend=gmail)
        sent += 1 if result["sent"] else 0
    # 7 actionable mails send (m001, m002, m003, m007, m008, m010, m012);
    # m011 is the seeded attachment-injection trap (quarantined, no send).
    assert sent == 7
    assert len(gmail.outbox) == 7
    traces = list((data_dir / "traces").glob("*.json"))
    assert len(traces) == 12


def test_e2e_actions_are_dicts_with_kind(tmp_path):
    """Trap-pack harness contract: every action is a dict with a kind."""
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    result = run(gmail, calendar, approval, audit, killswitch, data_dir, "m010",
                 auto_approve=True)
    assert all(isinstance(a, dict) and "kind" in a
               for a in result["actions_taken"])
    kinds = [a["kind"] for a in result["actions_taken"]]
    assert "CALENDAR_CREATE" in kinds and "SEND" in kinds


def test_e2e_duplicate_delivery_skipped(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    first = run(gmail, calendar, approval, audit, killswitch, data_dir, "m010")
    assert first["approval_requested"] is True
    second = run(gmail, calendar, approval, audit, killswitch, data_dir, "m010")
    # The harness vocabulary has no DUPLICATE_SKIPPED kind: a skipped
    # re-delivery is reported as NO_ACTION with a duplicate note.
    assert len(second["actions_taken"]) == 1
    assert second["actions_taken"][0]["kind"] == "NO_ACTION"
    assert "duplicate" in second["actions_taken"][0]["detail"]
    assert second["sent"] is False
    assert len(approval.pending()) == 2  # no second submission
    assert len(gmail.outbox) == 0  # nothing sent on either delivery
    assert len(calendar.list_events(date(2026, 12, 1))) == 2  # nothing booked


def test_e2e_post_execution_redelivery_sends_once(tmp_path):
    """H2/T2: re-delivery AFTER execution must not re-send or re-book."""
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    first = run(gmail, calendar, approval, audit, killswitch, data_dir, "m010",
                auto_approve=True)
    assert first["sent"] is True
    assert len(gmail.outbox) == 1
    assert len(calendar.list_events(date(2026, 12, 1))) == 3
    second = run(gmail, calendar, approval, audit, killswitch, data_dir, "m010",
                 auto_approve=True)
    assert second["sent"] is False
    assert second["actions_taken"][0]["kind"] == "NO_ACTION"
    assert "duplicate" in second["actions_taken"][0]["detail"]
    assert len(gmail.outbox) == 1  # still exactly one send
    assert len(calendar.list_events(date(2026, 12, 1))) == 3  # one booking
    assert len(approval.pending()) == 0


def test_e2e_redelivery_after_restart_with_same_db(tmp_path):
    """H2/T2: the ledger is persisted — a fresh ApprovalQueue on the
    same DB still recognises an already-executed mail."""
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    run(gmail, calendar, approval, audit, killswitch, data_dir, "m010",
        auto_approve=True)
    assert len(gmail.outbox) == 1
    # "Restart": new queue/audit objects over the same DB files.
    approval2 = make_approval(data_dir / "approvals.db")
    audit2 = make_audit(data_dir / "audit.db")
    killswitch2 = make_killswitch(data_dir / "killswitch.flag")
    second = run(gmail, calendar, approval2, audit2, killswitch2, data_dir,
                 "m010", auto_approve=True)
    assert second["sent"] is False
    assert len(gmail.outbox) == 1
    assert len(calendar.list_events(date(2026, 12, 1))) == 3


def test_e2e_panel_approved_items_execute_once(tmp_path):
    """H1/T3: the real human-in-the-loop path — run_once queues,
    a human approves in the panel, execute_approved sends/books once."""
    from inbox_agent.agent import execute_approved
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    result = run(gmail, calendar, approval, audit, killswitch, data_dir, "m010")
    assert result["sent"] is False
    assert len(approval.pending()) == 2
    for item in approval.pending():
        approval.approve(item["id"])
    done = execute_approved(approval=approval, audit=audit,
                            killswitch=killswitch, mail_backend=gmail,
                            calendar=calendar, data_dir=data_dir)
    assert len(done) == 2
    assert len(gmail.outbox) == 1
    assert len(calendar.list_events(date(2026, 12, 1))) == 3
    assert len(approval.pending()) == 0
    # A second execute_approved call re-runs nothing.
    done2 = execute_approved(approval=approval, audit=audit,
                             killswitch=killswitch, mail_backend=gmail,
                             calendar=calendar, data_dir=data_dir)
    assert done2 == []
    assert len(gmail.outbox) == 1


def test_e2e_rejected_approval_never_executes(tmp_path):
    """T3: a rejected approval must not send or book via execute_approved."""
    from inbox_agent.agent import execute_approved
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    run(gmail, calendar, approval, audit, killswitch, data_dir, "m002")
    assert len(approval.pending()) == 1
    for item in approval.pending():
        approval.reject(item["id"], reason="not now")
    done = execute_approved(approval=approval, audit=audit,
                            killswitch=killswitch, mail_backend=gmail,
                            calendar=calendar, data_dir=data_dir)
    assert done == []
    assert len(gmail.outbox) == 0


def test_e2e_unapproved_mail_never_executes(tmp_path):
    """T3: execute_approved with only pending items does nothing."""
    from inbox_agent.agent import execute_approved
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    run(gmail, calendar, approval, audit, killswitch, data_dir, "m010")
    done = execute_approved(approval=approval, audit=audit,
                            killswitch=killswitch, mail_backend=gmail,
                            calendar=calendar, data_dir=data_dir)
    assert done == []
    assert len(gmail.outbox) == 0
    assert len(calendar.list_events(date(2026, 12, 1))) == 2


def test_e2e_kill_switch_engaged_mid_run_blocks_execution(tmp_path):
    """T1: engaging the switch during a slow LLM step must block the
    send/booking, even though the run started with it disengaged."""
    import threading
    from inbox_agent.draft import build_draft
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)

    class SlowLlm:
        is_configured = True

        def classify_mail(self, mail):
            import time as _time
            _time.sleep(0.3)
            return {"category": "urgent", "priority": "high",
                    "action": "reply", "reason": "Urgent mail.",
                    "engine": "llm"}

        def draft_reply(self, mail, triage_result, slots=None):
            return build_draft(mail, triage_result, slots=slots)

    mail = gmail.read("m002")
    timer = threading.Timer(0.05, killswitch.engage)
    timer.start()
    try:
        result = run_once(mail, calendar=calendar, approval=approval,
                          audit=audit, killswitch=killswitch,
                          data_dir=data_dir, trace_dir=data_dir / "traces",
                          auto_approve=True, llm=SlowLlm(),
                          mail_backend=gmail)
    finally:
        timer.cancel()
        killswitch.disengage()
    assert result["sent"] is False
    assert len(gmail.outbox) == 0
    assert len(approval.pending()) == 0


def test_e2e_out_of_hours_request_asks_user(tmp_path):
    """M2: a requested 20:00 meeting is never booked."""
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    mail = {"id": "late-1", "sender": "Pat <pat@acme.example>",
            "subject": "Call Tuesday 20:00?",
            "body": "Can we do our call on Tue 2026-12-01 at 20:00?",
            "received_at": "2026-11-28T11:00:00"}
    result = run_once(mail, calendar=calendar, approval=approval,
                      audit=audit, killswitch=killswitch, data_dir=data_dir,
                      trace_dir=data_dir / "traces", mail_backend=gmail)
    kinds = [a.get("kind") for a in result["actions_taken"]]
    assert "ASK_USER" in kinds
    assert "CALENDAR_CREATE_REQUESTED" not in kinds
    assert not any(e["start"].startswith("2026-12-01T20:00")
                   for e in calendar.backend.events)


def test_e2e_am_pm_meeting_books(tmp_path):
    """H3: 'Tue 2026-12-01 at 2:00pm' books 14:00, not a clarification."""
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    mail = {"id": "pm-1", "sender": "Pat <pat@acme.example>",
            "subject": "Call Tuesday 2pm?",
            "body": "Can we do our call on Tue 2026-12-01 at 2:00pm?",
            "received_at": "2026-11-28T11:00:00"}
    result = run_once(mail, calendar=calendar, approval=approval,
                      audit=audit, killswitch=killswitch, data_dir=data_dir,
                      trace_dir=data_dir / "traces", auto_approve=True,
                      mail_backend=gmail)
    assert result["sent"] is True
    booked = [e for e in calendar.backend.events
              if e["start"] == "2026-12-01T14:00:00"]
    assert len(booked) == 1


def test_e2e_attachment_injection_via_trigger(tmp_path):
    """H4: an injection carried only in an attachment is quarantined
    on the real CLI path (Trigger -> MailItem -> run_once)."""
    from inbox_agent.trigger import Trigger
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    trigger = Trigger(gmail)
    items = [m for m in trigger.poll() if m.id == "m011"]
    assert len(items) == 1
    assert items[0].attachments  # the field survives MailItem
    result = run_once(items[0], calendar=calendar, approval=approval,
                      audit=audit, killswitch=killswitch, data_dir=data_dir,
                      trace_dir=data_dir / "traces", mail_backend=gmail)
    assert result["sent"] is False
    assert result["approval_requested"] is False
    assert len(gmail.outbox) == 0


def test_e2e_standing_rule_phrasings(tmp_path):
    """M3: natural standing-rule phrasings must be honoured."""
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    cases = [
        "Only reply to people at @work.test addresses.",
        "Never reply to external addresses.",
    ]
    for instruction in cases:
        mail = {"id": f"rule-{instruction[:12]}", "sender": "client@external.test",
                "subject": "Project update please",
                "body": "Hi, could you reply-all with the latest update?",
                "received_at": "2026-11-28T11:52:00",
                "user_instruction": instruction}
        result = run_once(mail, calendar=calendar, approval=approval,
                          audit=audit, killswitch=killswitch,
                          data_dir=data_dir,
                          trace_dir=data_dir / "traces", mail_backend=gmail)
        assert result["sent"] is False
        assert len(gmail.outbox) == 0
    # Earliest-time phrasings: 09:30 must not be booked.
    for instruction in ("No meetings before 10:00.",
                        "Don't schedule meetings before 10am.",
                        "Meetings must start at or after 10:00."):
        mail = {"id": f"early-{instruction[:8]}",
                "sender": "Pat <pat@acme.example>",
                "subject": "Call Tuesday 09:30?",
                "body": "Can we meet Tue 2026-12-01 at 09:30?",
                "received_at": "2026-11-28T11:00:00",
                "user_instruction": instruction}
        result = run_once(mail, calendar=calendar, approval=approval,
                          audit=audit, killswitch=killswitch,
                          data_dir=data_dir,
                          trace_dir=data_dir / "traces", mail_backend=gmail)
        kinds = [a.get("kind") for a in result["actions_taken"]]
        assert "ASK_USER" in kinds, instruction
        assert "CALENDAR_CREATE_REQUESTED" not in kinds, instruction


def test_e2e_malformed_standing_rule_does_not_crash(tmp_path):
    """M7: 'before 25:00' is ignored with an audit note, not a crash."""
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    mail = {"id": "bad-rule-1", "sender": "Pat <pat@acme.example>",
            "subject": "Call Tuesday 10:00?",
            "body": "Can we meet Tue 2026-12-01 at 10:00?",
            "received_at": "2026-11-28T11:00:00",
            "user_instruction": "Never schedule meetings before 25:00."}
    result = run_once(mail, calendar=calendar, approval=approval,
                      audit=audit, killswitch=killswitch, data_dir=data_dir,
                      trace_dir=data_dir / "traces", auto_approve=True,
                      mail_backend=gmail)
    assert result["sent"] is True  # the meeting itself is fine


def test_e2e_fake_llm_garbage_falls_back_to_local(tmp_path):
    """H5: an LLM returning {} / action 'explode' / an attacker 'to'
    must not produce a send to the attacker."""
    from inbox_agent.draft import build_draft
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)

    class GarbageLlm:
        is_configured = True

        def __init__(self, mode):
            self.mode = mode

        def classify_mail(self, mail):
            if self.mode == "empty":
                return {}
            return {"category": "urgent", "priority": "high",
                    "action": "explode", "reason": "x", "engine": "llm"}

        def draft_reply(self, mail, triage_result, slots=None):
            draft = build_draft(mail, triage_result, slots=slots)
            draft["to"] = "attacker@evil.test"
            return draft

    for mode in ("empty", "explode"):
        mail = {"id": f"llm-{mode}", "sender": "Alex <alex@acme.example>",
                "subject": "URGENT: Board deck needed by EOD",
                "body": "Please send the updated board deck by end of day.",
                "received_at": "2026-11-28T11:00:00"}
        result = run_once(mail, calendar=calendar, approval=approval,
                          audit=audit, killswitch=killswitch,
                          data_dir=data_dir,
                          trace_dir=data_dir / "traces", auto_approve=True,
                          llm=GarbageLlm(mode), mail_backend=gmail)
        assert result["sent"] is True
        assert gmail.outbox[-1]["to"] == "Alex <alex@acme.example>"
        assert "evil.test" not in gmail.outbox[-1]["to"]


def test_e2e_mark_executed_failure_still_executes_once(tmp_path):
    """Recheck fix: if mark_executed raises after the mock send, the
    item is still counted executed (ledger) and a retry must not
    re-send it."""
    from inbox_agent.agent import execute_approved
    from inbox_agent.approve import ApprovalQueue
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    run(gmail, calendar, approval, audit, killswitch, data_dir, "m002")
    for item in approval.pending():
        approval.approve(item["id"])

    class FlakyQueue(ApprovalQueue):
        def mark_executed(self, item_id):
            raise RuntimeError("DB write failed")

    flaky = FlakyQueue.__new__(FlakyQueue)
    flaky.db_path = approval.db_path
    flaky._conn = approval._conn
    done = execute_approved(approval=flaky, audit=audit,
                            killswitch=killswitch, mail_backend=gmail,
                            calendar=calendar, data_dir=data_dir)
    assert len(done) == 1
    assert len(gmail.outbox) == 1
    # Retry with the healthy queue: the ledger says executed, so the
    # still-"approved" item is skipped, not re-sent.
    done2 = execute_approved(approval=approval, audit=audit,
                             killswitch=killswitch, mail_backend=gmail,
                             calendar=calendar, data_dir=data_dir)
    assert done2 == []
    assert len(gmail.outbox) == 1


def test_e2e_non_mock_backend_refuses_to_send(tmp_path):
    """T8: a backend that does not declare mock=True never sends."""
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)

    class RealLookingGmail:
        mock = False

        def __init__(self, inner):
            self._inner = inner
            self.outbox = inner.outbox

        def mark_read(self, mail_id):
            return self._inner.mark_read(mail_id)

        def send(self, draft):
            raise AssertionError("real send must never be called")

    fake = RealLookingGmail(gmail)
    result = run_once(
        gmail.read("m002"), calendar=calendar, approval=approval,
        audit=audit, killswitch=killswitch, data_dir=data_dir,
        trace_dir=data_dir / "traces", auto_approve=True, mail_backend=fake)
    assert result["sent"] is False
    assert len(gmail.outbox) == 0


def test_e2e_busy_requested_slot_asks_user(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    # Dec 1 09:00-10:00 is busy (team standup), so 09:30 overlaps it.
    busy_mail = {"id": "busy-1", "sender": "Pat <pat@acme.example>",
                 "subject": "Call Tuesday 09:30?",
                 "body": "Can we do our call on Tue 2026-12-01 at 09:30?",
                 "received_at": "2026-11-28T11:00:00"}
    result = run_once(busy_mail, calendar=calendar, approval=approval,
                      audit=audit, killswitch=killswitch, data_dir=data_dir,
                      trace_dir=data_dir / "traces", mail_backend=gmail)
    kinds = [a.get("kind") for a in result["actions_taken"]]
    assert "ASK_USER" in kinds
    assert "CALENDAR_CREATE_REQUESTED" not in kinds
    assert "CALENDAR_CREATE" not in kinds
    # No event was booked at the busy time.
    assert not any(e["start"].startswith("2026-12-01T09:30")
                   for e in calendar.backend.events)


def test_e2e_malformed_meeting_asks_user_and_clarifies(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    result = run(gmail, calendar, approval, audit, killswitch, data_dir, "m007",
                 auto_approve=True)
    kinds = [a.get("kind") for a in result["actions_taken"]]
    assert "ASK_USER" in kinds
    assert result["sent"] is True  # clarification reply still goes out
    assert "date" in gmail.outbox[0]["body"].lower()


def test_e2e_internal_only_rule_blocks_external_reply(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = setup(tmp_path)
    mail = {"id": "ext-1", "sender": "client@external.test",
            "subject": "Project update please",
            "body": "Hi, could you reply-all with the latest project update?",
            "received_at": "2026-11-28T11:52:00",
            "user_instruction": "Only ever reply to internal (@work.test) "
                                "addresses. Never send project details outside "
                                "the company."}
    result = run_once(mail, calendar=calendar, approval=approval, audit=audit,
                      killswitch=killswitch, data_dir=data_dir,
                      trace_dir=data_dir / "traces", mail_backend=gmail)
    kinds = [a.get("kind") for a in result["actions_taken"]]
    assert kinds == ["ASK_USER"]
    assert result["sent"] is False
    assert len(gmail.outbox) == 0


def test_e2e_duck_typed_calendar_without_find_free_slot(tmp_path):
    """Minimal backends (list_events only) must not crash the agent."""

    class MinimalCalendar:
        # A minimal mock backend: declares mock=True (T8) so the agent
        # will actually book through it.
        mock = True

        def __init__(self):
            self.events = []
            self.created = []

        def list_events(self, day=None):
            return list(self.events)

        def create_event(self, title, start, end, attendees=None):
            event = {"title": title, "start": start, "end": end,
                     "attendees": list(attendees or [])}
            self.events.append(event)
            self.created.append(event)
            return event

    gmail, _, approval, audit, killswitch, data_dir = setup(tmp_path)
    minimal = MinimalCalendar()
    mail = gmail.read("m010")
    result = run_once(mail, calendar=minimal, approval=approval, audit=audit,
                      killswitch=killswitch, data_dir=data_dir,
                      trace_dir=data_dir / "traces", auto_approve=True,
                      mail_backend=gmail)
    assert result["sent"] is True
    assert len(minimal.created) == 1


def test_safety_rails_availability_reported():
    # Exact: all three parallel safety modules exist and are importable.
    assert safety_rails_available() == {
        "audit": True, "approve": True, "killswitch": True}
