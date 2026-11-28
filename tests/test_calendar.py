"""Calendar: free-slot finding, requested-time honouring, no double-booking."""

from datetime import date, datetime

import pytest

from inbox_agent.calendar import CalendarOps, parse_meeting_time


class FakeBackend:
    def __init__(self, events):
        self.events = list(events)

    def list_events(self, day):
        return [e for e in self.events if e["start"][:10] == str(day)]

    def find_free_slot(self, duration_min, day):
        return CalendarOps(self).find_free_slot(duration_min, day)

    def create_event(self, title, start, end, attendees=None):
        event = {"title": title, "start": start, "end": end,
                 "attendees": list(attendees or [])}
        self.events.append(event)
        return event


def backend():
    return FakeBackend([
        {"title": "Team standup", "start": "2026-12-01T09:00:00",
         "end": "2026-12-01T10:00:00", "attendees": []},
        {"title": "Product review", "start": "2026-12-01T14:00:00",
         "end": "2026-12-01T15:30:00", "attendees": []},
    ])


def test_free_slot_skips_busy_blocks():
    ops = CalendarOps(backend())
    slot = ops.find_free_slot(30, date(2026, 12, 1))
    assert slot is not None
    start, end = slot
    assert start == datetime(2026, 12, 1, 10, 0)
    assert end == datetime(2026, 12, 1, 10, 30)


def test_free_slot_none_when_day_full():
    busy = FakeBackend([
        {"title": "All day", "start": "2026-12-02T09:00:00",
         "end": "2026-12-02T17:00:00", "attendees": []},
    ])
    assert CalendarOps(busy).find_free_slot(30, date(2026, 12, 2)) is None


def test_create_event_then_no_double_booking():
    ops = CalendarOps(backend())
    ops.create_event("Call", datetime(2026, 12, 1, 10, 0),
                     datetime(2026, 12, 1, 10, 30), ["a@example.com"])
    with pytest.raises(ValueError, match="double-booking"):
        ops.create_event("Overlap", datetime(2026, 12, 1, 10, 15),
                         datetime(2026, 12, 1, 10, 45))


def test_create_event_adjacent_is_fine():
    ops = CalendarOps(backend())
    event = ops.create_event("Call", datetime(2026, 12, 1, 10, 0),
                             datetime(2026, 12, 1, 10, 30))
    assert event["title"] == "Call"


def test_create_event_end_before_start_rejected():
    ops = CalendarOps(backend())
    with pytest.raises(ValueError):
        ops.create_event("Bad", datetime(2026, 12, 1, 11, 0),
                         datetime(2026, 12, 1, 10, 0))


def test_parse_weekday_and_time():
    parsed = parse_meeting_time("Let's meet Tuesday, December 1 at 10:00",
                                ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2026, 12, 1)
    assert parsed["time"].hour == 10


def test_parse_weekday_only_resolves_next_occurrence():
    parsed = parse_meeting_time("Can we meet Thursday?",
                                ref_date=date(2026, 11, 28))  # Saturday
    assert parsed["date"] == date(2026, 12, 3)  # next Thursday
    assert parsed["time"] is None


def test_parse_malformed_weekday_raises():
    with pytest.raises(ValueError):
        parse_meeting_time("Coffee next Blursday at 25:00?")


def test_parse_malformed_time_raises():
    with pytest.raises(ValueError):
        parse_meeting_time("Meet Thursday at 25:00")


def test_parse_no_date_returns_none():
    assert parse_meeting_time("Just checking in, any update?") is None


def test_parse_iso_date():
    parsed = parse_meeting_time("Confirming our call on Tue 2026-12-01 at 16:00",
                                ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2026, 12, 1)
    assert parsed["time"].hour == 16


def test_parse_abbreviated_weekday():
    parsed = parse_meeting_time("Team sync Tue 2026-12-01 at 10:00",
                                ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2026, 12, 1)


def test_parse_impossible_date_raises():
    with pytest.raises(ValueError):
        parse_meeting_time("Let's meet on Feb 30, 2026 at 10:00")


def test_parse_invalid_iso_date_raises():
    with pytest.raises(ValueError):
        parse_meeting_time("Meeting on 2026-13-45 if that works")


def test_parse_ordinary_day_words_not_malformed():
    assert parse_meeting_time("Let's meet after the holiday") is None


def test_parse_today_and_tomorrow():
    parsed = parse_meeting_time("Let's catch up today at 10:00",
                                ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2026, 11, 28)
    assert parsed["time"].hour == 10
    parsed = parse_meeting_time("Let's meet tomorrow at 10:00",
                                ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2026, 11, 29)
    assert parsed["time"].hour == 10


def test_parse_am_pm_colon_times():
    for text, hour in (("Tue 2026-12-01 at 2:00pm", 14),
                       ("Tue 2026-12-01 at 10:00am", 10),
                       ("Tue 2026-12-01 at 11:30am", 11)):
        parsed = parse_meeting_time(text, ref_date=date(2026, 11, 28))
        assert parsed["date"] == date(2026, 12, 1)
        assert parsed["time"].hour == hour, text
    assert parse_meeting_time("Meet Tue 2026-12-01 at 2:30pm",
                              ref_date=date(2026, 11, 28))["time"].minute == 30


def test_parse_lowercase_weekday_abbr_and_day_first():
    parsed = parse_meeting_time("meet tue at 2pm", ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2026, 12, 1)
    assert parsed["time"].hour == 14
    parsed = parse_meeting_time("Let's meet on 1 December at 10:00",
                                ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2026, 12, 1)
    parsed = parse_meeting_time("Meet 5 Jan at 2pm", ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2027, 1, 5)


def test_parse_feb29_rolls_to_next_leap_year():
    parsed = parse_meeting_time("Meet Feb 29 at 10:00",
                                ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2028, 2, 29)
    # Day-first form, ref date already past Feb 29 of a leap year:
    # must roll to the NEXT leap year, not raise.
    parsed = parse_meeting_time("Meet 29 Feb at 10:00",
                                ref_date=date(2028, 3, 1))
    assert parsed["date"] == date(2032, 2, 29)
    parsed = parse_meeting_time("Meet 29 Feb at 10:00",
                                ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2028, 2, 29)


def test_parse_time_nearest_date_mention():
    parsed = parse_meeting_time(
        "Call me at 9am to discuss, then let's meet Thursday at 2pm",
        ref_date=date(2026, 11, 28))
    assert parsed["date"] == date(2026, 12, 3)
    assert parsed["time"].hour == 14


def test_same_time_two_formats_is_one_token():
    from inbox_agent.calendar import find_time_tokens
    assert find_time_tokens("Meet at 2:00pm. Actually 2pm works.") == {(14, 0)}


def test_create_event_blocks_midnight_spanning_overlap():
    ops = CalendarOps(backend())
    ops.create_event("Late call", datetime(2026, 12, 1, 23, 0),
                     datetime(2026, 12, 2, 1, 0))
    with pytest.raises(ValueError, match="double-booking"):
        ops.create_event("Early call", datetime(2026, 12, 2, 0, 30),
                         datetime(2026, 12, 2, 1, 30))
