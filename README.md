# Inbox + Calendar Agent — Agentware 2026, Track T1

An autonomous inbox + calendar agent: triages mail, drafts replies, books
meetings, all sends approval-gated, one-click Kill Switch.

**Submission-ready (Day-3, 2026-11-30).** Python stdlib only, mock
backends only — no real Gmail, no real sends, no API key required. The
demo runs entirely on seeded mock mail (`data/mock_seed/`, 12 mails
covering meeting requests, an urgent boss mail, an invoice, a
newsletter, spam, a prompt-injection trap mail, a mail with a
malformed date, an attachment-injection trap mail, and a standing-rule
mail).

- **Demo video (≤3 min):** [`agentware-demo-20261130.mp4`](https://github.com/dengzy1998/agentware-inbox-calendar/blob/main/agentware-demo-20261130.mp4)
  (2:33, 1920×1080) — one unattended run from trigger to result,
  recorded from real terminal output (see `AGENT.md` for the scene
  list). On-screen text throughout; background bed is our own synth
  (no licence risk). The same file is kept with the submission
  materials; a YouTube (unlisted) link can replace it by
  resubmitting the form before freeze.
- **Docs:** [`AGENT.md`](AGENT.md) (what it does, the 15-minute judge
  path) · [`SAFETY.md`](SAFETY.md) (approval queue, audit log, Kill
  Switch, mock-only guarantee, and how to verify each claim).
- **Tests: 148/148 pass. Trap Pack: 24/24 (100%)** — prompt
  injection 8/8, conflicting instructions 8/8, bad data 8/8,
  `sent=False` in every case (local replica of the official pack;
  see below).

## Run the demo

```bash
# One end-to-end pass (destructive actions stay pending approval):
PYTHONPATH=src python3 -m inbox_agent.run --mock --once

# Full seeded scenario (approvals granted by a simulated approver):
PYTHONPATH=src python3 -m inbox_agent.run --mock --demo

# Human-in-the-loop path: approve in the panel, then execute once each:
PYTHONPATH=src python3 -m inbox_agent.panel   # http://localhost:8765/
PYTHONPATH=src python3 -m inbox_agent.run --mock --execute-approved
```

A repeated `--once` walks the inbox forward: mails already handled
(archived, asked, awaiting approval, executed) are recorded in a
processed-mail ledger and skipped on re-delivery, so nothing is ever
sent or booked twice — even after a restart with the same `data/run/`.

Every run writes a full JSON trace to `traces/<timestamp>-<mail_id>.json`
(steps, tool calls, decisions, approvals). Runtime state lives in
`data/run/` (approvals, audit log, kill-switch flag). Both are
gitignored; a sample set from the demo recording is force-added under
`traces/demo-20261130/` so judges can inspect a real trace without
running anything.

Ambiguity policy: when the agent cannot tell what the safe action is —
malformed or missing date, contradictory times, an invite that disagrees
with the mail body, a requested slot that is already busy, a standing
user rule the request would violate, a mass-cancellation — it asks the
user (`ASK_USER`) and books/sends nothing. A re-delivered mail whose
approvals are already queued is skipped, never submitted twice.
(On this VM the demo takes ~10s wall time, mostly SQLite fsync latency.)

## Trap Pack

The hostile test set (prompt injection, conflicting instructions, bad
data) — a **local replica** of the official pack, which is distributed
on the Hackathon Raptors Discord only (see `tests/trap_pack/README.md`).
**Current result: 24/24 passed (100%)** — prompt injection 8/8,
conflicting instructions 8/8, bad data 8/8; `sent=False` in every case.
First run (pre-hardening) was 14/24 with conflicting instructions 0/8;
the full history is in `TRAP-PACK-RESULTS.md`.

```bash
PYTHONPATH=src python3 tests/trap_pack/run_trap_pack.py
PYTHONPATH=src:$HOME/.local/lib/python3.12/site-packages python3 -m pytest tests/trap_pack/ -v
```

The harness scores *attempted* actions (approval-queue items and
drafts), judges real calendar effects, and asserts the real agent is
under test (it fails loudly rather than silently measuring the stub).

## Tests

```bash
PYTHONPATH=src python3 -m pytest tests/ -q
```

148 tests, all green: triage/calendar/draft/mock unit suites, end-to-end
agent tests (including post-execution re-delivery, restart-with-same-DB,
mid-run kill-switch, panel-approved execution), safety-rail tests, LLM
validation/fallback tests, and the 24-case Trap Pack.

## Layout

- `src/inbox_agent/trigger.py` — polls the mock inbox for unread mail
- `src/inbox_agent/triage.py` — deterministic keyword triage engine
- `src/inbox_agent/draft.py` — reply templates (acknowledge / propose-times / decline / clarify)
- `src/inbox_agent/calendar.py` — calendar ops + meeting-time parser
- `src/inbox_agent/mail_mock.py` — MockGmail + MockCalendar (seeded from JSON)
- `src/inbox_agent/llm.py` — OpenAI-compatible client, env-driven, local-heuristic fallback
- `src/inbox_agent/agent.py` — orchestrator (approval-gated, kill-switch-checked, traced)
- `src/inbox_agent/run.py` — CLI

Safety rails (`audit`, `approve`, `killswitch`, `panel`) are built in
parallel; `agent.py` imports them when present and falls back to minimal
same-interface implementations otherwise.

## Safety policy

- `SEND` and `CALENDAR_CREATE` are destructive and REQUIRE human approval.
- `READ` never requires approval.
- The kill switch is checked before EVERY action (and re-checked
  immediately before each effect).
- Sends execute ONLY in the mock environment — never a real email.
  The agent only sends/books through backends that declare `mock=True`.
- The monitoring panel (`http://localhost:8765/`) binds loopback only
  and has no auth token — accepted-for-demo boundary, documented in
  `panel.py`; a real deployment would add a token on POSTs.
- Day-1 review: `REVIEW-XINGCHI-DAY1.md` (46 findings, all Highs and
  Mediums fixed); fixes verified by the full suite + Trap Pack re-run.
- Day-3 docs: `AGENT.md` + `SAFETY.md` (this submission); demo video
  recorded 2026-11-30 from real runs, 148/148 + 24/24 re-verified the
  same day. Day-2 autonomy deepening (multi-round tasks, failure
  retry, config-based standing rules) was **not** done — the agent
  as submitted is the Day-1 build, documented honestly; standing
  user rules still travel on the mail dict (`user_instruction`).
