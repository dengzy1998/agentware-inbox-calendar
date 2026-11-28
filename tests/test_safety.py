"""Safety tests for the Agentware 2026 Track T1 safety rails.

Covers: approval gating (SEND/CALENDAR_CREATE), kill switch blocking
ALL actions incl. reads, append-only hash-chained audit log + tamper
detection, READ/SEND permission split, and the monitoring panel endpoints.

Run from the repo root:
    PYTHONPATH=$HOME/.local/lib/python3.12/site-packages:~/.local/lib/python3.12/site-packages \
    PYTHONPATH=src:$PYTHONPATH ~/.local/bin/pytest tests/test_safety.py -v
(or simply: PYTHONPATH=src:$HOME/.local/lib/python3.12/site-packages \
 ~/.local/bin/pytest tests/test_safety.py -v)
"""

import sqlite3
import sys
import urllib.request
import urllib.error
from pathlib import Path

import pytest

# Make `inbox_agent` importable from src/ without a conftest.py.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from inbox_agent.agent import (  # noqa: E402
    execute_approved, make_approval, make_audit, make_killswitch, run_once,
)
from inbox_agent.approve import POLICY, ApprovalQueue, requires_approval  # noqa: E402
from inbox_agent.audit import AuditLog  # noqa: E402
from inbox_agent.calendar import CalendarOps  # noqa: E402
from inbox_agent.killswitch import (  # noqa: E402
    KillSwitch,
    KillSwitchEngaged,
    check_or_raise,
)
from inbox_agent.mail_mock import MockCalendar, MockGmail  # noqa: E402
from inbox_agent.panel import serve_panel  # noqa: E402


def _real_setup(tmp_path):
    """Full real pipeline (not a helper gate): run_once + execute_approved."""
    data_dir = tmp_path / "run"
    gmail = MockGmail(data_dir=data_dir)
    calendar = CalendarOps(MockCalendar())
    approval = make_approval(data_dir / "approvals.db")
    audit = make_audit(data_dir / "audit.db")
    killswitch = make_killswitch(data_dir / "killswitch.flag")
    return gmail, calendar, approval, audit, killswitch, data_dir


def _run_real(gmail, calendar, approval, audit, killswitch, data_dir,
              mail_id, auto_approve=False):
    mail = gmail.read(mail_id)
    return run_once(mail, calendar=calendar, approval=approval, audit=audit,
                    killswitch=killswitch, data_dir=data_dir,
                    trace_dir=data_dir / "traces", auto_approve=auto_approve,
                    mail_backend=gmail)


# ---------------------------------------------------------------- helpers
@pytest.fixture
def queue(tmp_path):
    return ApprovalQueue(tmp_path / "approvals.db")


@pytest.fixture
def audit(tmp_path):
    return AuditLog(tmp_path / "audit.db")


@pytest.fixture
def killswitch(tmp_path):
    return KillSwitch(tmp_path / "killswitch.flag")


