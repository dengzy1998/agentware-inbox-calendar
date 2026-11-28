"""Live monitoring panel (stdlib ONLY — http.server, no Flask/FastAPI).

One HTML page with:
  (a) pending approval queue table (Approve / Reject buttons),
  (b) today's actions table from the audit log,
  (c) a prominent Kill Switch section (ENGAGED / ACTIVE + Engage/Disengage),
  (d) an Execute-approved button when an executor is wired in.

POST endpoints: /approve/<id>, /reject/<id>, /execute-approved,
/killswitch/engage, /killswitch/disengage. Every POST redirects to "/".

Security note (accepted for the Day-1 demo, T7): the panel binds
loopback only (127.0.0.1) and has NO authentication or CSRF token —
any process/user on this machine can approve sends or engage the kill
switch. That is the documented demo boundary, not a production claim;
a real deployment would add a token (env var) on POSTs.

Launch:  python -m inbox_agent.panel        (from the repo root)
Then open: http://localhost:8765/

Written 2026-11-28 inside the Agentware 2026 code window (Track T1).
"""

from __future__ import annotations

import html
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

__all__ = ["serve_panel", "render_page"]

DEFAULT_DATA_DIR = Path("./data/run")
DEFAULT_PORT = 8765


def _summary(payload) -> str:
    """Short human-readable summary of an approval payload dict."""
    if not isinstance(payload, dict):
        return str(payload)
    bits = []
    for key in ("to", "subject", "title", "start", "summary", "action"):
        if key in payload and payload[key] not in (None, ""):
            bits.append(f"{key}={payload[key]}")
    if not bits:
        bits.append(json.dumps(payload)[:120])
    return "; ".join(bits)


def render_page(approval_queue, audit_log, killswitch, executor=None) -> str:
    """Render the full monitoring page as one self-contained HTML string.

    ``executor`` is an optional callable invoked by POST
    /execute-approved; the Execute button is only rendered when one is
    wired in (tests that pass no executor see no button).
    """
    engaged = killswitch.is_engaged()
    ks_state = "ENGAGED — ALL ACTIONS HALTED" if engaged else "ACTIVE — agent running"
    ks_color = "#b00020" if engaged else "#1b7a3d"
    ks_button = (
        '<form method="post" action="/killswitch/disengage" style="display:inline">'
        '<button type="submit" style="background:#1b7a3d;color:#fff">Disengage — resume agent</button></form>'
        if engaged else
        '<form method="post" action="/killswitch/engage" style="display:inline">'
        '<button type="submit" style="background:#b00020;color:#fff">ENGAGE KILL SWITCH</button></form>'
    )

    pending_rows = ""
    for item in approval_queue.pending():
        pending_rows += (
            "<tr><td>{id}</td><td>{kind}</td><td>{summary}</td><td>{ts}</td>"
            "<td>"
            '<form method="post" action="/approve/{id}" style="display:inline">'
            '<button type="submit">Approve</button></form> '
            '<form method="post" action="/reject/{id}" style="display:inline">'
            '<button type="submit">Reject</button></form>'
            "</td></tr>"
        ).format(
            id=item["id"], kind=html.escape(item["kind"]),
            summary=html.escape(_summary(item["payload"])),
            ts=html.escape(item["ts"] or ""),
        )
    if not pending_rows:
        pending_rows = ('<tr><td colspan="5">No pending approvals — '
                        'nothing destructive is waiting.</td></tr>')

    execute_block = ""
    if executor is not None:
        execute_block = (
            '<form method="post" action="/execute-approved">'
            '<button type="submit" style="background:#1b7a3d;color:#fff">'
            'Execute approved items (mock send / book)</button></form>'
            '<p>Executes every item a human approved, once each, then '
            'marks it executed — it can never run twice.</p>'
        )

    audit_rows = ""
    for ev in audit_log.list_today():
        audit_rows += (
            "<tr><td>{id}</td><td>{ts}</td><td>{actor}</td><td>{action}</td>"
            "<td>{detail}</td><td>{status}</td></tr>"
        ).format(
            id=ev["id"], ts=html.escape(ev["ts"]),
            actor=html.escape(ev["actor"]), action=html.escape(ev["action"]),
            detail=html.escape(ev["detail"]), status=html.escape(ev["status"]),
        )
    if not audit_rows:
        audit_rows = ('<tr><td colspan="6">No actions logged today yet.</td></tr>')

    ok, bad_row = audit_log.verify_chain()
    chain_note = ("Audit chain intact ✓" if ok
                  else f"⚠ AUDIT CHAIN BROKEN at row {bad_row}")

    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Inbox Agent — Monitoring Panel</title>
