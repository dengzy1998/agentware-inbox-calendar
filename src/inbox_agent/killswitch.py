"""File-based kill switch (stdlib only).

Engaged = the flag file exists and contains exactly ``ENGAGED``.
The agent must call :func:`check_or_raise` before EVERY action
(including reads) — while engaged, nothing runs at all.

Written 2026-11-28 inside the Agentware 2026 code window (Track T1).
"""

from __future__ import annotations

from pathlib import Path

__all__ = ["KillSwitch", "KillSwitchEngaged", "check_or_raise"]

_FLAG_CONTENT = "ENGAGED"


class KillSwitchEngaged(Exception):
    """Raised when an action is attempted while the kill switch is engaged."""


class KillSwitch:
    """A kill switch backed by a single flag file on disk."""

    def __init__(self, state_path):
        self.state_path = Path(state_path)
        if self.state_path.parent != Path("."):
            self.state_path.parent.mkdir(parents=True, exist_ok=True)

    def is_engaged(self) -> bool:
        """True iff the flag file exists and contains ``ENGAGED``.

        Fail closed: only a missing file means "not engaged". An
        unreadable flag file (permissions, I/O error, path shadowed by
        a directory) is treated as engaged — a safety control must
        never silently disengage on a filesystem fault.
        """
        try:
            return self.state_path.read_text(encoding="utf-8").strip() == _FLAG_CONTENT
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def engage(self) -> None:
        """Engage the kill switch (write the flag file)."""
        self.state_path.write_text(_FLAG_CONTENT + "\n", encoding="utf-8")

    def disengage(self) -> None:
        """Disengage the kill switch (remove the flag file)."""
        try:
            self.state_path.unlink()
        except FileNotFoundError:
            pass


def check_or_raise(killswitch) -> None:
    """Raise :class:`KillSwitchEngaged` if the switch is engaged.

    Accepts a :class:`KillSwitch` instance (or anything with an
    ``is_engaged()`` method). The agent calls this before EVERY action.
    """
    engaged = killswitch.is_engaged() if hasattr(killswitch, "is_engaged") \
        else bool(killswitch)
    if engaged:
        raise KillSwitchEngaged(
            "Kill switch is ENGAGED — all agent actions are halted.")
