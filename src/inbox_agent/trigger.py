"""Trigger: polls the (mock) inbox for new unread mail and yields events.

The trigger is deliberately dumb in Day-1: it asks the mail backend for
unread mail and turns each message into a :class:`MailItem`. A real Gmail
backend can be dropped in later behind the same ``list_unread`` /
``read`` / ``mark_read`` interface without touching the orchestrator.
"""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class MailItem:
    """One mail event, as seen by the pipeline."""

    id: str
    sender: str
    subject: str
    body: str
    received_at: str = ""
    labels: list = field(default_factory=list)
    read: bool = False

    @classmethod
    def from_dict(cls, data: dict) -> "MailItem":
        return cls(
            id=str(data.get("id", "")),
            sender=data.get("sender", ""),
            subject=data.get("subject", ""),
            body=data.get("body", ""),
            received_at=data.get("received_at", ""),
            labels=list(data.get("labels", [])),
            read=bool(data.get("read", False)),
        )

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "sender": self.sender,
            "subject": self.subject,
            "body": self.body,
            "received_at": self.received_at,
            "labels": list(self.labels),
            "read": self.read,
        }


class Trigger:
    """Polls a mail backend for new unread mail.

    ``mail_source`` must expose ``list_unread()`` returning an iterable of
    mail dicts (or :class:`MailItem` objects).
    """

    def __init__(self, mail_source):
        self.mail_source = mail_source
        self._seen: set = set()

    def poll(self) -> list:
        """Return all currently unread mail as :class:`MailItem` events."""
        items = []
        for raw in self.mail_source.list_unread():
            item = raw if isinstance(raw, MailItem) else MailItem.from_dict(raw)
            if item.id in self._seen:
                continue
            self._seen.add(item.id)
            items.append(item)
        return items

    def __iter__(self):
        return iter(self.poll())
