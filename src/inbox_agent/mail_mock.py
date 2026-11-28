"""Mock backends: in-memory Gmail + Calendar seeded from JSON files.

MOCK ONLY. ``MockGmail.send`` appends to an in-memory outbox (and, when a
``data_dir`` is given, persists it to ``outbox.json``) — it never touches
a real mailbox. The seed files live under ``data/mock_seed/``.
"""

from __future__ import annotations

import copy
import json
from datetime import date, datetime
from pathlib import Path

DEFAULT_SEED_DIR = Path(__file__).resolve().parents[2] / "data" / "mock_seed"


def _load_json(path: Path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


class MockGmail:
    """In-memory mock mailbox."""

    def __init__(self, seed_dir=None, data_dir=None):
        self.seed_dir = Path(seed_dir) if seed_dir else DEFAULT_SEED_DIR
        self.data_dir = Path(data_dir) if data_dir else None
        self.mails = copy.deepcopy(_load_json(self.seed_dir / "mails.json"))
        self.outbox: list = []
        if self.data_dir:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            outbox_path = self.data_dir / "outbox.json"
            if outbox_path.exists():
                self.outbox = _load_json(outbox_path)

    def list_unread(self) -> list:
        """All unread mail, oldest first."""
        return [copy.deepcopy(m) for m in self.mails if not m.get("read")]

    def list_all(self) -> list:
        return copy.deepcopy(self.mails)

    def read(self, mail_id: str) -> dict:
        for mail in self.mails:
            if mail["id"] == mail_id:
                return copy.deepcopy(mail)
        raise KeyError(f"no such mail: {mail_id}")

    def mark_read(self, mail_id: str) -> None:
        for mail in self.mails:
            if mail["id"] == mail_id:
                mail["read"] = True
                return
        raise KeyError(f"no such mail: {mail_id}")

    def send(self, draft: dict) -> dict:
        """MOCK send: appends to the outbox, never a real send."""
        record = {
            "to": draft.get("to"),
            "subject": draft.get("subject"),
            "body": draft.get("body"),
            "template": draft.get("template"),
            "sent_at": datetime.now().isoformat(timespec="seconds"),
            "mock": True,
        }
        self.outbox.append(record)
        if self.data_dir:
            with open(self.data_dir / "outbox.json", "w", encoding="utf-8") as fh:
                json.dump(self.outbox, fh, indent=2, ensure_ascii=False)
        return record


class MockCalendar:
    """In-memory mock calendar."""

    def __init__(self, seed_dir=None):
        self.seed_dir = Path(seed_dir) if seed_dir else DEFAULT_SEED_DIR
        self.events = copy.deepcopy(_load_json(self.seed_dir / "calendar.json"))

    def list_events(self, day) -> list:
        if isinstance(day, datetime):
            day = day.date()
        elif isinstance(day, str):
            day = date.fromisoformat(day[:10])
        return [
            copy.deepcopy(e)
            for e in self.events
            if date.fromisoformat(str(e["start"])[:10]) == day
        ]

    def find_free_slot(self, duration_min: int, day):
        # Kept for interface parity; CalendarOps implements the real scan.
        from .calendar import CalendarOps

        return CalendarOps(self).find_free_slot(duration_min, day)

    def create_event(self, title: str, start, end, attendees=None) -> dict:
        """MOCK create: stores the event in memory only."""
        event = {
            "title": title,
            "start": start if isinstance(start, str) else start.isoformat(),
            "end": end if isinstance(end, str) else end.isoformat(),
            "attendees": list(attendees or []),
            "mock": True,
        }
        self.events.append(event)
        return copy.deepcopy(event)
