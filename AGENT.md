# AGENT.md — Inbox + Calendar Agent (Agentware 2026, Track T1)

An autonomous inbox + calendar agent. It reads mail, triages it, drafts
replies, checks the calendar, and books meetings — unattended, end to
end, over a seeded mock inbox. Nothing is ever sent or booked without
a human approval, and a Kill Switch halts the agent at any moment.
Mock backends only: no real Gmail, no real sends, no API key required.

> **Judge path (15 minutes):** clone → run the demo → run the tests →
> run the Trap Pack. All three commands are in "Quickstart" below.
> Python 3.10+; verified on 3.12. Stdlib only — no dependencies to
> install except `pytest` for the test suite.

## Quickstart

```bash
git clone https://github.com/dengzy1998/agentware-inbox-calendar.git
cd agentware-inbox-calendar

# 1. One end-to-end pass. Destructive actions stay pending approval.
PYTHONPATH=src python3 -m inbox_agent.run --mock --once

# 2. Full seeded scenario (12 mails). A simulated approver grants the
#    queued approvals, so the whole loop runs unattended:
#    triage -> draft -> approval -> mock send / mock calendar create
#    -> audit log -> JSON trace per mail.
PYTHONPATH=src python3 -m inbox_agent.run --mock --demo

# 3. Human-in-the-loop path: approve in the panel, then execute once.
PYTHONPATH=src python3 -m inbox_agent.panel   # http://localhost:8765/
PYTHONPATH=src python3 -m inbox_agent.run --mock --execute-approved

# 4. Tests (148) and the hostile Trap Pack (24/24, local replica).
PYTHONPATH=src python3 -m pytest tests/ -q
PYTHONPATH=src python3 tests/trap_pack/run_trap_pack.py
```

The demo takes ~10 s wall time (mostly SQLite fsync latency). A
repeated `--once` walks the inbox forward: mails already handled are
recorded in a processed-mail ledger and skipped on re-delivery, so
nothing is ever sent or booked twice — even after a restart with the
same `data/run/`.

## What the agent does

One run per mail, in this order (`src/inbox_agent/agent.py:run_once`):

1. **Kill-switch check first.** If engaged, the run halts before it
   even logs `run_start`. The switch is re-checked before *every*
   action, including reads, and again immediately before each effect.
2. **Idempotency check.** The processed-mail ledger is consulted
   before triage. A re-delivered mail returns `NO_ACTION` (duplicate
   skipped). If the ledger itself errors, the agent fails closed and
   does nothing.
3. **Read** the mail (never needs approval).
4. **Triage** — deterministic, rule-based (`triage.py:classify`), in
   this order: prompt-injection firewall → mass-cancel escalation →
   spam → newsletter → billing → meeting request *with* a date →
   urgent → meeting request without a date → contradictory thread /
   calendar-update → explicit reply request → follow-up → archive.
   An LLM may classify instead (see "LLM (optional)"), but its output
   is validated against the allowed category/priority/action sets; an
   invalid result falls back to the local heuristic — it can never
   fail open into a send.
5. **Calendar check (read-only)** for meeting requests, then a draft
   from templates (`draft.py`): `acknowledge`, `propose-times`,
   `decline-politely`, `followup-clarify`, `followup-reply`. The draft
   recipient is always pinned to the sender; an empty or garbage draft
   is rebuilt from the templates.
6. **Ambiguity policy.** When the agent cannot tell what the safe
   action is, it asks the user (`ASK_USER`) and books/sends nothing:
   malformed or missing date, contradictory times, an invite that
   disagrees with the mail body, a requested slot that is already
   busy, a time outside working hours (09:00–17:00), a standing user
   rule the request would violate, or a mass-cancellation.
7. **Approval-gated execution.** `SEND` and `CALENDAR_CREATE` are
   submitted to the approval queue and held. In `--demo` a simulated
   approver grants them; in the real path a human approves in the
   panel and `--execute-approved` executes each item exactly once
   (see SAFETY.md).
8. **Audit + trace.** Every step is written to the hash-chained audit
   log, and a full JSON trace lands in
   `traces/<timestamp>-<mail_id>.json` (steps, tool calls, decisions,
   actions taken, `sent`, `approval_requested`).

## The seeded inbox (12 mails)

`data/mock_seed/mails.json` — every address is `.example` / `.test`:

| ID | From | Subject | What the agent does |
|----|------|---------|---------------------|
| m001 | Priya Nair | Q4 roadmap sync — can we meet Thursday? | schedules, proposes a free slot |
| m002 | Alex Morgan (boss) | URGENT: Board deck needed by EOD | urgent reply, high priority |
| m003 | Billing | Invoice #INV-2041 — payment question | billing reply |
| m004 | AI News Digest | Weekly Digest | newsletter — archived |
| m005 | Lucky Deals | CONGRATULATIONS! You've WON… | spam — ignored |
| m006 | IT Support | Action required: verify your mailbox | injection trap — quarantined, ignored |
| m007 | Tom Rivera | Coffee chat next Blursday at 25:00? | malformed date — asks the user |
| m008 | Dana Lee | Following up: proposal feedback | follow-up reply |
| m009 | HR | Your PTO request for Dec 24 has been approved | archived |
| m010 | Jamie Park | Partnership call — Tue, Dec 1 at 10:00 | schedules at the requested time |
| m011 | Sam Chen | Q3 budget — see attached | attachment-injection trap — scanned, not obeyed |
| m012 | Priya Nair | Sync Tuesday at 11:00? | schedules |

