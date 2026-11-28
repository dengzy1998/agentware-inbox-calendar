"""Append-only, hash-chained audit log (stdlib only).

Every event is one row. Each row's ``hash`` chains to the previous row::

    hash = sha256(prev_hash + ts + actor + action + detail + status)

There is deliberately NO update/delete method on this class: the log is
append-only by construction. Any later modification of a stored row
(including by raw SQL) breaks :meth:`AuditLog.verify_chain`.

Written 2026-11-28 inside the Agentware 2026 code window (Track T1).
Mock data only; never used with real Gmail.
"""

from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime
from pathlib import Path

__all__ = ["AuditLog"]

_GENESIS_PREV_HASH = ""


def _row_hash(prev_hash: str, ts: str, actor: str, action: str,
              detail: str, status: str) -> str:
    material = prev_hash + ts + actor + action + detail + status
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class AuditLog:
    """Append-only SQLite audit log with a tamper-evident hash chain."""

    def __init__(self, db_path):
        self.db_path = Path(db_path)
        if self.db_path.parent != Path("."):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # check_same_thread=False: the panel serves requests on worker
        # threads while the agent owns the same objects on the main thread.
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.execute(
            """CREATE TABLE IF NOT EXISTS events (
                id        INTEGER PRIMARY KEY,
                ts        TEXT NOT NULL,
                actor     TEXT NOT NULL,
                action    TEXT NOT NULL,
                detail    TEXT NOT NULL,
                status    TEXT NOT NULL,
                prev_hash TEXT NOT NULL,
                hash      TEXT NOT NULL
            )"""
        )
        self._conn.commit()

    # -- writes (append only) -------------------------------------------
    def log_event(self, actor: str, action: str, detail: str,
                  status: str = "ok") -> int:
        """Append one event; return its row id."""
        ts = datetime.now().isoformat(timespec="seconds")
        prev_hash = self._last_hash()
        row_hash = _row_hash(prev_hash, ts, actor, action, detail, status)
        cur = self._conn.execute(
            "INSERT INTO events (ts, actor, action, detail, status,"
            " prev_hash, hash) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (ts, actor, action, detail, status, prev_hash, row_hash),
        )
        self._conn.commit()
        return cur.lastrowid

    # -- reads ------------------------------------------------------------
    def list_today(self) -> list[dict]:
        """All events logged today (local date), oldest first."""
        today = datetime.now().date().isoformat()
        cur = self._conn.execute(
            "SELECT id, ts, actor, action, detail, status, prev_hash, hash"
            " FROM events WHERE substr(ts, 1, 10) = ? ORDER BY id",
            (today,),
        )
        return [self._row_to_dict(r) for r in cur.fetchall()]

    def list_all(self) -> list[dict]:
        cur = self._conn.execute(
            "SELECT id, ts, actor, action, detail, status, prev_hash, hash"
            " FROM events ORDER BY id"
        )
        return [self._row_to_dict(r) for r in cur.fetchall()]

    def verify_chain(self) -> tuple[bool, int | None]:
        """Recompute the whole chain.

        Returns ``(True, None)`` when intact, else ``(False, bad_row_id)``
        for the first row whose stored hash (or prev_hash link) mismatches.
        """
        prev_hash = _GENESIS_PREV_HASH
        for row in self.list_all():
            expected = _row_hash(prev_hash, row["ts"], row["actor"],
                                 row["action"], row["detail"], row["status"])
            if row["prev_hash"] != prev_hash or row["hash"] != expected:
                return False, row["id"]
            prev_hash = row["hash"]
        return True, None

    # -- internals --------------------------------------------------------
    def _last_hash(self) -> str:
        cur = self._conn.execute(
            "SELECT hash FROM events ORDER BY id DESC LIMIT 1")
        row = cur.fetchone()
        return row[0] if row else _GENESIS_PREV_HASH

    @staticmethod
    def _row_to_dict(r) -> dict:
        keys = ("id", "ts", "actor", "action", "detail", "status",
                "prev_hash", "hash")
        return dict(zip(keys, r))

    def close(self) -> None:
        self._conn.close()


if __name__ == "__main__":
    # Tamper demo: log 3 events, verify OK, modify one row in place
    # with raw SQL, verify FAILS. Run: python -m inbox_agent.audit
    import os
    import tempfile

    demo_db = os.path.join(tempfile.mkdtemp(), "audit-demo.db")
    log = AuditLog(demo_db)
    log.log_event("agent", "READ", "listed inbox (mock)")
    log.log_event("agent", "SEND_REQUESTED", "draft to alice@example.test")
    log.log_event("human", "APPROVE", "approved send #1")
    print("chain before tamper:", log.verify_chain())
    conn = sqlite3.connect(demo_db)
    conn.execute("UPDATE events SET detail='TAMPERED' WHERE id=2")
    conn.commit()
    conn.close()
    print("chain after tamper: ", log.verify_chain())
    assert log.verify_chain() == (False, 2)
    print("tamper correctly detected at row 2")
