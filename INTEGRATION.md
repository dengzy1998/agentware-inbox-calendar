# INTEGRATION.md — wiring safety into `agent.py`

**Owner:** safety-rails subagent. **Do not edit `agent.py` by hand for this
— paste the snippet below into it.** All modules are stdlib-only, mock-only
(never real Gmail, never a real email to a real person).

## Files

| Module | What it is |
|---|---|
| `src/inbox_agent/audit.py` | `AuditLog` — append-only, hash-chained SQLite audit log |
| `src/inbox_agent/killswitch.py` | `KillSwitch`, `check_or_raise`, `KillSwitchEngaged` — file flag |
| `src/inbox_agent/approve.py` | `ApprovalQueue`, `POLICY`, `requires_approval` — human approval |
| `src/inbox_agent/panel.py` | `serve_panel(...)` — stdlib `http.server` monitoring panel |
| `tests/test_safety.py` | pytest suite for all of the above |

## Paste this into `agent.py` (33 lines, copy-paste ready)

```python
from inbox_agent.approve import ApprovalQueue, requires_approval
from inbox_agent.audit import AuditLog
from inbox_agent.killswitch import KillSwitch, check_or_raise

queue = ApprovalQueue("data/run/approvals.db")
audit = AuditLog("data/run/audit.db")
killswitch = KillSwitch("data/run/killswitch.flag")

def run_once(mail, llm, calendar):
    check_or_raise(killswitch)  # halt everything if engaged
    audit.log_event("agent", "RUN_START", "run_once started")
    emails = mail.list_inbox()  # READ: auto, never queued
    audit.log_event("agent", "READ", f"listed {len(emails)} emails (mock)")
    for email in emails:
        check_or_raise(killswitch)  # re-check before EVERY action
        action = triage(email, llm)  # {"kind": ..., "payload": ...}
        kind, payload = action["kind"], action["payload"]
        if requires_approval(kind):  # SEND / CALENDAR_CREATE only
            item_id = queue.submit(kind, payload)
            audit.log_event("agent", "APPROVAL_REQUESTED",
                            f"{kind} #{item_id} queued")
            continue  # NEVER execute here — human approves in the panel
        execute(action)  # READ-only path; no side effects
    audit.log_event("agent", "RUN_END", "run_once finished")

def execute_approved(mail, calendar):
    """Run items a human approved in the panel — once each, then done."""
    check_or_raise(killswitch)
    for item in queue.list_all():
        if item["status"] != "approved":
            continue
        execute(item)  # the real (mock) send / calendar create
        queue.mark_executed(item["id"])
        audit.log_event("agent", "EXECUTED",
                        f"{item['kind']} #{item['id']} executed")
```

## Rules the snippet enforces

1. **Kill switch first, every time** — `check_or_raise(killswitch)` runs
   before `run_once` and before each email's action, including reads.
   While `data/run/killswitch.flag` contains `ENGAGED`, nothing runs.
2. **Destructive actions never self-execute** — `SEND` /
   `CALENDAR_CREATE` are submitted to the queue and `continue`d past.
   Execution happens only in `execute_approved`, only for
   `status == "approved"`, and `mark_executed` makes re-runs impossible.
3. **Everything is audited** — every run, read, approval request and
   execution is one hash-chained row in `data/run/audit.db`
   (`verify_chain()` detects any later tampering).
4. **READ never waits** — `requires_approval("READ")` is `False`, so
   inbox reads flow straight through.

## Monitoring panel

```bash
cd ~/workspace/agentware-inbox-calendar
python -m inbox_agent.panel   # serves http://localhost:8765/
```

The panel shows the pending approval queue (Approve/Reject), today's
audit rows with chain status, and the Kill Switch section
(Engage/Disengage). It shares the same `data/run/` files as `agent.py`,
so approvals made in the browser are visible to the next agent run.
