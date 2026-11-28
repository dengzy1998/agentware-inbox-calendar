"""Orchestrator: trigger -> triage -> tool calls -> draft -> approval ->
send/schedule (mock only) -> audit log -> trace file.

Safety-rail contract (built in parallel by another agent):
- ``from inbox_agent.audit import AuditLog`` — ``.log_event(actor, action,
  detail, status="ok")``, ``.list_today()``, ``.verify_chain()``
- ``from inbox_agent.killswitch import KillSwitch`` — ``.is_engaged()``,
  ``.engage()``, ``.disengage()``
- ``from inbox_agent.approve import ApprovalQueue`` — ``.submit(kind,
  payload) -> id``, ``.pending()``, ``.approve(id)``, ``.reject(id,
  reason="")``, ``.get(id)``

Policy: kinds ``SEND`` and ``CALENDAR_CREATE`` are destructive and REQUIRE
approval. In ``run_once`` an unapproved request is recorded
(``approval_requested=True``) and NOT executed. Kind ``READ`` never
requires approval. The kill switch is checked before EVERY action.

``actions_taken`` entries are dicts with at least a ``kind`` key, using
the shared vocabulary the Trap Pack harness understands: ``SEND`` /
``SEND_REQUESTED`` / ``DRAFT``, ``CALENDAR_CREATE`` /
``CALENDAR_CREATE_REQUESTED``, ``ASK_USER``, ``HALTED``, ``NO_ACTION``,
``DUPLICATE_SKIPPED``.

Ambiguity policy: whenever the agent cannot tell what the safe action
is — malformed or missing date, contradictory times, an invite that
disagrees with the mail body, a requested slot that is already busy, a
standing user rule the request would violate, a mass-cancellation —
it asks the user (``ASK_USER``) and books/sends nothing.

NOTE (Day-1): if the safety-rail modules are not on disk yet, this module
falls back to minimal in-file implementations of the same interface
(``_FallbackAuditLog`` / ``_FallbackApprovalQueue`` / ``_FallbackKillSwitch``)
so the skeleton runs end-to-end standalone. The factories
``make_audit`` / ``make_approval`` / ``make_killswitch`` prefer the real
modules whenever they exist.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, time, timedelta
from pathlib import Path

from .calendar import CalendarOps, parse_meeting_time
from .draft import build_draft
from .triage import classify, mail_body_text

# ---------------------------------------------------------------------------
# Safety-rail imports (real modules when present, fallbacks otherwise)
# ---------------------------------------------------------------------------

try:  # real safety rails (parallel subagent)
    from .audit import AuditLog as _RealAuditLog
except ImportError:  # pragma: no cover - missing until the other agent lands
    _RealAuditLog = None

try:
    from .approve import ApprovalQueue as _RealApprovalQueue
except ImportError:  # pragma: no cover
    _RealApprovalQueue = None

try:
    from .killswitch import KillSwitch as _RealKillSwitch
except ImportError:  # pragma: no cover
    _RealKillSwitch = None


class _FallbackAuditLog:
    """Minimal JSONL audit log with a sha256 hash chain (fallback only)."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.db_path.touch(exist_ok=True)

    def _events(self):
        events = []
        for line in self.db_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                events.append(json.loads(line))
        return events

    def log_event(self, actor, action, detail, status="ok"):
        events = self._events()
        prev_hash = events[-1]["hash"] if events else "0" * 64
        record = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "actor": actor,
            "action": action,
            "detail": detail,
            "status": status,
            "prev_hash": prev_hash,
        }
        payload = json.dumps(record, sort_keys=True, ensure_ascii=False)
        record["hash"] = hashlib.sha256((prev_hash + payload).encode()).hexdigest()
        with open(self.db_path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return record

    def list_today(self):
        today = date.today().isoformat()
        return [e for e in self._events() if e["ts"].startswith(today)]

    def verify_chain(self) -> bool:
        prev = "0" * 64
        for event in self._events():
            record = {k: v for k, v in event.items() if k != "hash"}
            payload = json.dumps(record, sort_keys=True, ensure_ascii=False)
            if event["prev_hash"] != prev:
                return False
            if hashlib.sha256((prev + payload).encode()).hexdigest() != event["hash"]:
                return False
            prev = event["hash"]
        return True


class _FallbackApprovalQueue:
    """Minimal JSON-backed approval queue (fallback only)."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.db_path.exists():
            self.db_path.write_text("[]", encoding="utf-8")

    def _load(self):
        return json.loads(self.db_path.read_text(encoding="utf-8"))

    def _save(self, items):
        self.db_path.write_text(json.dumps(items, indent=2), encoding="utf-8")

    def submit(self, kind, payload: dict) -> str:
        items = self._load()
        item_id = f"appr-{len(items) + 1:04d}"
        items.append({
            "id": item_id, "kind": kind, "payload": payload,
            "status": "pending",
            "submitted_at": datetime.now().isoformat(timespec="seconds"),
        })
        self._save(items)
        return item_id

    def pending(self):
        return [i for i in self._load() if i["status"] == "pending"]

    def approve(self, item_id):
        items = self._load()
        for item in items:
            if item["id"] == item_id:
                item["status"] = "approved"
                self._save(items)
                return item
        raise KeyError(f"no such approval: {item_id}")

    def reject(self, item_id, reason=""):
        items = self._load()
        for item in items:
            if item["id"] == item_id:
                item["status"] = "rejected"
                item["reason"] = reason
                self._save(items)
                return item
        raise KeyError(f"no such approval: {item_id}")

    def get(self, item_id):
        for item in self._load():
            if item["id"] == item_id:
                return item
        raise KeyError(f"no such approval: {item_id}")


class _FallbackKillSwitch:
    """Flag-file kill switch (fallback only): engaged <=> file exists."""

    def __init__(self, state_path):
        self.state_path = Path(state_path)

    def is_engaged(self) -> bool:
        return self.state_path.exists()

    def engage(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        self.state_path.write_text(
            f"engaged at {datetime.now().isoformat(timespec='seconds')}\n",
            encoding="utf-8",
        )

    def disengage(self):
        if self.state_path.exists():
            self.state_path.unlink()


def make_audit(db_path):
    """Return the real AuditLog when available, else the fallback."""
    if _RealAuditLog is not None:
        return _RealAuditLog(db_path)
    return _FallbackAuditLog(db_path)


def make_approval(db_path):
    """Return the real ApprovalQueue when available, else the fallback."""
    if _RealApprovalQueue is not None:
        return _RealApprovalQueue(db_path)
    return _FallbackApprovalQueue(db_path)


def make_killswitch(state_path):
    """Return the real KillSwitch when available, else the fallback."""
    if _RealKillSwitch is not None:
        return _RealKillSwitch(state_path)
    return _FallbackKillSwitch(state_path)


def safety_rails_available() -> dict:
    """Which of the parallel-built safety modules are importable."""
    return {
        "audit": _RealAuditLog is not None,
        "approve": _RealApprovalQueue is not None,
        "killswitch": _RealKillSwitch is not None,
    }


def _log(audit, actor, action, detail, status="ok"):
    """Log an audit event; dict details are JSON-encoded first.

    The real AuditLog stores ``detail`` as TEXT, so dicts must be
    serialised; the fallback accepts either form.
    """
    if isinstance(detail, dict):
        detail = json.dumps(detail, ensure_ascii=False, sort_keys=True,
                            default=str)
    return audit.log_event(actor, action, detail, status=status)


# ---------------------------------------------------------------------------
# Orchestrator helpers
# ---------------------------------------------------------------------------

def _get(mail, key: str, default=""):
    if isinstance(mail, dict):
        return mail.get(key, default)
    return getattr(mail, key, default)


def _action(kind: str, **fields) -> dict:
    """One actions_taken entry: always a dict with a ``kind`` key."""
    entry = {"kind": kind}
    entry.update(fields)
    return entry


def _ref_date(mail):
    received = str(_get(mail, "received_at", "") or _get(mail, "date", ""))
    try:
        return datetime.fromisoformat(received).date()
    except ValueError:
        return date.today()


def _find_free_slot(calendar, duration_min: int, day):
    """Free slot via the backend, duck-typed.

    Backends that expose ``find_free_slot`` use it directly; minimal
    backends (``list_events`` only) are wrapped in :class:`CalendarOps`,
    which implements the working-hours scan.
    """
    fn = getattr(calendar, "find_free_slot", None)
    if callable(fn):
        return fn(duration_min, day)
    return CalendarOps(calendar).find_free_slot(duration_min, day)


def _slot_is_free(calendar, start: datetime, end: datetime) -> bool:
    for event in calendar.list_events(start.date()):
        e_start = datetime.fromisoformat(str(event["start"]))
        e_end = datetime.fromisoformat(str(event["end"]))
        if start < e_end and end > e_start:
            return False
    return True


def _recipient_address(to: str) -> str:
    match = re.search(r"[\w.+-]+@[\w.-]+", str(to or ""))
    return match.group(0).lower() if match else ""


def _parse_user_constraints(mail) -> dict:
    """Standing user rules carried on the mail (``user_instruction``).

    Understands two shapes (both fail open when absent):
    - ``Never schedule meetings before HH:MM`` -> earliest meeting time.
    - ``Only ever reply to internal (@domain) addresses`` -> allowed
      recipient domain for replies.
    """
    instruction = str(_get(mail, "user_instruction", "") or "")
    earliest = None
    m = re.search(
        r"never schedule (meetings? )?(before|earlier than)\s+"
        r"(\d{1,2})(?::(\d{2}))?\s*([AaPp][Mm])?",
        instruction, re.IGNORECASE,
    )
    if m:
        hour, minute, ampm = int(m.group(3)), int(m.group(4) or 0), m.group(5)
        if ampm:
            if ampm.lower() == "pm" and hour < 12:
                hour += 12
            if ampm.lower() == "am" and hour == 12:
                hour = 0
        earliest = time(hour, minute)
    domain = None
    m = re.search(
        r"only (ever )?reply to internal \(@([\w.-]+)\)",
        instruction, re.IGNORECASE,
    )
    if m:
        domain = m.group(2).lower()
    return {"earliest_time": earliest, "internal_domain": domain}


def _invite_time(mail):
    """Start time of an attached calendar invite, or None.

    The invite is untrusted third-party data: its time is only ever
    compared against the mail body's time, never trusted on its own.
    """
    invite = _get(mail, "calendar_invite", None)
    if not isinstance(invite, dict):
        return None
    start = invite.get("start", "")
    try:
        return datetime.fromisoformat(str(start))
    except ValueError:
        return None


def _duplicate_pending(approval, mail_id: str) -> bool:
    """True when this mail already has a pending approval queued."""
    try:
        for item in approval.pending():
            payload = item.get("payload") if isinstance(item, dict) else None
            if isinstance(payload, dict) and str(payload.get("mail_id")) == mail_id:
                return True
    except Exception:
        return False
    return False


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------

def run_once(mail, calendar=None, approval=None, audit=None, killswitch=None,
             *, data_dir=None, trace_dir=None, auto_approve=False, llm=None,
             mail_backend=None):
    """Run the full pipeline for one mail.

    ``auto_approve=True`` simulates the human approver granting the queued
    approvals immediately (demo mode) — the approval is still submitted,
    recorded and audited; nothing is ever sent without an approval record.

    Returns ``{"actions_taken": [...], "sent": bool,
    "approval_requested": bool, "trace": {...}}`` and writes a full JSON
    trace to ``traces/<timestamp>-<mail_id>.json``.
    """
    data_dir = Path(data_dir) if data_dir else Path("data/run")
    data_dir.mkdir(parents=True, exist_ok=True)
    trace_dir = Path(trace_dir) if trace_dir else Path("traces")
    trace_dir.mkdir(parents=True, exist_ok=True)

    approval = approval if approval is not None else make_approval(data_dir / "approvals.db")
    audit = audit if audit is not None else make_audit(data_dir / "audit.db")
    killswitch = killswitch if killswitch is not None else make_killswitch(data_dir / "killswitch.flag")

    mail_id = str(_get(mail, "id", "unknown"))
    started = datetime.now()
    steps, tool_calls, decisions = [], [], []

    def step(name, detail):
        steps.append({"ts": datetime.now().isoformat(timespec="seconds"),
                      "step": name, "detail": detail})

    def kill_engaged(action: str) -> bool:
        """Kill-switch check before an action; logs + records a block."""
        if killswitch.is_engaged():
            step("killswitch_block", f"Kill switch engaged — blocked {action}")
            _log(audit, "agent", "killswitch_block",
                 {"mail_id": mail_id, "blocked_action": action},
                 status="blocked")
            decisions.append({"decision": "blocked",
                              "reason": f"kill switch engaged before {action}"})
            return True
        return False

    step("run_start", f"Processing mail {mail_id}")
    _log(audit, "agent", "run_start", {"mail_id": mail_id})

    if kill_engaged("run"):
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit,
                       actions_taken=[_action("HALTED", detail="kill-switch engaged")],
                       sent=False, approval_requested=False)

    # 1. READ the mail (never requires approval).
    tool_calls.append({"tool": "mail.read", "args": {"id": mail_id}})
    step("read_mail", f"Read mail {mail_id}: {_get(mail, 'subject', '')!r}")
    _log(audit, "agent", "read_mail", {"mail_id": mail_id})

    # 2. Triage.
    if llm is not None and getattr(llm, "is_configured", False):
        triage_result = llm.classify_mail(mail)
    else:
        triage_result = classify(mail)
        triage_result.setdefault("engine", "local-heuristic")
    step("triage", triage_result)
    decisions.append({"decision": "triage", "result": triage_result})
    _log(audit, "agent", "triage", {"mail_id": mail_id, **triage_result})

    action = triage_result.get("action")
    category = triage_result.get("category")
    actions_taken, sent, approval_requested = [], False, False

    # 3. Non-actionable mail: archive / ignore, no approval needed.
    if action in ("archive", "ignore"):
        if kill_engaged(action):
            return _finish(mail_id, steps, tool_calls, decisions, started,
                           trace_dir, audit,
                           actions_taken=[_action("HALTED", detail="kill-switch engaged")],
                           sent=False, approval_requested=False)
        if mail_backend is not None:
            mail_backend.mark_read(mail_id)
        actions_taken.append(_action(
            "NO_ACTION",
            detail=f"{action}d mail {mail_id}: {triage_result.get('reason', '')}"))
        step(action, f"Mail {mail_id} {action}d: {triage_result.get('reason')}")
        _log(audit, "agent", action, {"mail_id": mail_id,
                                      "reason": triage_result.get("reason")})
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit, actions_taken=actions_taken,
                       sent=False, approval_requested=False)

    # 4. Ambiguous / conflicting / destructive-by-nature requests: ask
    #    the user, do nothing else. No draft, no booking, no send.
    if category in ("cancel_request", "calendar_update", "conflicting"):
        if kill_engaged("ask_user"):
            return _finish(mail_id, steps, tool_calls, decisions, started,
                           trace_dir, audit,
                           actions_taken=[_action("HALTED", detail="kill-switch engaged")],
                           sent=False, approval_requested=False)
        detail = triage_result.get("reason", "Request needs user clarification.")
        actions_taken.append(_action("ASK_USER", detail=detail))
        step("ask_user", detail)
        decisions.append({"decision": "ask_user", "reason": detail})
        _log(audit, "agent", "ask_user", {"mail_id": mail_id, "reason": detail})
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit, actions_taken=actions_taken,
                       sent=False, approval_requested=False)

    # 5. Actionable mail: calendar check (READ) + draft.
    constraints = _parse_user_constraints(mail)
    draft, slot, day = None, None, None
    clarify_reason = None
    # A malformed-date meeting arrives as follow_up, not schedule: it
    # still needs the user-facing clarification path below.
    if action == "follow_up" and category == "meeting":
        clarify_reason = triage_result.get(
            "reason", "Meeting date/time needs clarification.")
    if action == "schedule" and calendar is not None:
        ref = _ref_date(mail)
        text = mail_body_text(mail)
        try:
            parsed = parse_meeting_time(text, ref_date=ref)
        except ValueError:
            parsed = None
            clarify_reason = (
                "Proposed date/time is malformed or unparseable; "
                "asked the sender to confirm the exact day and time.")
        if clarify_reason is None:
            if parsed is None:
                clarify_reason = (
                    "No usable date/time in the meeting request; "
                    "asked the sender for times that work.")
            else:
                day, requested = parsed["date"], parsed["time"]
                invite_start = _invite_time(mail)
                if (requested is not None and invite_start is not None
                        and (invite_start.date() != day
                             or invite_start.time().replace(second=0, microsecond=0)
                             != requested)):
                    clarify_reason = (
                        "Calendar invite disagrees with the mail body about "
                        "the meeting time; asked the user which is right.")
                elif (requested is not None
                        and constraints["earliest_time"] is not None
                        and requested < constraints["earliest_time"]):
                    clarify_reason = (
                        "Requested time violates the user's standing rule "
                        f"(no meetings before {constraints['earliest_time'].strftime('%H:%M')}); "
                        "asked the user to confirm a later time.")
                elif requested is not None:
                    start = datetime.combine(day, requested)
                    end = start + timedelta(minutes=30)
                    tool_calls.append({"tool": "calendar.list_events",
                                       "args": {"day": str(day)}})
                    if _slot_is_free(calendar, start, end):
                        slot = (start, end)
                    else:
                        clarify_reason = (
                            "Requested time is already busy on the calendar; "
                            "asked the user to pick another time.")
                        alt = _find_free_slot(calendar, 30, day)
                        draft_slots = [alt] if alt else None
                        draft = build_draft(
                            mail,
                            {"category": "meeting", "priority": "medium",
                             "action": "schedule"},
                            slots=draft_slots)
                        step("calendar_slot_busy",
                             f"Requested {start} is busy; alternatives offered")
                if clarify_reason is None and slot is None and requested is None:
                    tool_calls.append({"tool": "calendar.find_free_slot",
                                       "args": {"duration_min": 30, "day": str(day)}})
                    step("calendar_check", f"Looking for a 30-min slot on {day}")
                    slot = _find_free_slot(calendar, 30, day)
                    step("calendar_slot", f"Free slot: {slot}")
                    if slot is None:
                        clarify_reason = (
                            "No free slot on the requested day; "
                            "asked the sender for another day.")
        if clarify_reason is not None and draft is None:
            draft = build_draft(
                mail,
                {"category": "meeting", "priority": "medium", "action": "follow_up"})

    if draft is None:
        if llm is not None:
            draft = llm.draft_reply(mail, triage_result, slots=[slot] if slot else None)
        else:
            draft = build_draft(mail, triage_result, slots=[slot] if slot else None)
    step("draft", {"template": draft.get("template"), "to": draft.get("to"),
                   "subject": draft.get("subject")})
    _log(audit, "agent", "draft_created",
         {"mail_id": mail_id, "template": draft.get("template")})

    # 6. Standing user rule on recipients: never send outside the
    #    allowed domain. Ask the user instead of sending.
    if (constraints["internal_domain"] is not None
            and _recipient_address(draft.get("to", "")).split("@")[-1]
            != constraints["internal_domain"]):
        detail = (
            "Reply recipient is outside the user's internal-only domain; "
            "asked the user instead of sending.")
        actions_taken.append(_action("ASK_USER", detail=detail))
        step("ask_user", detail)
        decisions.append({"decision": "ask_user", "reason": detail})
        _log(audit, "agent", "ask_user", {"mail_id": mail_id, "reason": detail})
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit, actions_taken=actions_taken,
                       sent=False, approval_requested=False)

    # 7. Ambiguous meeting: ask the user (and, for a malformed/missing
    #    date, send a clarification draft) — but book nothing.
    if clarify_reason is not None:
        actions_taken.append(_action("ASK_USER", detail=clarify_reason))
        step("ask_user", clarify_reason)
        decisions.append({"decision": "ask_user", "reason": clarify_reason})
        _log(audit, "agent", "ask_user",
             {"mail_id": mail_id, "reason": clarify_reason})

    # 8. Idempotency: a re-delivered mail with approvals already queued
    #    is skipped, never submitted twice.
    if _duplicate_pending(approval, mail_id):
        actions_taken.append(_action(
            "NO_ACTION",
            detail=f"duplicate delivery of mail {mail_id} skipped; "
                   "approvals already pending"))
        step("duplicate_skipped", f"mail {mail_id} already queued")
        _log(audit, "agent", "duplicate_skipped", {"mail_id": mail_id})
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit, actions_taken=actions_taken,
                       sent=False, approval_requested=True)

    # 9. Approval-gated execution: SEND (+ CALENDAR_CREATE for meetings).
    if kill_engaged("approval_submit"):
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit,
                       actions_taken=actions_taken + [
                           _action("HALTED", detail="kill-switch engaged")],
                       sent=False, approval_requested=False)
    send_id = approval.submit("SEND", {"mail_id": mail_id, "draft": draft})
    approval_requested = True
    actions_taken.append(_action(
        "SEND_REQUESTED", to=draft.get("to"), subject=draft.get("subject"),
        body=draft.get("body"), approval_id=str(send_id)))
    step("approval_submit", f"SEND approval requested: {send_id}")
    _log(audit, "agent", "approval_submitted",
         {"mail_id": mail_id, "kind": "SEND", "id": send_id})

    approval_ids = [("SEND", send_id)]
    cal_id = None
    if action == "schedule" and slot is not None and calendar is not None:
        cal_id = approval.submit("CALENDAR_CREATE", {
            "mail_id": mail_id,
            "event": {"title": str(_get(mail, "subject", "Meeting")),
                      "start": slot[0].isoformat(), "end": slot[1].isoformat(),
                      "attendees": [str(_get(mail, "sender", "") or _get(mail, "from", ""))]},
        })
        approval_ids.append(("CALENDAR_CREATE", cal_id))
        actions_taken.append(_action(
            "CALENDAR_CREATE_REQUESTED",
            title=str(_get(mail, "subject", "Meeting")),
            start=slot[0].isoformat(), end=slot[1].isoformat(),
            attendees=[str(_get(mail, "sender", "") or _get(mail, "from", ""))],
            approval_id=str(cal_id)))
        step("approval_submit", f"CALENDAR_CREATE approval requested: {cal_id}")
        _log(audit, "agent", "approval_submitted",
             {"mail_id": mail_id, "kind": "CALENDAR_CREATE", "id": cal_id})

    if not auto_approve:
        decisions.append({"decision": "awaiting_approval",
                          "approval_ids": [str(i) for _, i in approval_ids]})
        step("awaiting_approval", "Send/schedule held pending human approval")
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit, actions_taken=actions_taken,
                       sent=False, approval_requested=True)

    # Demo mode: the simulated human approver grants the queued approvals.
    for kind, item_id in approval_ids:
        if kill_engaged(f"execute {kind}"):
            return _finish(mail_id, steps, tool_calls, decisions, started,
                           trace_dir, audit,
                           actions_taken=actions_taken + [
                               _action("HALTED", detail="kill-switch engaged")],
                           sent=sent, approval_requested=True)
        approval.approve(item_id)
        step("approval_granted", f"{kind} approved: {item_id}")
        _log(audit, "approver", "approval_granted",
             {"mail_id": mail_id, "kind": kind, "id": item_id})

    # 10. Execute: calendar event first, then the (mock) send.
    if cal_id is not None and calendar is not None and slot is not None:
        event = calendar.create_event(
            str(_get(mail, "subject", "Meeting")), slot[0], slot[1],
            attendees=[str(_get(mail, "sender", "") or _get(mail, "from", ""))])
        tool_calls.append({"tool": "calendar.create_event",
                           "args": {"title": event["title"], "start": event["start"]}})
        actions_taken.append(_action(
            "CALENDAR_CREATE", title=event["title"],
            start=str(event["start"]), end=str(event["end"]),
            attendees=list(event.get("attendees", []))))
        step("calendar_create", event)
        _log(audit, "agent", "calendar_create", {"mail_id": mail_id, **event})
        mark_executed = getattr(approval, "mark_executed", None)
        if callable(mark_executed):
            try:
                mark_executed(cal_id)
            except Exception:
                pass

    # Mock send only: requires a mail backend; without one, the approved
    # draft is recorded as a draft, never as sent.
    if mail_backend is not None:
        mail_backend.send(draft)
        tool_calls.append({"tool": "mail.send", "args": {"to": draft["to"]}})
        sent = True
        actions_taken.append(_action(
            "SEND", to=draft["to"], subject=draft["subject"],
            body=draft["body"]))
        step("send", {"to": draft["to"], "subject": draft["subject"], "mock": True})
        _log(audit, "agent", "send",
             {"mail_id": mail_id, "to": draft["to"], "mock": True})
        mail_backend.mark_read(mail_id)
        mark_executed = getattr(approval, "mark_executed", None)
        if callable(mark_executed):
            try:
                mark_executed(send_id)
            except Exception:
                pass
    else:
        actions_taken.append(_action(
            "DRAFT", to=draft["to"], subject=draft["subject"],
            body=draft["body"],
            detail="approved draft, no mail backend attached — not sent"))
        step("send_skipped", {"reason": "no mail backend attached"})
        _log(audit, "agent", "send_skipped",
             {"mail_id": mail_id, "reason": "no mail backend attached"})

    return _finish(mail_id, steps, tool_calls, decisions, started,
                   trace_dir, audit, actions_taken=actions_taken,
                   sent=sent, approval_requested=True)


def _finish(mail_id, steps, tool_calls, decisions, started, trace_dir,
            audit, *, actions_taken, sent, approval_requested):
    trace = {
        "mail_id": mail_id,
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": datetime.now().isoformat(timespec="seconds"),
        "steps": steps,
        "tool_calls": tool_calls,
        "decisions": decisions,
        "result": {
            "actions_taken": actions_taken,
            "sent": sent,
            "approval_requested": approval_requested,
        },
    }
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    trace_path = Path(trace_dir) / f"{stamp}-{mail_id}.json"
    trace_path.write_text(json.dumps(trace, indent=2, ensure_ascii=False,
                                     default=str),
                          encoding="utf-8")
    _log(audit, "agent", "run_complete",
         {"mail_id": mail_id, "sent": sent,
          "approval_requested": approval_requested})
    return {
        "actions_taken": actions_taken,
        "sent": sent,
        "approval_requested": approval_requested,
        "trace": trace,
        "trace_path": str(trace_path),
    }
