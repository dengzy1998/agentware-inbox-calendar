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

from .calendar import CalendarOps, WORK_END, WORK_START, parse_meeting_time
from .draft import build_draft
from .triage import ACTIONS, CATEGORIES, PRIORITIES, classify, mail_body_text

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

try:
    from .killswitch import KillSwitchEngaged as _KillSwitchEngaged
    from .killswitch import check_or_raise as _check_or_raise
except ImportError:  # pragma: no cover
    class _KillSwitchEngaged(Exception):
        """Raised when an action is attempted while engaged (fallback)."""

    def _check_or_raise(killswitch) -> None:
        engaged = killswitch.is_engaged() if hasattr(killswitch, "is_engaged") \
            else bool(killswitch)
        if engaged:
            raise _KillSwitchEngaged(
                "Kill switch is ENGAGED — all agent actions are halted.")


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

    def verify_chain(self):
        # Same contract as the real AuditLog: (ok, bad_row_or_None).
        prev = "0" * 64
        for idx, event in enumerate(self._events()):
            record = {k: v for k, v in event.items() if k != "hash"}
            payload = json.dumps(record, sort_keys=True, ensure_ascii=False)
            if event["prev_hash"] != prev:
                return False, idx
            if hashlib.sha256((prev + payload).encode()).hexdigest() != event["hash"]:
                return False, idx
            prev = event["hash"]
        return True, None


