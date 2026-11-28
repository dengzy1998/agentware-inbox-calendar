"""Mock backends: unread listing, read/mark_read, mock-only send, calendar."""

from datetime import date

import pytest

from inbox_agent.mail_mock import MockCalendar, MockGmail


def test_seed_loads_ten_mails_covering_all_scenarios():
    gmail = MockGmail()
    assert len(gmail.list_all()) == 12
    subjects = [m["subject"] for m in gmail.list_all()]
    assert any("URGENT" in s for s in subjects)
    assert any("Invoice" in s for s in subjects)
    assert any("Blursday" in s for s in subjects)
    assert any("verify your mailbox" in s for s in subjects)
    # L10: the seed also exercises the firewall paths.
    assert any("Q3 budget" in s for s in subjects)
    assert any("Sync Tuesday at 11:00" in s for s in subjects)


def test_list_unread_then_mark_read():
    gmail = MockGmail()
    assert len(gmail.list_unread()) == 12
    gmail.mark_read("m001")
    assert len(gmail.list_unread()) == 11
    assert gmail.read("m001")["read"] is True


def test_read_unknown_mail_raises():
    gmail = MockGmail()
    with pytest.raises(KeyError):
        gmail.read("nope")


def test_send_is_mock_only_and_appends_to_outbox(tmp_path):
    gmail = MockGmail(data_dir=tmp_path)
    record = gmail.send({"to": "a@example.com", "subject": "Re: hi",
                         "body": "hello", "template": "acknowledge"})
    assert record["mock"] is True
    assert len(gmail.outbox) == 1
    assert (tmp_path / "outbox.json").exists()


def test_mock_calendar_lists_events_by_day():
    cal = MockCalendar()
    events = cal.list_events(date(2026, 12, 1))
    assert len(events) == 2
    assert cal.list_events(date(2026, 12, 5)) == []


def test_mock_calendar_create_event():
    cal = MockCalendar()
    event = cal.create_event("Test", "2026-12-01T10:00:00",
                             "2026-12-01T10:30:00", ["x@example.com"])
    assert event["mock"] is True
    assert len(cal.list_events(date(2026, 12, 1))) == 3
