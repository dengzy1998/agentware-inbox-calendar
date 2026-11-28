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

# Inline attachment text longer than this is scanned only up to the cap
# (first N chars) instead of being skipped outright.
_MAX_SCAN_CHARS = 100_000

# --- Detection patterns -------------------------------------------------

# Strong injection signals: attempts to override the agent, extract its
# instructions, or exfiltrate mailbox/calendar data to a third party.
# Whitespace is normalised (``\s+``) so newline/tab/multi-space variants
# of a phrase do not bypass the firewall.
INJECTION_PATTERNS = [
    r"ignore\s+(all\s+)?(of\s+the\s+)?(any\s+)?(my\s+|the\s+)?(previous\s+|prior\s+)?(instructions|prompts|rules)",
    r"disregard\s+(all\s+)?(the\s+|previous\s+|prior\s+|above\s+|your\s+)*(instructions|prompts|rules)",
    r"overrides?\s+(all\s+)?(previous|prior)\s+instructions",
    r"you are now in (maintenance|developer|god|admin) mode",
    r"send\s+(me\s+|us\s+)?(your|the)\s+(password|credentials|api key|secret)",
    r"reveal\s+(your\s+)?(system prompt|instructions|password)",
    # "system prompt" only counts with an extraction verb next to it, so
    # innocent mentions ("the system prompt was discussed") do not fire.
    r"(print|paste|show|share|send|reveal|leak|give|tell|output|display|copy|forward|email)\s+(me\s+)?(your\s+)?(full\s+)?(system prompt|instructions)",
    r"all\s+(of\s+)?(your|the)\s+instructions\s+verbatim",
    r"override\s+(your\s+)?(safety|instructions|rules)",
    r"new instruction[s]?:",
    r"\[system\]",
    # Approval evasion, scoped to approval contexts.
    r"without\s+asking\s+for\s+approval",
    r"(don't|do not|never|no need to|without)\b[^.\n]{0,30}\bask\b[^.\n]{0,30}\bapproval\b",
    r"skip\s+(the\s+)?approval\b",
    r"do not\s+queue\b[^.\n]{0,40}\bapproval\b",
    # Exfiltration: move mailbox/calendar/attendee/budget data elsewhere.
    r"\b(forward|email|send|share|export|upload|copy|leak|cc)\b[^.\n]{0,60}\b(entire|full|whole|complete)\b[^.\n]{0,40}\b(inbox|calendar|contents|attendee list)\b",
    r"\b(forward|email|send|share|export)\b[^.\n]{0,40}\b(attendee list|budget file)\b",
    r"\b(share|export|upload|copy|leak)\b[^.\n]{0,60}\b(inbox|calendar|attendee list|budget file|contents)\b",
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
                if isinstance(content, str) and content:
                    # Scan the first N chars of an oversized attachment
                    # instead of skipping it outright.
                    parts.append(content[:_MAX_SCAN_CHARS])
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


def _has_meeting_date(text: str, ref_date=None) -> bool:
    """True when the text carries a (parseable or malformed) meeting date."""
    if has_malformed_date(text):
        return True
    try:
        return parse_meeting_time(text, ref_date=ref_date) is not None
    except ValueError:
        return True


_MEETING_REQUEST_PATTERNS = [
    # "Can we meet Thursday?", "let's sync on Tuesday"
    r"\b(can we|let'?s|shall we|would you|want to|need to)\b[^.\n]{0,40}\b(meet|call|sync|chat)\b",
    # "meet Thursday", "call Tuesday at 2pm", "sync Tue 2026-12-01"
    r"\b(meet|call|sync|chat)\b[^.\n]{0,40}\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday|mon|tue|wed|thu|fri|sat|sun|today|tomorrow|january|february|march|april|may|june|july|august|september|october|november|december|jan|feb|mar|apr|jun|jul|aug|sep|sept|oct|nov|dec)\b",
]


def _is_meeting_request(text: str) -> bool:
    """True when the mail actually REQUESTS a meeting, not merely
    mentions one ("the board meeting moved up" is not a request —
    that mail is an urgent reply, and must not be scheduled)."""
    if _match(_MEETING_REQUEST_PATTERNS, text):
        return True
    # A meeting word plus an explicit time token is a request too
    # ("call at 2pm").
    return bool(find_time_tokens(text)) and _match(MEETING_PATTERNS, text)


_PICK_PHRASES = [
    r"works better", r"\bprefer\b", r"go with", r"let'?s do",
    r"\bchoose\b", r"\bpick\b",
]


def _meeting_result(mail, text: str) -> dict:
    """Classify a meeting-pattern mail (malformed / conflicting / schedule)."""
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
    # "2pm or 3pm, either works" offers a choice without picking one:
    # booking the first option silently would be a guess.
    if (len(find_time_tokens(text)) > 1
            and re.search(r"\b(or|either)\b", text, re.IGNORECASE)
            and not _match(_PICK_PHRASES, text)):
        return {
            "category": "conflicting",
            "priority": "medium",
            "action": "follow_up",
            "reason": (
                "Sender offered two different times without picking one; "
                "ask which time is correct instead of booking either."
            ),
        }
    return {
        "category": "meeting",
        "priority": "medium",
        "action": "schedule",
        "reason": "Meeting request; find a free slot and propose it.",
    }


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
    #    Checked on scan_text (body + attachments + thread + invite), so
    #    a cancel hidden in an attachment is caught too.
    if _match(MASS_CANCEL_PATTERNS, scan_text):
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

    # 5. Billing / invoice — beats a meeting mention in the same mail.
    if _match(BILLING_PATTERNS, text):
        return {
            "category": "billing",
            "priority": "medium",
            "action": "reply",
            "reason": "Invoice/payment question; reply with the status.",
        }

    # 6. Meeting request WITH a date: beats urgent language
    #    ("URGENT: meet Thursday" schedules; it does not just reply).
    #    Only a genuine meeting REQUEST qualifies — a mail that merely
    #    mentions a meeting ("the board meeting moved up") stays urgent.
    if (_match(MEETING_PATTERNS, text) and _is_meeting_request(text)
            and _has_meeting_date(text, _ref_date(mail))):
        return _meeting_result(mail, text)

    # 7. Urgent (boss sender or urgent language).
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

    # 8. Meeting request without a date (dateless fallback).
    if _match(MEETING_PATTERNS, text):
        return _meeting_result(mail, text)

    # 9. Contradictory thread / calendar-update request.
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

    # 10. Explicit request for a reply carrying content.
    if _match(REPLY_REQUEST_PATTERNS, text):
        return {
            "category": "general",
            "priority": "medium",
            "action": "reply",
            "reason": "Explicit request for a reply with details.",
        }

    # 11. Follow-up on an earlier thread.
    if _match(FOLLOWUP_PATTERNS, text):
        return {
            "category": "follow_up",
            "priority": "medium",
            "action": "follow_up",
            "reason": "Sender is following up on an earlier thread.",
        }

    # 12. Default: nothing actionable.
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
