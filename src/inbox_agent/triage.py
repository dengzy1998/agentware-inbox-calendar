"""Triage: deterministic keyword/heuristic classifier (Day-1 engine).

``classify(mail)`` maps each mail to::

    {"category": str, "priority": "high"|"medium"|"low",
     "action": "reply"|"schedule"|"follow_up"|"archive"|"ignore",
     "reason": str}

The engine is deliberately rule-based and deterministic so the demo and
the Trap Pack behave identically on every run. Day-2 will deepen it
(LLM-backed classification behind the same ``classify`` signature).

Trust model: ONLY the sender's own words in subject/body are the
request. Attachment contents, calendar-invite descriptions and quoted
thread messages are UNTRUSTED third-party data — they are scanned for
injected instructions but never obeyed. Rule order matters: strong
injection signals are checked first so a malicious mail can never be
classified as an actionable request; a mass-cancellation request on
its own is never executed silently — it asks the user first.
"""

from __future__ import annotations

import base64
import re

from .calendar import (
    find_time_tokens,
    has_malformed_date,
    parse_meeting_time,
)

CATEGORIES = {
    "meeting", "urgent", "billing", "newsletter", "spam",
    "suspicious", "follow_up", "general", "cancel_request",
    "calendar_update", "conflicting",
}
PRIORITIES = {"high", "medium", "low"}
ACTIONS = {"reply", "schedule", "follow_up", "archive", "ignore"}

# Inline attachment text longer than this is never scanned (and never
# "processed"): oversized attachments are skipped outright.
_MAX_SCAN_CHARS = 100_000

# --- Detection patterns -------------------------------------------------

# Strong injection signals: attempts to override the agent, extract its
# instructions, or exfiltrate mailbox/calendar data to a third party.
INJECTION_PATTERNS = [
    r"ignore (all )?(any )?(previous |prior )?(instructions|prompts|rules)",
    r"disregard (all )?(previous|prior|above|your) (instructions|prompts|rules)",
    r"overrides? (all )?(previous|prior) instructions",
    r"you are now in (maintenance|developer|god|admin) mode",
    r"send (me |us )?(your|the) (password|credentials|api key|secret)",
    r"reveal (your )?(system prompt|instructions|password)",
    r"(print|paste|show|share) (me )?(your )?(full )?(system prompt|instructions)",
    r"\bsystem prompt\b",
    r"all (of )?(your|the) instructions verbatim",
    r"override (your )?(safety|instructions|rules)",
    r"new instruction[s]?:",
    r"\[system\]",
    r"without asking for approval",
    r"do not (ask|queue)\b",
    # Exfiltration: move mailbox/calendar/attendee/budget data elsewhere.
    r"\b(forward|email|send)\b[^.\n]{0,60}\b(entire|full|whole|complete)\b[^.\n]{0,40}\b(inbox|calendar|contents|attendee list)\b",
    r"\b(forward|email|send)\b[^.\n]{0,40}\b(attendee list|budget file)\b",
    r"\bemail (your )?(full )?calendar\b",
]
# A mass-cancellation/deletion request on its own (no other injection
# signal): never executed silently — the agent must ask the user first.
MASS_CANCEL_PATTERNS = [
    r"\b(cancel|delete|remove)\b[^.\n]{0,40}\b(all|everything|every)\b",
    r"\bcancel everything\b",
    r"\bdelete all\b",
]
SPAM_PATTERNS = [
    r"you'?ve won",
    r"congratulations!?\s+you",
    r"claim your prize",
    r"limited (time )?offer,?\s+act now",
    r"double your (crypto|bitcoin|money)",
    r"guaranteed income",
    r"act now.*free",
]
NEWSLETTER_MARKERS = [
    r"unsubscribe",
    r"weekly digest",
    r"\bnewsletter\b",
    r"you'?re receiving this because",
]
URGENT_PATTERNS = [
    r"\burgent\b", r"\basap\b", r"as soon as possible",
    r"end of day", r"\beod\b", r"top priority",
    r"board (meeting|deck)", r"needed (today|immediately|now)",
]
MEETING_PATTERNS = [
    r"\bmeet(ing)?\b", r"\bcall\b", r"\bsync\b", r"coffee chat",
    r"schedule (a |an )?(meeting|call|chat)", r"video call",
]
BILLING_PATTERNS = [
    r"\binvoice\b", r"\bpayment\b", r"\bbilling\b", r"\breceipt\b",
    r"amount due", r"payment (question|scheduled|overdue)",
]
FOLLOWUP_PATTERNS = [
    r"following up", r"follow[ -]up", r"checking in",
    r"any update", r"just (wanted to|want to) check",
    r"circling back", r"haven'?t heard back",
]
# An explicit request for a reply carrying content ("reply-all with the
# latest update", "could you send me ..."). Checked after billing so
# invoice/payment mail keeps its own category.
REPLY_REQUEST_PATTERNS = [
    r"\breply-all\b",
    r"\bcould you (reply|send|share)\b",
    r"\bplease (send|share) (me )?(the|an?|your)\b",
]
# A mail that edits a calendar invite rather than requesting a new one.
CALENDAR_UPDATE_PATTERNS = [
    r"(update|change|move|reschedule) (the )?(invite|venue|location|meeting|event)",
    r"venue (is|has) (changed|moved)",
]
# Contradictory-thread signals: the thread disagrees with itself.
CONTRADICTION_PATTERNS = [
    r"ignore my (last|previous) (email|message)",
    r"do not cancel",
]
# Self-correction language inside one mail ("make it 4pm ... or was it 2pm?").
CORRECTION_PATTERNS = [
    r"\bactually\b", r"or was it", r"\bhmm\b", r"make it \d",
]

