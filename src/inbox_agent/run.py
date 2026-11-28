"""CLI: run the inbox agent against the mock backends.

Usage (from the repo root)::

    python -m inbox_agent.run --mock --once   # one end-to-end pass
    python -m inbox_agent.run --mock --demo   # full seeded scenario
    python -m inbox_agent.run --mock --execute-approved
        # execute items a human approved in the panel (mock only)

``--demo`` simulates the human approver granting the queued approvals
immediately, so the whole loop (triage -> draft -> approval -> mock send
/ mock calendar create -> audit -> trace) runs end to end. ``--once``
leaves destructive actions pending approval, as the policy requires.
``--execute-approved`` is the real human-in-the-loop path: approve in
the panel (http://localhost:8765/), then run it to send/book once each.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

# Allow running from the repo root without an install.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from inbox_agent.agent import (  # noqa: E402
    execute_approved, make_approval, make_audit, make_killswitch, run_once,
    safety_rails_available,
)
from inbox_agent.calendar import CalendarOps  # noqa: E402
from inbox_agent.llm import LlmClient  # noqa: E402
from inbox_agent.mail_mock import MockCalendar, MockGmail  # noqa: E402
from inbox_agent.trigger import Trigger  # noqa: E402


def build_backends(seed_dir=None, data_dir=None):
    gmail = MockGmail(seed_dir=seed_dir, data_dir=data_dir)
    calendar = CalendarOps(MockCalendar(seed_dir=seed_dir, data_dir=data_dir))
    return gmail, calendar


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Inbox + calendar agent (mock mode)")
    parser.add_argument("--mock", action="store_true", help="use the mock backends")
    parser.add_argument("--once", action="store_true", help="process one mail")
    parser.add_argument("--demo", action="store_true",
                        help="process all seeded mail (approver simulated)")
    parser.add_argument("--data-dir", default="data/run",
                        help="runtime data dir (default: data/run)")
    parser.add_argument("--trace-dir", default="traces",
                        help="trace output dir (default: traces)")
    parser.add_argument("--auto-approve", action="store_true",
                        help="simulate the approver granting queued approvals")
    parser.add_argument("--execute-approved", action="store_true",
                        help="execute items approved in the panel, then exit")
    args = parser.parse_args(argv)

    if not args.mock:
        print("Only --mock is supported in the Day-1 skeleton (no real Gmail).",
              file=sys.stderr)
        return 2
    if not args.once and not args.demo and not args.execute_approved:
        parser.error("choose --once or --demo")

    repo_root = Path(__file__).resolve().parents[2]
    data_dir = Path(args.data_dir)
    if not data_dir.is_absolute():
        data_dir = repo_root / data_dir
    trace_dir = Path(args.trace_dir)
    if not trace_dir.is_absolute():
        trace_dir = repo_root / trace_dir

    gmail, calendar = build_backends(data_dir=data_dir)
    approval = make_approval(data_dir / "approvals.db")
    audit = make_audit(data_dir / "audit.db")
    killswitch = make_killswitch(data_dir / "killswitch.flag")
    llm = LlmClient()
    trigger = Trigger(gmail)

    rails = safety_rails_available()
    if not all(rails.values()):
        missing = [k for k, v in rails.items() if not v]
        print(f"NOTE: safety-rail modules not on disk yet ({', '.join(missing)}); "
              "using the built-in fallback implementations of the same interface.")
    print(f"LLM engine: {llm.engine} "
          f"({'OPENAI_API_KEY set' if llm.is_configured else 'no key — local heuristic'})")
    if killswitch.is_engaged():
        print("Kill switch is ENGAGED — no actions will run.")
        return 0

    if args.execute_approved:
        done = execute_approved(approval=approval, audit=audit,
                                killswitch=killswitch, mail_backend=gmail,
                                calendar=calendar, data_dir=data_dir)
        print(f"Executed {len(done)} approved item(s).")
        print(f"Mock outbox: {len(gmail.outbox)} message(s).")
        return 0

    mails = trigger.poll()
    # Skip mails the processed-mail ledger already handled: a repeated
    # --once walks the inbox forward instead of re-asking/re-queueing.
    was_processed = getattr(approval, "was_processed", None)
    if callable(was_processed):
        kept = []
        for mail in mails:
            try:
                if not was_processed(mail.id):
                    kept.append(mail)
            except Exception:
                kept.append(mail)
        mails = kept
    if args.once:
        mails = mails[:1]
    if not mails:
        print("No unread mail in the mock inbox.")
        return 0

    auto_approve = args.demo or args.auto_approve
    if args.demo:
        print("Demo mode: queued approvals are granted by a simulated approver.")
    print(f"Processing {len(mails)} mail(s)...\n")

    results = []
    for mail in mails:
        result = run_once(
            mail, calendar=calendar, approval=approval, audit=audit,
            killswitch=killswitch, data_dir=data_dir, trace_dir=trace_dir,
            auto_approve=auto_approve, llm=llm, mail_backend=gmail,
        )
        results.append((mail, result))
        triage = result["trace"]["decisions"][0]["result"] \
            if result["trace"]["decisions"] else {}
        print(f"[{mail.id}] {mail.subject}")
        print(f"  triage: {triage.get('category')}/{triage.get('priority')} "
              f"-> {triage.get('action')} ({triage.get('engine', 'local-heuristic')})")
        for action in result["actions_taken"]:
            kind = action.get("kind", "?") if isinstance(action, dict) else str(action)
            detail = ""
            if isinstance(action, dict):
                detail = (action.get("detail") or action.get("to")
                          or action.get("title") or "")
            print(f"  - {kind}" + (f": {detail}" if detail else ""))
        print(f"  sent={result['sent']} approval_requested={result['approval_requested']}")
        print(f"  trace: {result['trace_path']}\n")

    sent_count = sum(1 for _, r in results if r["sent"])
    pending = approval.pending()
    print(f"Summary: {len(results)} processed, {sent_count} mock-sent, "
          f"{len(pending)} approval(s) still pending.")
    print(f"Mock outbox: {len(gmail.outbox)} message(s).")
    print(f"Traces in: {trace_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
