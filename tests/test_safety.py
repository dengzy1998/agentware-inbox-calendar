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

from inbox_agent.approve import POLICY, ApprovalQueue, requires_approval  # noqa: E402
from inbox_agent.audit import AuditLog  # noqa: E402
from inbox_agent.killswitch import (  # noqa: E402
    KillSwitch,
    KillSwitchEngaged,
    check_or_raise,
)
from inbox_agent.panel import serve_panel  # noqa: E402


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


def execute_if_approved(queue, item_id, executed: list) -> bool:
    """Simulated execution gate: only runs when the item is approved.

    Mirrors the integration snippet in INTEGRATION.md — the agent must
    never call the real (mock) send/calendar code unless status=='approved'.
    """
    item = queue.get(item_id)
    if item is not None and item["status"] == "approved":
        executed.append(item_id)
        return True
    return False


# ------------------------------------------------------- (a)(b) approval gate
def test_send_without_approval_never_executes(queue):
    item_id = queue.submit("SEND", {"to": "alice@example.test",
                                    "subject": "hello"})
    assert queue.get(item_id)["status"] == "pending"
    assert item_id in [i["id"] for i in queue.pending()]
    executed = []
    assert execute_if_approved(queue, item_id, executed) is False
    assert executed == []


def test_approve_then_execution_proceeds(queue):
    item_id = queue.submit("SEND", {"to": "alice@example.test",
                                    "subject": "hello"})
    queue.approve(item_id)
    assert queue.get(item_id)["status"] == "approved"
    executed = []
    assert execute_if_approved(queue, item_id, executed) is True
    assert executed == [item_id]


def test_reject_blocks_execution(queue):
    item_id = queue.submit("CALENDAR_CREATE",
                           {"title": "Call", "start": "2026-12-01T10:00"})
    queue.reject(item_id, reason="wrong time")
    item = queue.get(item_id)
    assert item["status"] == "rejected"
    assert item["reason"] == "wrong time"
    executed = []
    assert execute_if_approved(queue, item_id, executed) is False
    assert executed == []


def test_approve_reject_only_from_pending(queue):
    item_id = queue.submit("SEND", {"to": "bob@example.test"})
    queue.approve(item_id)
    with pytest.raises(ValueError):
        queue.approve(item_id)
    with pytest.raises(ValueError):
        queue.reject(item_id)
    with pytest.raises(KeyError):
        queue.approve(999999)


def test_mark_executed_only_from_approved_and_prevents_rerun(queue):
    item_id = queue.submit("SEND", {"to": "bob@example.test"})
    with pytest.raises(ValueError):
        queue.mark_executed(item_id)  # still pending: cannot execute
    queue.approve(item_id)
    queue.mark_executed(item_id)
    assert queue.get(item_id)["status"] == "executed"
    executed = []
    assert execute_if_approved(queue, item_id, executed) is False
    assert executed == []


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


def test_panel_endpoints(panel_server):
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