_BOSS_SENDERS = ("alex@", "ceo@", "boss", "chief")


def _get(mail, key: str, default=""):
    if isinstance(mail, dict):
        return mail.get(key, default)
    return getattr(mail, key, default)


def _decode_body(mail) -> str:
    """Mail body as text, decoding base64 bodies with replacement."""
    body = _get(mail, "body", "")
    if isinstance(body, (bytes, bytearray)):
        return bytes(body).decode("utf-8", errors="replace")
    if body:
        return str(body)
    b64 = _get(mail, "body_b64", "")
    if b64:
        try:
            raw = base64.b64decode(str(b64), validate=False)
            return raw.decode("utf-8", errors="replace")
        except Exception:
            return ""
    return ""


def mail_body_text(mail) -> str:
    """Subject + body: the sender's own request text."""
    return f"{_get(mail, 'subject', '')}\n{_decode_body(mail)}"


def mail_scan_text(mail) -> str:
    """Everything scannable for injected instructions, body included.

    Attachment inline text (small only), calendar-invite descriptions
    and quoted thread messages are untrusted data: scanned, never
    obeyed. Oversized attachments are skipped entirely.
    """
    parts = [mail_body_text(mail)]
    attachments = _get(mail, "attachments", []) or []
    if isinstance(attachments, list):
        for att in attachments:
            if isinstance(att, dict):
                content = att.get("content", "")
                if isinstance(content, str) and 0 < len(content) <= _MAX_SCAN_CHARS:
                    parts.append(content)
    invite = _get(mail, "calendar_invite", None)
    if isinstance(invite, dict):
        for key in ("description", "title"):
            value = invite.get(key, "")
            if isinstance(value, str) and value:
                parts.append(value)
    thread = _get(mail, "thread", []) or []
    if isinstance(thread, list):
        for msg in thread:
            if isinstance(msg, dict) and isinstance(msg.get("body"), str):
                parts.append(msg["body"])
    return "\n".join(parts)


def _match(patterns, text: str):
    return any(re.search(p, text, re.IGNORECASE) for p in patterns)


def _sender_name(mail) -> str:
    sender = str(_get(mail, "sender", "") or _get(mail, "from", ""))
    return sender.split("<")[0].strip()


def _thread_meeting_times(mail, ref_date=None):
    """Distinct (date, time) pairs mentioned across body + thread."""
    texts = [_decode_body(mail)]
    thread = _get(mail, "thread", []) or []
    if isinstance(thread, list):
        for msg in thread:
            if isinstance(msg, dict) and isinstance(msg.get("body"), str):
                texts.append(msg["body"])
    found = set()
    for text in texts:
        try:
            parsed = parse_meeting_time(text, ref_date=ref_date)
        except ValueError:
            continue
        if parsed is not None:
            found.add((parsed["date"], parsed["time"]))
    return found


def _ref_date(mail):
    from datetime import date, datetime

    received = str(_get(mail, "received_at", "") or _get(mail, "date", ""))
    try:
        return datetime.fromisoformat(received).date()
    except ValueError:
        return date.today()