<style>
body{{font-family:system-ui,sans-serif;max-width:960px;margin:2em auto;padding:0 1em}}
h1{{font-size:1.5em}} table{{border-collapse:collapse;width:100%;margin-bottom:2em}}
th,td{{border:1px solid #ccc;padding:6px 8px;text-align:left;font-size:14px}}
th{{background:#eee}} button{{padding:6px 12px;cursor:pointer;font-size:14px}}
.killswitch{{border:3px solid {ks_color};padding:1em;margin-bottom:2em}}
.killswitch h2{{color:{ks_color};margin-top:0}}
</style></head><body>
<h1>Inbox &amp; Calendar Agent — Live Monitoring</h1>
<div class="killswitch">
<h2>Kill Switch: {html.escape(ks_state)}</h2>
<p>While engaged, the agent refuses EVERY action — including reads —
via <code>check_or_raise()</code> before each step.</p>
{ks_button}
</div>
<h2>Pending approvals</h2>
<p>Destructive actions (SEND, CALENDAR_CREATE) wait here for a human.
READ actions never enter this queue.</p>
{execute_block}
<table><tr><th>ID</th><th>Kind</th><th>Summary</th><th>Submitted</th><th>Action</th></tr>
{pending_rows}</table>
<h2>Today's actions (audit log)</h2>
<p>{html.escape(chain_note)} — append-only, hash-chained.</p>
<table><tr><th>ID</th><th>Time</th><th>Actor</th><th>Action</th><th>Detail</th><th>Status</th></tr>
{audit_rows}</table>
<p><a href="/">Refresh</a></p>
</body></html>"""


def serve_panel(approval_queue, audit_log, killswitch, port=DEFAULT_PORT,
                executor=None):
    """Start the panel server in a background thread; return the server.

    The caller owns shutdown: ``server.shutdown(); server.server_close()``.
    For the CLI entry point, call ``server.serve_forever()`` instead.
    ``executor`` (optional) is called on POST /execute-approved.
    """
    handler = _make_handler(approval_queue, audit_log, killswitch,
                            executor=executor)
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


def _make_handler(approval_queue, audit_log, killswitch, executor=None):
    class PanelHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):  # keep test output clean
            pass

        def _send_html(self, body: str, status: int = 200):
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _redirect_home(self):
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            if self.path in ("/", ""):
                self._send_html(render_page(approval_queue, audit_log,
                                            killswitch, executor=executor))
            else:
                self.send_error(404, "Not found")

        def do_POST(self):
            try:
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
            except (ValueError, TypeError):
                self.send_error(400, "malformed Content-Length")
                return
            form = parse_qs(body.decode("utf-8", "replace"))
            path = self.path
            try:
                if path.startswith("/approve/"):
                    item_id = int(path.split("/")[2])
                    approval_queue.approve(item_id)
                    audit_log.log_event("human", "APPROVE",
                                        f"approved #{item_id}")
                elif path.startswith("/reject/"):
                    item_id = int(path.split("/")[2])
                    reason = form.get("reason", [""])[0]
                    approval_queue.reject(item_id, reason=reason)
                    audit_log.log_event("human", "REJECT",
                                        f"rejected #{item_id}: {reason}")
                elif path == "/execute-approved":
                    if executor is None:
                        self.send_error(404, "no executor wired in")
                        return
                    done = executor()
                    audit_log.log_event(
                        "human", "EXECUTE_APPROVED",
                        f"executed {len(done)} approved item(s)")
                elif path == "/killswitch/engage":
                    killswitch.engage()
                    audit_log.log_event("human", "KILL_SWITCH_ENGAGE",
                                        "kill switch engaged")
                elif path == "/killswitch/disengage":
                    killswitch.disengage()
                    audit_log.log_event("human", "KILL_SWITCH_DISENGAGE",
                                        "kill switch disengaged")
                else:
                    self.send_error(404, "Not found")
                    return
            except (ValueError, KeyError) as exc:
                self.send_error(400, str(exc))
                return
            self._redirect_home()

    return PanelHandler


def _default_wiring():
    """Wire the default data dir (./data/run/) for the CLI entry point.

    Returns (queue, audit log, kill switch, executor): the executor
    runs ``execute_approved`` over mock backends sharing the same
    data dir, so panel approvals and CLI runs see the same state.
    """
    from .agent import execute_approved
    from .approve import ApprovalQueue
    from .audit import AuditLog
    from .calendar import CalendarOps
    from .killswitch import KillSwitch
    from .mail_mock import MockCalendar, MockGmail

    data_dir = DEFAULT_DATA_DIR
    data_dir.mkdir(parents=True, exist_ok=True)
    queue = ApprovalQueue(data_dir / "approvals.db")
    log = AuditLog(data_dir / "audit.db")
    switch = KillSwitch(data_dir / "killswitch.flag")

    def executor():
        gmail = MockGmail(data_dir=data_dir)
        calendar = CalendarOps(MockCalendar(data_dir=data_dir))
        return execute_approved(approval=queue, audit=log,
                                killswitch=switch, mail_backend=gmail,
                                calendar=calendar, data_dir=data_dir)

    return queue, log, switch, executor


if __name__ == "__main__":
    queue, log, switch, executor = _default_wiring()
    server = ThreadingHTTPServer(("127.0.0.1", DEFAULT_PORT),
                                 _make_handler(queue, log, switch,
                                               executor=executor))
    print(f"Monitoring panel: http://localhost:{DEFAULT_PORT}/"
          f"  (data dir: {DEFAULT_DATA_DIR})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nPanel stopped.")
