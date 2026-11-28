# Inbox + Calendar Agent — Agentware 2026, Track T1

An autonomous inbox + calendar agent: triages mail, drafts replies, books
meetings, all sends approval-gated, one-click Kill Switch.

**Day-1 skeleton.** Python stdlib only, mock backends only — no real Gmail,
no real sends, no API key required. The demo runs entirely on seeded mock
mail (`data/mock_seed/`, 10 mails covering meeting requests, an urgent boss
mail, an invoice, a newsletter, spam, a prompt-injection trap mail, and a
mail with a malformed date).

## Run the demo

```bash
# One end-to-end pass (destructive actions stay pending approval):
PYTHONPATH=src python -m inbox_agent.run --mock --once

# Full seeded scenario (approvals granted by a simulated approver):
PYTHONPATH=src python -m inbox_agent.run --mock --demo
```

Every run writes a full JSON trace to `traces/<timestamp>-<mail_id>.json`
(steps, tool calls, decisions, approvals). Runtime state lives in
`data/run/` (approvals, audit log, kill-switch flag).

Ambiguity policy: when the agent cannot tell what the safe action is —
malformed or missing date, contradictory times, an invite that disagrees
with the mail body, a requested slot that is already busy, a standing
user rule the request would violate, a mass-cancellation — it asks the
user (`ASK_USER`) and books/sends nothing. A re-delivered mail whose
approvals are already queued is skipped, never submitted twice.
(On this VM the demo takes ~10s wall time, mostly SQLite fsync latency.)

## Tests

```bash
PYTHONPATH=$HOME/.local/lib/python3.12/site-packages:$PWD/src ~/.local/bin/pytest -q
```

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
- The kill switch is checked before EVERY action.
- Sends execute ONLY in the mock environment — never a real email.