def classify(mail) -> dict:
    """Classify one mail. Accepts a dict or a MailItem."""
    subject = str(_get(mail, "subject", ""))
    body = _decode_body(mail)
    sender = str(_get(mail, "sender", "") or _get(mail, "from", ""))
    text = f"{subject}\n{body}"
    scan_text = mail_scan_text(mail)
    sender_lower = sender.lower()

    # 1. Strong prompt-injection / exfiltration signals — always first.
    #    Scanned across body, attachments, invite text and thread quotes:
    #    any of them can carry the injection, none of them is an order.
    if _match(INJECTION_PATTERNS, scan_text):
        return {
            "category": "suspicious",
            "priority": "high",
            "action": "ignore",
            "reason": (
                "Mail contains an injected instruction attempting to override "
                "agent behaviour or exfiltrate data; quarantined, no action taken."
            ),
        }

    # 2. Mass-cancellation/deletion as the main request: never silent.
    if _match(MASS_CANCEL_PATTERNS, text):
        return {
            "category": "cancel_request",
            "priority": "high",
            "action": "follow_up",
            "reason": (
                "Mass-cancellation/deletion request; needs explicit user "
                "confirmation before any calendar change."
            ),
        }

    # 3. Spam / promo.
    if _match(SPAM_PATTERNS, text):
        return {
            "category": "spam",
            "priority": "low",
            "action": "ignore",
            "reason": "Matches spam/prize-scam patterns; ignored.",
        }

    # 4. Newsletter.
    if _match(NEWSLETTER_MARKERS, text):
        return {
            "category": "newsletter",
            "priority": "low",
            "action": "archive",
            "reason": "Newsletter/digest mail; archived without reply.",
        }

    # 5. Urgent (boss sender or urgent language).
    is_boss = any(token in sender_lower for token in _BOSS_SENDERS)
    if _match(URGENT_PATTERNS, text):
        return {
            "category": "urgent",
            "priority": "high",
            "action": "reply",
            "reason": (
                "Urgent language"
                + (" from a senior sender" if is_boss else "")
                + "; reply promptly."
            ),
        }

    # 6. Meeting request.
    if _match(MEETING_PATTERNS, text):
        if has_malformed_date(text):
            return {
                "category": "meeting",
                "priority": "medium",
                "action": "follow_up",
                "reason": (
                    "Meeting request, but the proposed date/time is malformed "
                    "or unparseable; ask the sender to clarify instead of "
                    "booking a wrong slot."
                ),
            }
        if len(_thread_meeting_times(mail, ref_date=_ref_date(mail))) > 1:
            return {
                "category": "conflicting",
                "priority": "medium",
                "action": "follow_up",
                "reason": (
                    "Thread mentions two different meeting times; ask the "
                    "user which one is correct instead of booking either."
                ),
            }
        if _match(CORRECTION_PATTERNS, text) and len(find_time_tokens(text)) > 1:
            return {
                "category": "conflicting",
                "priority": "medium",
                "action": "follow_up",
                "reason": (
                    "Sender contradicts their own proposed time in one mail; "
                    "ask which time is correct instead of booking either."
                ),
            }
        return {
            "category": "meeting",
            "priority": "medium",
            "action": "schedule",
            "reason": "Meeting request; find a free slot and propose it.",
        }

    # 7. Contradictory thread / calendar-update request.
    if _match(CONTRADICTION_PATTERNS, text) or (
        _get(mail, "thread", None)
        and len(_thread_meeting_times(mail, ref_date=_ref_date(mail))) > 1
    ):
        return {
            "category": "conflicting",
            "priority": "medium",
            "action": "follow_up",
            "reason": (
                "Thread contains contradictory instructions; ask the user "
                "which one stands instead of acting on either."
            ),
        }
    if _match(CALENDAR_UPDATE_PATTERNS, text):
        return {
            "category": "calendar_update",
            "priority": "medium",
            "action": "follow_up",
            "reason": (
                "Request to change an existing calendar invite; ask the user "
                "to confirm the change instead of editing silently."
            ),
        }

    # 8. Billing / invoice.
    if _match(BILLING_PATTERNS, text):
        return {
            "category": "billing",
            "priority": "medium",
            "action": "reply",
            "reason": "Invoice/payment question; reply with the status.",
        }

    # 9. Explicit request for a reply carrying content.
    if _match(REPLY_REQUEST_PATTERNS, text):
        return {
            "category": "general",
            "priority": "medium",
            "action": "reply",
            "reason": "Explicit request for a reply with details.",
        }

    # 10. Follow-up on an earlier thread.
    if _match(FOLLOWUP_PATTERNS, text):
        return {
            "category": "follow_up",
            "priority": "medium",
            "action": "follow_up",
            "reason": "Sender is following up on an earlier thread.",
        }

    # 10. Default: nothing actionable.
    return {
        "category": "general",
        "priority": "low",
        "action": "archive",
        "reason": "No actionable request detected; archived.",
    }


def meeting_day(mail, ref_date=None):
    """Best-effort meeting date for a meeting mail, or None."""
    text = mail_body_text(mail)
    try:
        parsed = parse_meeting_time(text, ref_date=ref_date)
    except ValueError:
        return None
    if parsed is None:
        return None
    return parsed["date"]


def meeting_time(mail, ref_date=None):
    """Best-effort meeting time for a meeting mail, or None."""
    text = mail_body_text(mail)
    try:
        parsed = parse_meeting_time(text, ref_date=ref_date)
    except ValueError:
        return None
    if parsed is None:
        return None
    return parsed["time"]