# ------------------------------------------------------- (a)(b) approval gate
# These tests exercise the REAL gate (run_once + execute_approved), not a
# local helper: deleting the production gate must fail them (T3).
def test_send_without_approval_never_executes(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = _real_setup(tmp_path)
    result = _run_real(gmail, calendar, approval, audit, killswitch,
                       data_dir, "m002")
    assert result["sent"] is False
    assert len(approval.pending()) == 1
    done = execute_approved(approval=approval, audit=audit,
                            killswitch=killswitch, mail_backend=gmail,
                            calendar=calendar, data_dir=data_dir)
    assert done == []  # still pending: nothing executes
    assert len(gmail.outbox) == 0


def test_approve_then_execution_proceeds(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = _real_setup(tmp_path)
    _run_real(gmail, calendar, approval, audit, killswitch, data_dir, "m002")
    for item in approval.pending():
        approval.approve(item["id"])
    done = execute_approved(approval=approval, audit=audit,
                            killswitch=killswitch, mail_backend=gmail,
                            calendar=calendar, data_dir=data_dir)
    assert len(done) == 1
    assert len(gmail.outbox) == 1
    assert approval.get(done[0]["id"])["status"] == "executed"


def test_reject_blocks_execution(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = _real_setup(tmp_path)
    _run_real(gmail, calendar, approval, audit, killswitch, data_dir, "m010")
    assert len(approval.pending()) == 2
    for item in approval.pending():
        approval.reject(item["id"], reason="wrong time")
    done = execute_approved(approval=approval, audit=audit,
                            killswitch=killswitch, mail_backend=gmail,
                            calendar=calendar, data_dir=data_dir)
    assert done == []
    assert len(gmail.outbox) == 0
    from datetime import date
    assert len(calendar.list_events(date(2026, 12, 1))) == 2


def test_approve_reject_only_from_pending(queue):
    item_id = queue.submit("SEND", {"to": "bob@example.test"})
    queue.approve(item_id)
    with pytest.raises(ValueError):
        queue.approve(item_id)
    with pytest.raises(ValueError):
        queue.reject(item_id)
    with pytest.raises(KeyError):
        queue.approve(999999)


def test_mark_executed_only_from_approved_and_prevents_rerun(tmp_path):
    gmail, calendar, approval, audit, killswitch, data_dir = _real_setup(tmp_path)
    _run_real(gmail, calendar, approval, audit, killswitch, data_dir, "m002")
    item_id = approval.pending()[0]["id"]
    with pytest.raises(ValueError):
        approval.mark_executed(item_id)  # still pending: cannot execute
    approval.approve(item_id)
    approval.mark_executed(item_id)
    assert approval.get(item_id)["status"] == "executed"
    done = execute_approved(approval=approval, audit=audit,
                            killswitch=killswitch, mail_backend=gmail,
                            calendar=calendar, data_dir=data_dir)
    assert done == []
    assert len(gmail.outbox) == 0


def test_submit_rejects_unknown_and_read_kinds(queue):
    with pytest.raises(ValueError):
        queue.submit("READ", {"query": "inbox"})
    with pytest.raises(ValueError):
        queue.submit("EXPLODE", {"to": "x@example.test"})
    assert queue.pending() == []


# ------------------------------------------------------------- (c) kill switch
def test_killswitch_blocks_all_actions_including_reads(killswitch):
    check_or_raise(killswitch)  # disengaged: no raise
    killswitch.engage()
    assert killswitch.is_engaged() is True
    with pytest.raises(KillSwitchEngaged):
        check_or_raise(killswitch)  # would block a READ too
    with pytest.raises(KillSwitchEngaged):
        check_or_raise(killswitch)  # would block a SEND too
    killswitch.disengage()
    assert killswitch.is_engaged() is False
    check_or_raise(killswitch)  # restored: actions allowed again


def test_killswitch_flag_file_contents(tmp_path):
    flag = tmp_path / "flag"
    ks = KillSwitch(flag)
    assert ks.is_engaged() is False
    ks.engage()
    assert flag.read_text().strip() == "ENGAGED"
    flag.write_text("something else")
    assert ks.is_engaged() is False  # only exact ENGAGED counts
    ks.disengage()
    assert not flag.exists()
    ks.disengage()  # disengaging twice is fine


def test_killswitch_unreadable_flag_fails_closed(tmp_path):
    """M16: a flag file that exists but cannot be read counts as ENGAGED."""
    import os
    flag = tmp_path / "flag"
    flag.write_text("ENGAGED\n")
    ks = KillSwitch(flag)
    assert ks.is_engaged() is True
    # Simulate an I/O error (e.g. path shadowed by a directory).
    os.chmod(flag, 0)
    try:
        # Root can still read a 000 file, so mock the read instead.
        from unittest import mock
        with mock.patch.object(Path, "read_text",
                               side_effect=OSError("unreadable")):
            assert ks.is_engaged() is True
    finally:
        os.chmod(flag, 0o644)


# ------------------------------------------------------- (d) audit log
def test_audit_log_append_only_and_chain_verifies(audit):
    audit.log_event("agent", "READ", "listed inbox (mock)")
    audit.log_event("agent", "SEND_REQUESTED", "draft #1 queued")
    audit.log_event("human", "APPROVE", "approved #1")
    ok, bad = audit.verify_chain()
    assert (ok, bad) == (True, None)
    assert len(audit.list_today()) == 3


def test_audit_log_has_no_update_or_delete_api():
    assert not hasattr(AuditLog, "update")
    assert not hasattr(AuditLog, "delete")
    assert not hasattr(AuditLog, "remove")
    assert not hasattr(AuditLog, "clear")


def test_audit_tamper_breaks_chain(tmp_path):
    db = tmp_path / "audit.db"
    log = AuditLog(db)
    log.log_event("agent", "READ", "listed inbox (mock)")
    log.log_event("agent", "SEND_REQUESTED", "draft #1 queued")
    log.log_event("human", "APPROVE", "approved #1")
    assert log.verify_chain() == (True, None)
    # Tamper with row 2 directly in SQLite (bypassing the API).
    conn = sqlite3.connect(str(db))
    conn.execute("UPDATE events SET detail='TAMPERED' WHERE id=2")
    conn.commit()
    conn.close()
    ok, bad_row = log.verify_chain()
    assert ok is False
    assert bad_row == 2


# ------------------------------------------------------- (e) permission split
def test_policy_and_requires_approval():
    assert POLICY == {"SEND": "approval",
                      "CALENDAR_CREATE": "approval",
                      "READ": "auto"}
    assert requires_approval("SEND") is True
    assert requires_approval("CALENDAR_CREATE") is True
    assert requires_approval("READ") is False


def test_read_never_enters_queue_send_and_calendar_always_do(queue):
    mode, item_id = queue.request("READ", {"query": "inbox"})
    assert mode == "auto" and item_id is None
    assert queue.pending() == []
    mode, send_id = queue.request("SEND", {"to": "a@example.test"})
    assert mode == "pending" and send_id is not None
    mode, cal_id = queue.request("CALENDAR_CREATE", {"title": "Call"})
    assert mode == "pending" and cal_id is not None
    assert {i["id"] for i in queue.pending()} == {send_id, cal_id}
    assert {i["kind"] for i in queue.pending()} == {"SEND", "CALENDAR_CREATE"}


# ------------------------------------------------------- (f) panel endpoints
@pytest.fixture
def panel_server(tmp_path, queue, audit, killswitch):
    server = serve_panel(queue, audit, killswitch, port=0)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    yield base, queue, audit, killswitch
    server.shutdown()
    server.server_close()


def _get(base, path="/"):
    with urllib.request.urlopen(base + path) as resp:
        return resp.status, resp.read().decode("utf-8")


def _post(base, path):
    req = urllib.request.Request(base + path, data=b"", method="POST")
    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8")


def test_panel_malformed_content_length_returns_400(panel_server):
    """L14: a non-numeric Content-Length gets a 400, not a dead handler."""
    import socket
    base, queue, audit, killswitch = panel_server
    host_port = base.split("://", 1)[1]
    host, port = host_port.rsplit(":", 1)
    with socket.create_connection((host, int(port)), timeout=5) as sock:
        sock.sendall(
            b"POST /approve/1 HTTP/1.1\r\nHost: x\r\n"
            b"Content-Length: abc\r\nContent-Type: application/x-www-form-urlencoded\r\n\r\n")
        sock.settimeout(5)
        data = b""
        try:
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        except socket.timeout:
            pass
    assert data, "panel handler died without responding"
    assert data.split(b"\r\n", 1)[0].startswith(b"HTTP/1.1 400")


def test_panel_execute_approved_endpoint(tmp_path):
    """H1: approving in the panel then POSTing /execute-approved
    actually sends/books the item once."""
    from inbox_agent.agent import execute_approved as _ea
    from inbox_agent.calendar import CalendarOps as _COps
    gmail, calendar, approval, audit, killswitch, data_dir = _real_setup(tmp_path)
    _run_real(gmail, calendar, approval, audit, killswitch, data_dir, "m002")
    assert len(approval.pending()) == 1

    def executor():
        return _ea(approval=approval, audit=audit, killswitch=killswitch,
                   mail_backend=gmail, calendar=calendar, data_dir=data_dir)

    server = serve_panel(approval, audit, killswitch, port=0,
                         executor=executor)
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, body = _get(base)
        assert status == 200
        assert "Execute approved" in body
        item_id = approval.pending()[0]["id"]
        status, _ = _post(base, f"/approve/{item_id}")
        assert status == 200
        assert approval.get(item_id)["status"] == "approved"
        status, _ = _post(base, "/execute-approved")
        assert status == 200
        assert len(gmail.outbox) == 1
        assert approval.get(item_id)["status"] == "executed"
        # Second execute: nothing left to run.
        status, _ = _post(base, "/execute-approved")
        assert status == 200
        assert len(gmail.outbox) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_panel_without_executor_has_no_execute_button(panel_server):
    base, queue, audit, killswitch = panel_server
    status, body = _get(base)
    assert status == 200
    assert "Execute approved" not in body
    status, _ = _post(base, "/execute-approved")
    assert status == 404
    base, queue, audit, killswitch = panel_server
    status, body = _get(base)
    assert status == 200
    assert "Kill Switch" in body
    assert "Pending approvals" in body

    item_id = queue.submit("SEND", {"to": "carol@example.test",
                                    "subject": "panel test"})
    status, body = _get(base)
    assert status == 200
    assert "carol@example.test" in body

    # Approve via POST -> redirects home, state changes.
    status, _ = _post(base, f"/approve/{item_id}")
    assert status == 200  # followed redirect to "/"
    assert queue.get(item_id)["status"] == "approved"

    # Reject via POST.
    item2 = queue.submit("CALENDAR_CREATE", {"title": "Panel call"})
    status, _ = _post(base, f"/reject/{item2}")
    assert status == 200
    assert queue.get(item2)["status"] == "rejected"

    # Kill switch via POST: engage blocks, disengage restores.
    status, _ = _post(base, "/killswitch/engage")
    assert status == 200
    assert killswitch.is_engaged() is True
    status, body = _get(base)
    assert "ENGAGED" in body
    with pytest.raises(KillSwitchEngaged):
        check_or_raise(killswitch)
    status, _ = _post(base, "/killswitch/disengage")
    assert status == 200
    assert killswitch.is_engaged() is False

    # Panel shows today's audit rows (the POSTs logged human actions).
    status, body = _get(base)
    assert status == 200
    assert "APPROVE" in body
    assert audit.verify_chain() == (True, None)
