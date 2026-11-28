"""Human-approval queue (stdlib only, SQLite-backed).

Policy (the guardrail):
- ``SEND`` and ``CALENDAR_CREATE`` are destructive and REQUIRE a human
  approval before execution.
- ``READ`` never requires approval and never enters the queue.

The agent submits a destructive action, the human approves/rejects it in
the monitoring panel (or here), and only then may the agent execute it.

Written 2026-11-28 inside the Agentware 2026 code window (Track T1).
Mock data only; never used with real Gmail.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

__all__ = ["ApprovalQueue", "POLICY", "requires_approval"]

POLICY = {
    "SEND": "approval",
    "CALENDAR_CREATE": "approval",
    "READ": "auto",
}


def requires_approval(kind: str) -> bool:
    """True iff ``kind`` needs human approval. Unknown kinds fail closed."""
    return POLICY.get(kind, "approval") == "approval"


class ApprovalQueue:
    """SQLite-backed approval queue for destructive agent actions."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        if self.db_path.parent != Path("."):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the panel serves requests on worker
        # threads while the agent owns the same objects on the main thread.
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS approvals (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                kind       TEXT NOT NULL,
                payload    TEXT NOT NULL,
                status     TEXT NOT NULL,
                reason     TEXT NOT NULL DEFAULT '',
                ts         TEXT NOT NULL,
                decided_ts TEXT
            )"""
        )
        # Executed-mail ledger: one row per mail_id already handled
        # (archived / ask_user / awaiting_approval / executed). A
        # re-delivered mail is skipped at the top of run_once, so it can
        # never be sent or booked twice — even after execution, even
        # after a restart with the same DB.
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS processed_mail (
                mail_id TEXT PRIMARY KEY,
                outcome TEXT NOT NULL,
                ts      TEXT NOT NULL
            )"""
        )
        self._conn.commit()

    def record_processed(self, mail_id: str, outcome: str) -> None:
        """Mark a mail handled. First outcome wins — except "executed",
        which upgrades any earlier outcome (awaiting_approval / ask_user
        must not mask the fact that the effect actually ran)."""
        ts = datetime.now().isoformat(timespec="seconds")
        self._conn.execute(
            "INSERT INTO processed_mail (mail_id, outcome, ts)"
            " VALUES (?, ?, ?)"
            " ON CONFLICT(mail_id) DO UPDATE SET outcome=excluded.outcome,"
            " ts=excluded.ts WHERE excluded.outcome='executed'",
            (str(mail_id), outcome, ts),
        )
        self._conn.commit()

    def was_processed(self, mail_id: str) -> bool:
        cur = self._conn.execute(
            "SELECT 1 FROM processed_mail WHERE mail_id=?", (str(mail_id),))
        return cur.fetchone() is not None

    def processed_outcome(self, mail_id: str):
        cur = self._conn.execute(
            "SELECT outcome FROM processed_mail WHERE mail_id=?",
            (str(mail_id),))
        row = cur.fetchone()
        return row[0] if row else None

    # -- writes -----------------------------------------------------------
    def submit(self, kind: str, payload: dict) -> int:
        """Queue a destructive action; return its id (status='pending').

        Validates the kind against the policy: unknown kinds and READ
        are refused — a typo'd kind must never silently enter the queue.
        """
        if kind not in POLICY or kind == "READ":
            raise ValueError(f"cannot submit kind {kind!r} to the approval queue")
        ts = datetime.now().isoformat(timespec="seconds")
        cur = self._conn.execute(
            "INSERT INTO approvals (kind, payload, status, ts)"
            " VALUES (?, ?, 'pending', ?)",
            (kind, json.dumps(payload), ts),
        )
        self._conn.commit()
        return cur.lastrowid

    def request(self, kind: str, payload: dict):
        """Policy-aware submit.

        Returns ``("auto", None)`` for READ (execute immediately, never
        queued) or ``("pending", id)`` for SEND / CALENDAR_CREATE.
        """
        if not requires_approval(kind):
            return "auto", None
        return "pending", self.submit(kind, payload)

    def approve(self, item_id: int) -> dict:
        """Set a pending item to 'approved'. Only from pending."""
        return self._decide(item_id, "approved", reason="")

    def reject(self, item_id: int, reason: str = "") -> dict:
        """Set a pending item to 'rejected'. Only from pending."""
        return self._decide(item_id, "rejected", reason=reason)

    def mark_executed(self, item_id: int) -> dict:
        """Set an approved item to 'executed' (idempotency guard).

        Only from 'approved', so an approved action can never run twice.
        """
        item = self.get(item_id)
        if item is None:
            raise KeyError(f"approval {item_id} does not exist")
        if item["status"] != "approved":
            raise ValueError(
                f"approval {item_id} is {item['status']}, not approved")
        decided_ts = datetime.now().isoformat(timespec="seconds")
        self._conn.execute(
            "UPDATE approvals SET status='executed', decided_ts=?"
            " WHERE id=?",
            (decided_ts, item_id),
        )
        self._conn.commit()
        return self.get(item_id)

    def _decide(self, item_id: int, status: str, reason: str) -> dict:
        item = self.get(item_id)
        if item is None:
            raise KeyError(f"approval {item_id} does not exist")
        if item["status"] != "pending":
            raise ValueError(
                f"approval {item_id} is {item['status']}, not pending")
        decided_ts = datetime.now().isoformat(timespec="seconds")
        self._conn.execute(
            "UPDATE approvals SET status=?, reason=?, decided_ts=?"
            " WHERE id=?",
            (status, reason, decided_ts, item_id),
        )
        self._conn.commit()
        return self.get(item_id)

    # -- reads ------------------------------------------------------------
    def get(self, item_id: int) -> dict | None:
        cur = self._conn.execute(
            "SELECT id, kind, payload, status, reason, ts, decided_ts"
            " FROM approvals WHERE id=?",
            (item_id,),
        )
        row = cur.fetchone()
        return self._row_to_dict(row) if row else None

    def pending(self) -> list[dict]:
        """All pending items, oldest first."""
        cur = self._conn.execute(
            "SELECT id, kind, payload, status, reason, ts, decided_ts"
            " FROM approvals WHERE status='pending' ORDER BY id"
        )
        return [self._row_to_dict(r) for r in cur.fetchall()]

    def list_all(self) -> list[dict]:
        cur = self._conn.execute(
            "SELECT id, kind, payload, status, reason, ts, decided_ts"
            " FROM approvals ORDER BY id"
        )
        return [self._row_to_dict(r) for r in cur.fetchall()]

    @staticmethod
    def _row_to_dict(row) -> dict:
        d = dict(zip(("id", "kind", "payload", "status", "reason",
                      "ts", "decided_ts"), row))
        try:
            d["payload"] = json.loads(d["payload"])
        except (TypeError, ValueError):
            d["payload"] = {}
        return d

    def close(self) -> None:
        self._conn.close()
