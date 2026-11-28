"""Mock backends: in-memory Gmail + Calendar seeded from JSON files.

MOCK ONLY. ``MockGmail.send`` appends to an in-memory outbox (and, when a
``data_dir`` is given, persists it to ``outbox.json``) — it never touches
a real mailbox. The seed files live under ``data/mock_seed/``.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from datetime import date, datetime
from pathlib import Path

DEFAULT_SEED_DIR = Path(__file__).resolve().parents[2] / "data" / "mock_seed"


def _load_json(path: Path):
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _atomic_write_json(path: Path, payload) -> None:
    """Write JSON via temp file + atomic rename (no torn writes)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".tmp.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class MockGmail:
    """In-memory mock mailbox."""

    # Capability marker: the agent only ever sends through a backend
    # that declares mock=True (T8). A real Gmail backend must not set it.
    mock = True

    def __init__(self, seed_dir=None, data_dir=None):
        self.seed_dir = Path(seed_dir) if seed_dir else DEFAULT_SEED_DIR
        self.data_dir = Path(data_dir) if data_dir else None
        self.mails = copy.deepcopy(_load_json(self.seed_dir / "mails.json"))
        self.outbox: list = []
        if self.data_dir:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            outbox_path = self.data_dir / "outbox.json"
            if outbox_path.exists():
                try:
                    self.outbox = _load_json(outbox_path)
                    if not isinstance(self.outbox, list):
                        raise ValueError("outbox.json is not a list")
                except Exception:
                    # Corrupt outbox: back it up and start empty instead
                    # of killing the run.
                    backup = self.data_dir / (
                        "outbox.json.corrupt-"
                        + datetime.now().strftime("%Y%m%d-%H%M%S"))
                    try:
                        outbox_path.rename(backup)
                    except OSError:
                        pass
                    self.outbox = []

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
            _atomic_write_json(self.data_dir / "outbox.json", self.outbox)
        return record


class MockCalendar:
    """In-memory mock calendar.

    With ``data_dir`` given, events persist to ``calendar-events.json``
    (atomic write) and are re-read on every ``list_events`` call, so
    the panel process and the CLI process share one event store.
    Without ``data_dir`` it is purely in-memory (tests).
    """

    mock = True

    def __init__(self, seed_dir=None, data_dir=None):
        self.seed_dir = Path(seed_dir) if seed_dir else DEFAULT_SEED_DIR
        self.data_dir = Path(data_dir) if data_dir else None
        self.events = copy.deepcopy(_load_json(self.seed_dir / "calendar.json"))
        if self.data_dir:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            events_path = self.data_dir / "calendar-events.json"
            if events_path.exists():
                try:
                    loaded = _load_json(events_path)
                    if isinstance(loaded, list):
                        self.events = loaded
                except Exception:
                    self.events = copy.deepcopy(
                        _load_json(self.seed_dir / "calendar.json"))
            else:
                self._persist()

    def _persist(self):
        if self.data_dir:
            _atomic_write_json(self.data_dir / "calendar-events.json",
                               self.events)

    def _refresh(self):
        if self.data_dir:
            events_path = self.data_dir / "calendar-events.json"
            if events_path.exists():
                try:
                    loaded = _load_json(events_path)
                    if isinstance(loaded, list):
                        self.events = loaded
                except Exception:
                    pass

    def list_events(self, day) -> list:
        self._refresh()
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
        self._refresh()
        event = {
            "title": title,
            "start": start if isinstance(start, str) else start.isoformat(),
            "end": end if isinstance(end, str) else end.isoformat(),
            "attendees": list(attendees or []),
            "mock": True,
        }
        self.events.append(event)
        self._persist()
        return copy.deepcopy(event)