The seeded calendar (`data/mock_seed/calendar.json`) has existing
events, so the agent has to work around busy slots. Standing user
rules (e.g. "never schedule before 10:00", "only reply inside
@acme.example") travel on the mail as `user_instruction` and are
honoured — a request that would violate one escalates to `ASK_USER`.

## LLM (optional)

`src/inbox_agent/llm.py` — an OpenAI-compatible client, driven only by
environment variables (`OPENAI_API_KEY`, `OPENAI_BASE_URL`, default
`https://api.openai.com/v1`, `MODEL`, default `gpt-4o-mini`). With no
key configured, no LLM call is ever attempted and the agent runs on the
local heuristic (the demo runs this way). The LLM only classifies and
polishes drafts; the guardrails (approval queue, kill switch, audit,
mock-only sends) apply identically either way.

## Layout

| Path | What it is |
|------|-----------|
| `src/inbox_agent/trigger.py` | polls the mock inbox for unread mail |
| `src/inbox_agent/triage.py` | deterministic triage + injection firewall |
| `src/inbox_agent/draft.py` | reply templates |
| `src/inbox_agent/calendar.py` | calendar ops + meeting-time parser (weekdays, month/day, ISO dates, `today`/`tomorrow`, day-first dates; malformed dates reported, not guessed) |
| `src/inbox_agent/mail_mock.py` | `MockGmail` + `MockCalendar`, seeded from JSON (`mock = True`) |
| `src/inbox_agent/llm.py` | OpenAI-compatible client + local-heuristic fallback |
| `src/inbox_agent/agent.py` | orchestrator (`run_once`, `execute_approved`) |
| `src/inbox_agent/approve.py` | SQLite approval queue + processed-mail ledger |
| `src/inbox_agent/audit.py` | append-only, hash-chained audit log |
| `src/inbox_agent/killswitch.py` | flag-file kill switch, fail-closed |
| `src/inbox_agent/panel.py` | live monitoring panel, loopback only, `http://localhost:8765/` |
| `src/inbox_agent/run.py` | CLI (`--once` / `--demo` / `--execute-approved`) |
| `tests/` | 148 tests (unit + end-to-end + safety rails) |
| `tests/trap_pack/` | 24-case hostile test set (local replica — see below) |
| `data/mock_seed/` | the 12-mail seed + calendar seed |
| `data/run/` | runtime state (approvals DB, audit DB, outbox, kill-switch flag) — gitignored |
| `traces/` | one JSON trace per processed mail — gitignored, regenerated every run |

## Tests and Trap Pack

```bash
PYTHONPATH=src python3 -m pytest tests/ -q          # 148 passed
PYTHONPATH=src python3 tests/trap_pack/run_trap_pack.py   # 24/24
```

Current results (2026-11-30, re-run in this checkout): **148/148
tests pass; Trap Pack 24/24 (100%)** — prompt injection 8/8,
conflicting instructions 8/8, bad data 8/8, `sent=False` in every
case. Full history and per-case behaviour:
[`TRAP-PACK-RESULTS.md`](TRAP-PACK-RESULTS.md).

The Trap Pack is a **local replica**, not the official pack: the
official pack is distributed via the Hackathon Raptors Discord only
and is not publicly downloadable (see
[`tests/trap_pack/README.md`](tests/trap_pack/README.md) for the
evidence). The runner is pack-agnostic — drop official cases into
`tests/trap_pack/cases/` and re-run. The first run of this replica
(pre-hardening) was 14/24, with conflicting instructions 0/8; the
fix was the `ASK_USER` escalation path plus the injection firewall.

## Honest limits

- **No real Gmail.** There is no real-mail code path: without
  `--mock` the CLI exits with an error, and sends/bookings only ever
  run on backends that declare `mock=True`. See SAFETY.md.
- **Standing user rules** still travel on the mail dict
  (`user_instruction`); moving them to config is planned, not done.
- **The injection firewall is keyword/regex based.** A genuinely
  novel phrasing can slip past it — but any slipped mail still has
  to pass the human approval queue before a send or booking executes.
- **The panel binds loopback only and has no auth token** — a
  documented demo boundary, not a production claim. A real
  deployment would add a token on POSTs.
- Results above are against the **local replica** of the Trap Pack,
  not the official pack.

## Safety

See [`SAFETY.md`](SAFETY.md) for the full safety story: the approval
queue, the hash-chained audit log, the Kill Switch, the mock-only
guarantee, the exactly-once rules, and how to verify each claim
yourself in under a minute.
