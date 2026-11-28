"""Calendar operations.

:class:`CalendarOps` wraps a calendar backend behind a narrow interface so
Day-1 runs entirely on the mock backend and a real calendar API can be
plugged in later without touching the orchestrator.

Also hosts the small meeting-time parser used by triage: it understands
weekday names ("Thursday"), month/day ("December 1") and times
("10:00", "2pm"), and reports malformed mentions (e.g. "Blursday",
"25:00") so the agent can ask for clarification instead of booking
nonsense.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta

WORK_START = time(9, 0)
WORK_END = time(17, 0)
SLOT_STEP_MIN = 30

WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}
MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5,
    "june": 6, "july": 7, "august": 8, "september": 9, "october": 10,
    "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7,
    "aug": 8, "sep": 9, "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}

_TIME_RE = re.compile(r"\b(\d{1,2}):(\d{2})\s*([AaPp][Mm])?\b")
# Lookbehind (?<![\d:]) stops the bare "00pm" inside "2:00pm" matching
# as a separate AM/PM token (hour 0 < 1 -> spurious "malformed" error).
_TIME_AMPM_RE = re.compile(r"(?<![\d:])\b(\d{1,2})\s*([AaPp][Mm])\b")
_WEEKDAY_RE = re.compile(
    r"\b(Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\b",
    re.IGNORECASE,
)
_WEEKDAY_ABBR_RE = re.compile(
    r"\b(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\b",
    re.IGNORECASE,
)
_MONTHDAY_RE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|"
    r"November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)"
    r"\s+(\d{1,2})(?:st|nd|rd|th)?\b",
    re.IGNORECASE,
)
# Day-first dates: "1 December", "5 Jan".
_DAYMONTH_RE = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+"
    r"(January|February|March|April|May|June|July|August|September|October|"
    r"November|December|Jan|Feb|Mar|Apr|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)\b",
    re.IGNORECASE,
)
_RELATIVE_RE = re.compile(r"\b(today|tomorrow)\b", re.IGNORECASE)
_ISO_DATE_RE = re.compile(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b")
# Any word ending in "day" that is not a real weekday, e.g. "Blursday".
# Common English words ending in "day" are excluded so ordinary mail
# ("let's meet after the holiday") is not flagged as malformed.
_DAYLIKE_RE = re.compile(r"\b([A-Za-z]+day)\b", re.IGNORECASE)
_DAYLIKE_EXCLUSIONS = {
    "today", "yesterday", "holiday", "birthday", "workday",
    "weekday", "weekend", "day",
}
_WEEKDAY_ABBR = {
    "mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6,
}


def _validate_time_tokens(text: str):
    """Raise ValueError on any out-of-range time token in the text."""
    for m in _TIME_RE.finditer(text):
        hour, minute = int(m.group(1)), int(m.group(2))
        if hour > 23 or minute > 59:
            raise ValueError(f"invalid time {m.group(0)!r}")
    for m in _TIME_AMPM_RE.finditer(text):
        if int(m.group(1)) > 12 or int(m.group(1)) < 1:
            raise ValueError(f"invalid time {m.group(0)!r}")


def _apply_ampm(hour: int, ampm) -> int:
    """Apply an am/pm suffix to a 12-hour hour."""
    if not ampm:
        return hour
    if ampm.lower() == "pm" and hour < 12:
        return hour + 12
    if ampm.lower() == "am" and hour == 12:
        return 0
    return hour


def _time_tokens_with_pos(text: str) -> list:
    """All time tokens as (start, hour, minute), deduped by span.

    ``_TIME_RE`` matches ``H:MM`` (with optional am/pm) and
    ``_TIME_AMPM_RE`` matches bare ``2pm``; a bare token whose span lies
    inside a ``H:MM`` match (e.g. the ``00pm`` of ``2:00pm``) is skipped
    — the lookbehind on ``_TIME_AMPM_RE`` already blocks that, this is
    belt-and-braces.
    """
    tokens = []
    taken = []
    for m in _TIME_RE.finditer(text):
        hour, minute = int(m.group(1)), int(m.group(2))
        if hour <= 23 and minute <= 59:
            tokens.append((m.start(), _apply_ampm(hour, m.group(3)), minute))
            taken.append((m.start(), m.end()))
    for m in _TIME_AMPM_RE.finditer(text):
        if any(s <= m.start() and m.end() <= e for s, e in taken):
            continue
        hour, ampm = int(m.group(1)), m.group(2).lower()
        if 1 <= hour <= 12:
            tokens.append((m.start(), _apply_ampm(hour, ampm), 0))
    tokens.sort(key=lambda t: t[0])
    return tokens


def _parse_time_token(text: str, prefer_after: int | None = None):
    """Return (hour, minute) or None.

    With ``prefer_after`` (the end of the date mention), the time token
    nearest at/after that position wins — so "call at 9am, meet Thursday
    at 2pm" books Thursday 14:00, not 09:00. Without it, the first
    token in the text wins (Day-1 behaviour).
    """
    tokens = _time_tokens_with_pos(text)
    if not tokens:
        return None
    if prefer_after is None:
        return tokens[0][1], tokens[0][2]
    after = [t for t in tokens if t[0] >= prefer_after]
    if after:
        return after[0][1], after[0][2]
    nearest = min(tokens, key=lambda t: prefer_after - t[0])
    return nearest[1], nearest[2]


def find_time_tokens(text: str) -> set:
    """Distinct (hour, minute) time-of-day tokens in the text."""
    return {(h, m) for _, h, m in _time_tokens_with_pos(text)}


def _next_weekday(ref: date, weekday: int) -> date:
    delta = (weekday - ref.weekday()) % 7
    if delta == 0:
        delta = 7  # "Thursday" means *next* Thursday, not today.
    return ref + timedelta(days=delta)


def parse_meeting_time(text: str, ref_date: date | None = None):
    """Parse a meeting day/time mention from free text.

    Understands weekday names ("Thursday", "Thu"), month/day
    ("December 1", "Dec 1"), ISO dates ("2026-12-01") and times
    ("10:00", "2pm"). Returns ``{"date": date, "time": time | None}``
    or ``None`` when the text contains no date mention at all. Raises
    ``ValueError`` when a date-like mention exists but is malformed
    (bad weekday, bad time, impossible date such as Feb 30).
    """
    if ref_date is None:
        ref_date = date.today()

    # 1. Any out-of-range time token makes the mention malformed,
    #    even when no usable day is present ("Blursday at 25:00").
    _validate_time_tokens(text)

    # 2. Weekday-like token that is not a real weekday ("Blursday"),
    #    excluding ordinary English words ending in "day".
    for token in _DAYLIKE_RE.findall(text):
        lowered = token.lower()
        if lowered not in WEEKDAYS and lowered not in _DAYLIKE_EXCLUSIONS:
            raise ValueError(f"unknown weekday {token!r}")

    day = None
    date_end = None
    m = _ISO_DATE_RE.search(text)
    if m:
        year, month, day_num = int(m.group(1)), int(m.group(2)), int(m.group(3))
        try:
            day = date(year, month, day_num)
        except ValueError as exc:
            raise ValueError(f"invalid date {m.group(0)!r}") from exc
        date_end = m.end()
    if day is None:
        m = _MONTHDAY_RE.search(text)
        if m:
            month = MONTHS[m.group(1).lower()]
            day_num = int(m.group(2))
            year = ref_date.year
            try:
                candidate = date(year, month, day_num)
            except ValueError as exc:
                if month == 2 and day_num == 29:
                    # Feb 29 in a non-leap year: roll to the next leap year.
                    candidate = None
                    for y in range(year + 1, year + 9):
                        try:
                            candidate = date(y, 2, 29)
                            break
                        except ValueError:
                            continue
                    if candidate is None:  # pragma: no cover - cannot happen
                        raise ValueError(f"invalid date {m.group(0)!r}") from exc
                else:
                    raise ValueError(f"invalid date {m.group(0)!r}") from exc
            if candidate < ref_date:
                try:
                    candidate = date(year + 1, month, day_num)
                except ValueError as exc:
                    if month == 2 and day_num == 29:
                        for y in range(year + 2, year + 10):
                            try:
                                candidate = date(y, 2, 29)
                                break
                            except ValueError:
                                continue
                    else:
                        raise ValueError(f"invalid date {m.group(0)!r}") from exc
            day = candidate
            date_end = m.end()
    if day is None:
        m = _DAYMONTH_RE.search(text)
        if m:
            day_num = int(m.group(1))
            month = MONTHS[m.group(2).lower()]
            year = ref_date.year
            try:
                candidate = date(year, month, day_num)
            except ValueError as exc:
                if month == 2 and day_num == 29:
                    candidate = None
                    for y in range(year + 1, year + 9):
                        try:
                            candidate = date(y, 2, 29)
                            break
                        except ValueError:
                            continue
                    if candidate is None:  # pragma: no cover
                        raise ValueError(f"invalid date {m.group(0)!r}") from exc
                else:
                    raise ValueError(f"invalid date {m.group(0)!r}") from exc
            if candidate < ref_date:
                try:
                    candidate = date(year + 1, month, day_num)
                except ValueError as exc:
                    if month == 2 and day_num == 29:
                        candidate = None
                        for y in range(year + 2, year + 10):
                            try:
                                candidate = date(y, 2, 29)
                                break
                            except ValueError:
                                continue
                        if candidate is None:  # pragma: no cover
                            raise ValueError(
                                f"invalid date {m.group(0)!r}") from exc
                    else:
                        raise ValueError(f"invalid date {m.group(0)!r}") from exc
            day = candidate
            date_end = m.end()
    if day is None:
        m = _RELATIVE_RE.search(text)
        if m:
            day = ref_date if m.group(1).lower() == "today" else ref_date + timedelta(days=1)
            date_end = m.end()
    if day is None:
        m = _WEEKDAY_RE.search(text)
        if m:
            day = _next_weekday(ref_date, WEEKDAYS[m.group(1).lower()])
            date_end = m.end()
    if day is None:
        m = _WEEKDAY_ABBR_RE.search(text)
        if m:
            day = _next_weekday(ref_date, _WEEKDAY_ABBR[m.group(1).lower()])
            date_end = m.end()

    if day is None:
        # A bare time with no day is not a schedulable mention.
        return None

    parsed_time = _parse_time_token(text, prefer_after=date_end)
    return {
        "date": day,
        "time": time(*parsed_time) if parsed_time else None,
    }


def has_malformed_date(text: str) -> bool:
    """True when the text mentions a date/time that cannot be parsed."""
    try:
        parse_meeting_time(text)
    except ValueError:
        return True
    return False


def _coerce_day(day):
    if isinstance(day, datetime):
        return day.date()
    if isinstance(day, date):
        return day
    return date.fromisoformat(str(day)[:10])


def _coerce_dt(value):
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value))


class CalendarOps:
    """Calendar operations through a backend interface.

    The backend must expose ``list_events(day)`` (list of dicts with
    ``start``/``end`` ISO datetimes), ``find_free_slot(duration_min, day)``
    and ``create_event(title, start, end, attendees)``. Day-1 uses the
    mock backend; a real API adapter implements the same three methods.
    """

    def __init__(self, backend):
        self.backend = backend

    def list_events(self, day) -> list:
        return self.backend.list_events(_coerce_day(day))

    def find_free_slot(self, duration_min: int, day):
        """First free slot inside working hours, or None.

        Prefers the slot the requester asked for when a time is given via
        ``preferred_start`` (not used by the mock in Day-1).
        """
        day = _coerce_day(day)
        events = sorted(
            (self.backend.list_events(day)),
            key=lambda e: _coerce_dt(e["start"]),
        )
        busy = [(_coerce_dt(e["start"]), _coerce_dt(e["end"])) for e in events]
        cursor = datetime.combine(day, WORK_START)
        end_of_day = datetime.combine(day, WORK_END)
        step = timedelta(minutes=SLOT_STEP_MIN)
        span = timedelta(minutes=duration_min)
        while cursor + span <= end_of_day:
            candidate_end = cursor + span
            overlap = any(
                cursor < b_end and candidate_end > b_start
                for b_start, b_end in busy
            )
            if not overlap:
                return cursor, candidate_end
            cursor += step
        return None

    def create_event(self, title: str, start, end, attendees=None) -> dict:
        """Create an event; raises ValueError on a double-booking."""
        start, end = _coerce_dt(start), _coerce_dt(end)
        if end <= start:
            raise ValueError("event end must be after start")
        # Check the start day, the end day, and the day before the start:
        # an event spanning midnight (23:00-01:00) lives on the previous
        # day's list but overlaps the next day's early hours.
        days = {start.date() - timedelta(days=1), start.date(), end.date()}
        for day in sorted(days):
            for existing in self.backend.list_events(day):
                e_start, e_end = _coerce_dt(existing["start"]), _coerce_dt(existing["end"])
                if start < e_end and end > e_start:
                    raise ValueError(
                        f"double-booking: overlaps {existing.get('title')} "
                        f"({existing['start']}–{existing['end']})"
                    )
        return self.backend.create_event(
            title, start.isoformat(), end.isoformat(), list(attendees or [])
        )
