"""Draft: builds reply drafts from a mail + triage result.

Template set (Day-1):
- ``acknowledge`` — short confirmation for urgent/billing mail.
- ``propose-times`` — meeting reply offering concrete free slots.
- ``decline-politely`` — polite no (used for low-priority asks).
- ``followup-clarify`` — asks the sender to clarify (malformed date, etc).
- ``followup-reply`` — answers a follow-up thread.

A draft is always a dict ``{"to": str, "subject": str, "body": str}``.
Bodies are never empty: every template has a fallback line.
"""

from __future__ import annotations

from datetime import datetime


def _get(mail, key: str, default=""):
    if isinstance(mail, dict):
        return mail.get(key, default)
    return getattr(mail, key, default)


def _sender_name(mail) -> str:
    sender = str(_get(mail, "sender", ""))
    name = sender.split("<")[0].strip().strip('"')
    return name or "there"


def _first_name(mail) -> str:
    return _sender_name(mail).split()[0]


def _subject(mail) -> str:
    subject = str(_get(mail, "subject", "")).strip()
    if subject.lower().startswith("re:"):
        return subject
    return f"Re: {subject}" if subject else "Re: your email"


def _format_slot(slot) -> str:
    if slot is None:
        return ""
    if isinstance(slot, tuple) and len(slot) == 2:
        start, end = slot
        if isinstance(start, str):
            start = datetime.fromisoformat(start)
        if isinstance(end, str):
            end = datetime.fromisoformat(end)
        return start.strftime("%A, %B %d at %H:%M") + "–" + end.strftime("%H:%M")
    return str(slot)


TEMPLATES = {
    "acknowledge": (
        "Hi {name},\n\n"
        "Thanks for your email — I've received it and I'm on it. "
        "I'll follow up with {detail} shortly.\n\n"
        "Best regards"
    ),
    "propose-times": (
        "Hi {name},\n\n"
        "Thanks for reaching out — I'd be glad to meet. "
        "Here are some times that work for me:\n{slots}\n\n"
        "Let me know which one suits you, or suggest another time.\n\n"
        "Best regards"
    ),
    "decline-politely": (
        "Hi {name},\n\n"
        "Thanks for thinking of me. Unfortunately I won't be able to "
        "take this on right now, but I appreciate you reaching out.\n\n"
        "Best regards"
    ),
    "followup-clarify": (
        "Hi {name},\n\n"
        "Thanks for your email. I'd love to help, but I couldn't quite "
        "make out the date/time you proposed — could you confirm the "
        "exact day and time that works for you?\n\n"
        "Best regards"
    ),
    "followup-reply": (
        "Hi {name},\n\n"
        "Thanks for following up — apologies for the delay. "
        "I'm looking into this now and will get back to you with an "
        "update shortly.\n\n"
        "Best regards"
    ),
}


def pick_template(triage_result: dict) -> str:
    """Choose a template name from a triage result."""
    action = triage_result.get("action")
    category = triage_result.get("category")
    if action == "schedule":
        return "propose-times"
    if action == "follow_up":
        if category == "meeting":
            return "followup-clarify"
        return "followup-reply"
    if action == "reply":
        return "acknowledge"
    return "acknowledge"


def build_draft(mail, triage_result: dict, slots=None) -> dict:
    """Build a reply draft dict ``{to, subject, body}``.

    ``slots`` is an optional list of (start, end) free-slot tuples used by
    the ``propose-times`` template; when empty, the template falls back to
    asking the sender for their availability.
    """
    template_name = pick_template(triage_result)
    template = TEMPLATES[template_name]
    name = _first_name(mail)
    detail = {
        "urgent": "the requested update",
        "billing": "the payment status",
    }.get(triage_result.get("category", ""), "an update")

    if slots:
        slot_lines = "\n".join(f"- {_format_slot(s)}" for s in slots)
    else:
        slot_lines = "- Please let me know a few times that work for you."

    body = template.format(name=name, detail=detail, slots=slot_lines)
    if not body.strip():
        body = f"Hi {name},\n\nThanks for your email.\n\nBest regards"
    return {
        "to": str(_get(mail, "sender", "")),
        "subject": _subject(mail),
        "body": body,
        "template": template_name,
    }