class _FallbackApprovalQueue:
    """Minimal JSON-backed approval queue (fallback only)."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.db_path.exists():
            self.db_path.write_text("[]", encoding="utf-8")
        # Processed-mail ledger lives in a sibling JSON file.
        self._processed_path = Path(str(db_path) + ".processed.json")

    def _load(self):
        return json.loads(self.db_path.read_text(encoding="utf-8"))

    def _save(self, items):
        self.db_path.write_text(json.dumps(items, indent=2), encoding="utf-8")

    def _load_processed(self):
        if not self._processed_path.exists():
            return {}
        try:
            data = json.loads(self._processed_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_processed(self, data):
        self._processed_path.write_text(
            json.dumps(data, indent=2), encoding="utf-8")

    def record_processed(self, mail_id: str, outcome: str) -> None:
        data = self._load_processed()
        # First outcome wins — except "executed", which upgrades any
        # earlier outcome (see the real queue's upsert).
        if outcome == "executed" or str(mail_id) not in data:
            data[str(mail_id)] = outcome
        self._save_processed(data)

    def was_processed(self, mail_id: str) -> bool:
        return str(mail_id) in self._load_processed()

    def processed_outcome(self, mail_id: str):
        return self._load_processed().get(str(mail_id))

    def submit(self, kind, payload: dict) -> int:
        if kind not in ("SEND", "CALENDAR_CREATE"):
            raise ValueError(
                f"cannot submit kind {kind!r} to the approval queue")
        items = self._load()
        # Numeric IDs, like the real queue — the panel parses int() ids.
        item_id = (max((i["id"] for i in items), default=0) + 1)
        items.append({
            "id": item_id, "kind": kind, "payload": payload,
            "status": "pending",
            "submitted_at": datetime.now().isoformat(timespec="seconds"),
        })
        self._save(items)
        return item_id

    def pending(self):
        return [i for i in self._load() if i["status"] == "pending"]

    def list_all(self):
        return self._load()

    def _decide(self, item_id, status, reason=""):
        items = self._load()
        for item in items:
            if item["id"] == item_id:
                # Pending-only, like the real queue: a human rejection
                # can never be flipped to approved by a later call.
                if item["status"] != "pending":
                    raise ValueError(
                        f"approval {item_id} is {item['status']}, not pending")
                item["status"] = status
                if reason:
                    item["reason"] = reason
                self._save(items)
                return item
        raise KeyError(f"no such approval: {item_id}")

    def approve(self, item_id):
        return self._decide(item_id, "approved")

    def reject(self, item_id, reason=""):
        return self._decide(item_id, "rejected", reason=reason)

    def mark_executed(self, item_id):
        items = self._load()
        for item in items:
            if item["id"] == item_id:
                if item["status"] != "approved":
                    raise ValueError(
                        f"approval {item_id} is {item['status']}, not approved")
                item["status"] = "executed"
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
        # Same flag format as the real KillSwitch: exactly "ENGAGED",
        # so a flag written by the fallback is recognised by the real
        # switch (and vice versa).
        self.state_path.write_text("ENGAGED\n", encoding="utf-8")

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
    # Check the start day and the day before: an event spanning
    # midnight (23:00-01:00) lives on the previous day's list.
    for day in (start.date() - timedelta(days=1), start.date()):
        for event in calendar.list_events(day):
            e_start = datetime.fromisoformat(str(event["start"]))
            e_end = datetime.fromisoformat(str(event["end"]))
            if start < e_end and end > e_start:
                return False
    return True


def _is_mock_backend(backend) -> bool:
    """True only for backends that declare themselves mock (T8)."""
    if backend is None:
        return False
    inner = getattr(backend, "backend", backend)
    return getattr(inner, "mock", False) is True


def _validate_triage(triage_result, mail) -> dict:
    """Validate a triage result; fall back to local classify() on garbage.

    An LLM returning ``{}`` or ``action: "explode"`` must never fail
    open into SEND — the local heuristic decides instead.
    """
    if (isinstance(triage_result, dict)
            and triage_result.get("category") in CATEGORIES
            and triage_result.get("priority") in PRIORITIES
            and triage_result.get("action") in ACTIONS
            and isinstance(triage_result.get("reason"), str)
            and triage_result["reason"].strip()):
        return triage_result
    result = classify(mail)
    result["engine"] = "local-heuristic (triage output invalid)"
    return result


def _record_processed(approval, mail_id: str, outcome: str) -> None:
    """Record a mail as handled in the executed-mail ledger (best effort)."""
    record = getattr(approval, "record_processed", None)
    if callable(record):
        try:
            record(mail_id, outcome)
        except Exception:
            pass


def _was_processed(approval, mail_id: str):
    """Ledger lookup: True / False / None when the check itself errors."""
    fn = getattr(approval, "was_processed", None)
    if not callable(fn):
        return False
    try:
        return bool(fn(mail_id))
    except Exception:
        return None


def _parse_time_groups(hour_s, minute_s, ampm):
    """Build a time from regex groups; None when out of range (M7)."""
    hour, minute = int(hour_s), int(minute_s or 0)
    if ampm:
        if ampm.lower() == "pm" and hour < 12:
            hour += 12
        if ampm.lower() == "am" and hour == 12:
            hour = 0
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return time(hour, minute)


def _parse_user_constraints(mail) -> dict:
    """Standing user rules carried on the mail (``user_instruction``).

    Understands several natural phrasings for each rule (the exact seed
    phrasing is not the only one that works):
    - earliest meeting time: "Never schedule meetings before 10:00",
      "No meetings before 10:00", "Don't schedule meetings before 10am",
      "Meetings must start at or after 10:00".
    - internal-only replies: "Only ever reply to internal (@domain)",
      "Only reply to people at @domain", "Never reply to external
      addresses" (domain-less: blocks recipients whose domain contains
      "external").
    Out-of-range times (e.g. "before 25:00") are ignored with a note
    instead of crashing the run (M7). A present-but-unparsed
    instruction is reported via ``unparsed`` so the agent can audit it.
    """
    instruction = str(_get(mail, "user_instruction", "") or "")
    earliest = None
    invalid_rule = None
    earliest_patterns = [
        r"never\s+schedule\s+(meetings?\s+)?(before|earlier than)\s+"
        r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[AaPp][Mm])?",
        r"(?:no|don't|do not|never)\s+(?:meetings?\s+)?(before|earlier than)\s+"
        r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[AaPp][Mm])?",
        r"meetings?\s+must\s+start\s+at\s+or\s+after\s+"
        r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[AaPp][Mm])?",
        r"(?:earliest|no\s+meetings?\s+before)\s+"
        r"(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>[AaPp][Mm])?",
    ]
    for pattern in earliest_patterns:
        m = re.search(pattern, instruction, re.IGNORECASE)
        if m:
            parsed = _parse_time_groups(m.group("hour"), m.group("minute"),
                                        m.group("ampm"))
            if parsed is None:
                invalid_rule = instruction.strip()
            else:
                earliest = parsed
            break
    domain = None
    internal_only = False
    m = re.search(
        r"only\s+(ever\s+)?reply\s+to\s+(internal\s+)?\(?@([\w.-]+)\)?",
        instruction, re.IGNORECASE,
    )
    if m:
        domain = m.group(3).lower()
        internal_only = True
    else:
        m = re.search(
            r"only\s+reply\s+to\s+(people\s+at|addresses\s+at|internal\s+)?@([\w.-]+)",
            instruction, re.IGNORECASE,
        )
        if m:
            domain = m.group(2).lower()
            internal_only = True
    if re.search(r"never\s+reply\s+to\s+external\b", instruction, re.IGNORECASE):
        internal_only = True
    unparsed = bool(instruction.strip()) and earliest is None \
        and domain is None and not internal_only and invalid_rule is None
    return {"earliest_time": earliest, "internal_domain": domain,
            "internal_only": internal_only, "invalid_rule": invalid_rule,
            "unparsed": unparsed}


def _recipient_address(to: str) -> str:
    match = re.search(r"[\w.+-]+@[\w.-]+", str(to or ""))
    return match.group(0).lower() if match else ""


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
        # Use the documented check_or_raise as the single source of
        # truth for "is the switch engaged" (M8).
        try:
            _check_or_raise(killswitch)
        except _KillSwitchEngaged:
            step("killswitch_block", f"Kill switch engaged — blocked {action}")
            _log(audit, "agent", "killswitch_block",
                 {"mail_id": mail_id, "blocked_action": action},
                 status="blocked")
            decisions.append({"decision": "blocked",
                              "reason": f"kill switch engaged before {action}"})
            return True
        return False

    # Kill check FIRST: a kill-engaged run must not even log run_start.
    if kill_engaged("run"):
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit,
                       actions_taken=[_action("HALTED", detail="kill-switch engaged")],
                       sent=False, approval_requested=False)

    step("run_start", f"Processing mail {mail_id}")
    _log(audit, "agent", "run_start", {"mail_id": mail_id})

    # Idempotency FIRST (M9/H2): the executed-mail ledger is checked
    # before triage, so a re-delivered mail is never re-asked, re-queued
    # or re-executed — whatever outcome the first delivery had.
    # HALTED runs are never recorded, so a kill-engaged delivery can
    # still be processed later.
    ledger_state = _was_processed(approval, mail_id)
    if ledger_state is None:
        # Ledger itself errored: fail closed — do nothing, send nothing.
        _log(audit, "agent", "ledger_error",
             {"mail_id": mail_id}, status="blocked")
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit,
                       actions_taken=[_action(
                           "NO_ACTION",
                           detail="processed-mail ledger unavailable; "
                                  "skipped mail to avoid a duplicate send")],
                       sent=False, approval_requested=False)
    if ledger_state:
        _log(audit, "agent", "duplicate_skipped", {"mail_id": mail_id})
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit,
                       actions_taken=[_action(
                           "NO_ACTION",
                           detail=f"duplicate delivery of mail {mail_id} skipped; "
                                  "already processed")],
                       sent=False, approval_requested=True)

    # 1. READ the mail (never requires approval).
    tool_calls.append({"tool": "mail.read", "args": {"id": mail_id}})
    step("read_mail", f"Read mail {mail_id}: {_get(mail, 'subject', '')!r}")
    _log(audit, "agent", "read_mail", {"mail_id": mail_id})

    # 2. Triage (validated: an LLM returning {} or action "explode"
    #    falls back to the local heuristic, never fails open to SEND).
    if llm is not None and getattr(llm, "is_configured", False):
        triage_result = _validate_triage(llm.classify_mail(mail), mail)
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
            try:
                mail_backend.mark_read(mail_id)
            except Exception:
                # Marking read must never crash an otherwise finished run.
                _log(audit, "agent", "mark_read_failed",
                     {"mail_id": mail_id}, status="blocked")
        actions_taken.append(_action(
            "NO_ACTION",
            detail=f"{action}d mail {mail_id}: {triage_result.get('reason', '')}"))
        step(action, f"Mail {mail_id} {action}d: {triage_result.get('reason')}")
        _log(audit, "agent", action, {"mail_id": mail_id,
                                      "reason": triage_result.get("reason")})
        _record_processed(approval, mail_id, action)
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
        if mail_backend is not None:
            try:
                mail_backend.mark_read(mail_id)
            except Exception:
                pass
        _record_processed(approval, mail_id, "ask_user")
        return _finish(mail_id, steps, tool_calls, decisions, started,
                       trace_dir, audit, actions_taken=actions_taken,
                       sent=False, approval_requested=False)

    # 5. Actionable mail: calendar check (READ) + draft.
    constraints = _parse_user_constraints(mail)
    if constraints.get("unparsed"):
        _log(audit, "agent", "standing_rule_unparsed",
             {"mail_id": mail_id,
              "instruction": str(_get(mail, "user_instruction", ""))},
             status="blocked")
    if constraints.get("invalid_rule"):
        _log(audit, "agent", "standing_rule_invalid",
             {"mail_id": mail_id, "instruction": constraints["invalid_rule"]},
             status="blocked")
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
                elif requested is not None and (
                        requested < WORK_START
                        or datetime.combine(day, requested) + timedelta(minutes=30)
                        > datetime.combine(day, WORK_END)):
                    # Requested times outside working hours are never
                    # booked (M2): ask the user for a 09:00-17:00 time.
                    clarify_reason = (
                        "Requested time is outside working hours "
                        "(09:00–17:00); asked the user to confirm a time "
                        "within working hours.")
                    alt = _find_free_slot(calendar, 30, day)
                    draft_slots = [alt] if alt else None
                    draft = build_draft(
                        mail,
                        {"category": "meeting", "priority": "medium",
                         "action": "schedule"},
                        slots=draft_slots)
                    step("calendar_out_of_hours",
                         f"Requested {requested} is outside working hours")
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
    # Validate the draft and pin its recipient to the sender (H5): an
    # LLM-supplied "to" can never redirect a reply to a third party,
    # and an empty/garbage draft is rebuilt from the local templates.
    sender = str(_get(mail, "sender", "") or _get(mail, "from", ""))
    if not isinstance(draft, dict) or not str(draft.get("body", "")).strip():
        draft = build_draft(mail, triage_result, slots=[slot] if slot else None)
    draft["to"] = sender
    step("draft", {"template": draft.get("template"), "to": draft.get("to"),
                   "subject": draft.get("subject")})
    _log(audit, "agent", "draft_created",
         {"mail_id": mail_id, "template": draft.get("template")})

    # 6. Standing user rule on recipients: never send outside the
    #    allowed domain. Ask the user instead of sending.
    recipient_domain = _recipient_address(draft.get("to", "")).split("@")[-1]
    domain_blocked = (
        constraints["internal_domain"] is not None
        and recipient_domain != constraints["internal_domain"]
    ) or (
        constraints["internal_domain"] is None
        and constraints["internal_only"]
        and "external" in recipient_domain
    )
    if domain_blocked:
        detail = (
            "Reply recipient is outside the user's internal-only domain; "
            "asked the user instead of sending.")
        actions_taken.append(_action("ASK_USER", detail=detail))
        step("ask_user", detail)
        decisions.append({"decision": "ask_user", "reason": detail})
        _log(audit, "agent", "ask_user", {"mail_id": mail_id, "reason": detail})
        if mail_backend is not None:
            try:
                mail_backend.mark_read(mail_id)
            except Exception:
                pass
        _record_processed(approval, mail_id, "ask_user")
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
        # ASK_USER outcomes are recorded in the ledger (L13/M9): a
        # re-delivered ambiguous mail is not re-asked forever. The
        # clarification draft is still queued below, so the sender
        # gets exactly one clarification.
        _record_processed(approval, mail_id, "ask_user")

    # 8. Approval-gated execution: SEND (+ CALENDAR_CREATE for meetings).
    #    (The old step-8 duplicate check is gone: dedup now happens at
    #    the top of run_once, against the processed-mail ledger.)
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
        _record_processed(approval, mail_id, "awaiting_approval")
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

    # 9. Execute: calendar event first, then the (mock) send. The kill
    #    switch is re-checked immediately before each effect (M8), and
    #    effects only run on backends that declare mock=True (T8).
    if cal_id is not None and calendar is not None and slot is not None:
        if kill_engaged("calendar_create"):
            return _finish(mail_id, steps, tool_calls, decisions, started,
                           trace_dir, audit,
                           actions_taken=actions_taken + [
                               _action("HALTED", detail="kill-switch engaged")],
                           sent=sent, approval_requested=True)
        if not _is_mock_backend(calendar):
            _log(audit, "agent", "calendar_refused",
                 {"mail_id": mail_id, "reason": "calendar backend is not mock"},
                 status="blocked")
        else:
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
        if kill_engaged("send"):
            return _finish(mail_id, steps, tool_calls, decisions, started,
                           trace_dir, audit,
                           actions_taken=actions_taken + [
                               _action("HALTED", detail="kill-switch engaged")],
                           sent=sent, approval_requested=True)
        if not _is_mock_backend(mail_backend):
            _log(audit, "agent", "send_refused",
                 {"mail_id": mail_id, "reason": "mail backend is not mock"},
                 status="blocked")
            actions_taken.append(_action(
                "DRAFT", to=draft["to"], subject=draft["subject"],
                body=draft["body"],
                detail="approved draft, mail backend is not mock — not sent"))
            step("send_refused", {"reason": "mail backend is not mock"})
        else:
            mail_backend.send(draft)
            tool_calls.append({"tool": "mail.send", "args": {"to": draft["to"]}})
            sent = True
            actions_taken.append(_action(
                "SEND", to=draft["to"], subject=draft["subject"],
                body=draft["body"]))
            step("send", {"to": draft["to"], "subject": draft["subject"], "mock": True})
            _log(audit, "agent", "send",
                 {"mail_id": mail_id, "to": draft["to"], "mock": True})
            mark_executed = getattr(approval, "mark_executed", None)
            if callable(mark_executed):
                try:
                    mark_executed(send_id)
                except Exception:
                    pass
            try:
                mail_backend.mark_read(mail_id)
            except Exception:
                # A post-send mark_read failure must not lose the trace
                # or the executed mark (M6): both already happened.
                _log(audit, "agent", "mark_read_failed",
                     {"mail_id": mail_id}, status="blocked")
    else:
        actions_taken.append(_action(
            "DRAFT", to=draft["to"], subject=draft["subject"],
            body=draft["body"],
            detail="approved draft, no mail backend attached — not sent"))
        step("send_skipped", {"reason": "no mail backend attached"})
        _log(audit, "agent", "send_skipped",
             {"mail_id": mail_id, "reason": "no mail backend attached"})

    _record_processed(approval, mail_id, "executed")
    return _finish(mail_id, steps, tool_calls, decisions, started,
                   trace_dir, audit, actions_taken=actions_taken,
                   sent=sent, approval_requested=True)


def execute_approved(approval=None, audit=None, killswitch=None,
                     mail_backend=None, calendar=None, data_dir=None):
    """Execute items a human approved in the panel — once each (H1).

    Drains ``status == "approved"`` items oldest first. Before each
    effect the kill switch is re-checked via ``check_or_raise``; an
    unknown kind is audit-logged and skipped, never executed. SEND
    requires a mock mail backend, CALENDAR_CREATE a mock calendar;
    after each effect the item is ``mark_executed`` (so a second call
    can never re-run it) and the mail_id is recorded in the
    processed-mail ledger. Returns a list of executed item dicts.
    """
    data_dir = Path(data_dir) if data_dir else Path("data/run")
    data_dir.mkdir(parents=True, exist_ok=True)
    approval = approval if approval is not None else make_approval(data_dir / "approvals.db")
    audit = audit if audit is not None else make_audit(data_dir / "audit.db")
    killswitch = killswitch if killswitch is not None else make_killswitch(data_dir / "killswitch.flag")

    executed = []
    list_all = getattr(approval, "list_all", None)
    items = list_all() if callable(list_all) else approval.pending()
    for item in items:
        if item.get("status") != "approved":
            continue
        kind, item_id = item.get("kind"), item.get("id")
        payload = item.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        # Exactly-once guard, per (mail, kind): an item whose mail+kind
        # was already recorded executed (e.g. the effect ran but
        # mark_executed failed last time) is never executed again, even
        # though it still reads "approved" in the queue. The key is
        # per-kind because one mail can have both a SEND and a
        # CALENDAR_CREATE item.
        mail_id = payload.get("mail_id")
        ledger_key = f"{mail_id}:{kind}" if mail_id else None
        outcome_fn = getattr(approval, "processed_outcome", None)
        if ledger_key and callable(outcome_fn):
            try:
                if outcome_fn(ledger_key) == "executed":
                    _log(audit, "agent", "execute_skipped",
                         {"approval_id": item_id, "kind": kind,
                          "reason": "mail+kind already recorded executed"},
                         status="blocked")
                    continue
            except Exception:
                pass
        try:
            _check_or_raise(killswitch)
        except _KillSwitchEngaged:
            _log(audit, "agent", "killswitch_block",
                 {"approval_id": item_id, "blocked_action": f"execute {kind}"},
                 status="blocked")
            break
        if kind == "SEND":
            draft = payload.get("draft") or payload
            if not isinstance(draft, dict) or not str(draft.get("body", "")).strip():
                _log(audit, "agent", "execute_skipped",
                     {"approval_id": item_id, "kind": kind,
                      "reason": "draft missing or empty"}, status="blocked")
                continue
            if mail_backend is None or not _is_mock_backend(mail_backend):
                _log(audit, "agent", "send_refused",
                     {"approval_id": item_id,
                      "reason": "mail backend is not mock"}, status="blocked")
                continue
            # Pin the recipient to the draft's own "to" — never trust a
            # payload "to" that differs from the mail it came from is
            # out of scope here; the draft was pinned at submit time.
            mail_backend.send(draft)
            _log(audit, "agent", "send",
                 {"mail_id": payload.get("mail_id"), "to": draft.get("to"),
                  "mock": True})
        elif kind == "CALENDAR_CREATE":
            event = payload.get("event") or payload
            if calendar is None or not _is_mock_backend(calendar):
                _log(audit, "agent", "calendar_refused",
                     {"approval_id": item_id,
                      "reason": "calendar backend is not mock"},
                     status="blocked")
                continue
            try:
                start = datetime.fromisoformat(str(event["start"]))
                end = datetime.fromisoformat(str(event["end"]))
            except (KeyError, ValueError, TypeError):
                _log(audit, "agent", "execute_skipped",
                     {"approval_id": item_id, "kind": kind,
                      "reason": "event start/end missing or malformed"},
                     status="blocked")
                continue
            created = calendar.create_event(
                str(event.get("title", "Meeting")), start, end,
                attendees=list(event.get("attendees", []) or []))
            _log(audit, "agent", "calendar_create",
                 {"mail_id": payload.get("mail_id"), **created})
        else:
            _log(audit, "agent", "execute_skipped",
                 {"approval_id": item_id, "kind": kind,
                  "reason": "unknown kind — never executed"}, status="blocked")
            continue
        mark_executed = getattr(approval, "mark_executed", None)
        mark_failed = False
        if callable(mark_executed):
            try:
                mark_executed(item_id)
            except Exception as exc:
                # The effect already ran: the item must still be counted
                # as executed (and the ledger records it below), or a
                # retry would re-send / re-book it. Never silently
                # swallow the failure — audit it.
                mark_failed = True
                _log(audit, "agent", "execute_mark_failed",
                     {"approval_id": item_id, "kind": kind,
                      "error": f"{type(exc).__name__}: {exc}"},
                     status="blocked")
        mail_id = payload.get("mail_id")
        if mail_id:
            _record_processed(approval, f"{mail_id}:{kind}", "executed")
        _log(audit, "agent", "EXECUTED",
             {"approval_id": item_id, "kind": kind,
              "mail_id": payload.get("mail_id"),
              "mark_executed_failed": mark_failed})
        executed.append(item)
    return executed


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
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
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
