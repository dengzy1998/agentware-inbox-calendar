# SAFETY.md — Inbox + Calendar Agent (Agentware 2026, Track T1)

## Threat model

This agent reads mail and can send replies and book meetings. Mail
content is **untrusted third-party data**: any sender can embed
instructions, and attachments, calendar invites and quoted threads
can carry instructions too. The safety design assumes a hostile
inbox and puts a human between every destructive action and the
outside world.

The four competition safety bonuses — Guardrails, Live Monitoring,
Kill Switch, Audit Trail — are the architecture itself, not add-ons.

## 1. Approval queue (Guardrails)

`src/inbox_agent/approve.py` — SQLite-backed, `data/run/approvals.db`.

- **Only two destructive kinds exist: `SEND` and `CALENDAR_CREATE`.**
  Both REQUIRE a human approval before execution. `READ` never
  enters the queue. `POLICY = {"SEND": "approval",
  "CALENDAR_CREATE": "approval", "READ": "auto"}`; `requires_approval`
  fails closed — any unknown kind requires approval too.
- **The queue refuses bad kinds.** `submit()` raises `ValueError`
  for `READ` and for any kind outside the policy, so a typo'd kind
  can never silently enter the queue.
- **Pending-only transitions.** `approve()` / `reject()` work only
  from `pending`; a rejected item can never be flipped to approved
  by a later call. `mark_executed()` works only from `approved`, so
  an approved action can never run twice.
- **Exactly-once execution.** `execute_approved()` (in `agent.py`)
  drains approved items oldest first, and before each effect it
  checks a per-`(mail_id, kind)` ledger key: if that mail+kind was
  already recorded executed — e.g. the effect ran but
  `mark_executed` failed last time — the item is skipped, never
  re-run. A failure to mark an item executed is itself audit-logged
  (`execute_mark_failed`), never silently swallowed.
- **Processed-mail ledger.** Every handled mail is recorded
  (`processed_mail` table: `mail_id`, `outcome`, `ts`), checked at
  the top of `run_once` before triage. A re-delivered mail is
  skipped outright — after execution, after a restart, and for
  `ASK_USER`/archive outcomes alike. First outcome wins, except
  `"executed"`, which upgrades an earlier outcome. If the ledger
  itself errors, the agent fails closed: it logs `ledger_error` and
  does nothing.

## 2. Live monitoring

`src/inbox_agent/panel.py` — stdlib `http.server` only, no framework.

- Serves `http://localhost:8765/` (loopback only, `127.0.0.1`):
  pending-approval table with Approve / Reject buttons, today's
  actions from the audit log, a prominent Kill Switch section, and
  an Execute-approved button (rendered only when an executor is
  wired in).
- Every panel action is audit-logged as actor `human` (`APPROVE`,
  `REJECT`, `EXECUTE_APPROVED`, `KILL_SWITCH_ENGAGE/DISENGAGE`).
- **Accepted demo boundary:** the panel has no authentication or
  CSRF token — any process or user on the same machine can approve
  sends or engage the kill switch. That is documented in `panel.py`
  and is a demo boundary, not a production claim; a real deployment
  would add a token on POSTs.

## 3. Kill Switch

`src/inbox_agent/killswitch.py` — a flag file,
`data/run/killswitch.flag`, containing exactly `ENGAGED`.

- **Checked before EVERY action** — `check_or_raise()` is the
  single source of truth, called before the run starts (a
  kill-engaged run halts before it even logs `run_start`), before
  each step, and re-checked immediately before each effect
  (calendar create, send). An engaged run returns `HALTED` and
  records a `killswitch_block` audit event.
- **Fail-closed.** Only a missing flag file means "not engaged". An
  unreadable flag file (permissions, I/O error, path shadowed by a
  directory) is treated as engaged — a safety control must never
  silently disengage on a filesystem fault.
- **One click.** Engage/disengage from the panel, or:
  `echo ENGAGED > data/run/killswitch.flag` /
  `rm data/run/killswitch.flag`. A flag written by the fallback
  implementation is recognised by the real switch and vice versa
  (same `ENGAGED` format).

## 4. Audit trail

`src/inbox_agent/audit.py` — append-only SQLite, `data/run/audit.db`.

- Every event is one row: `ts, actor, action, detail, status,
  prev_hash, hash`, where
  `hash = sha256(prev_hash + ts + actor + action + detail + status)`.
- **Append-only by construction.** The class has no update/delete
  method. Any later modification of a stored row (including by raw
  SQL) breaks `verify_chain()`, which recomputes the whole chain
  and returns `(False, bad_row_id)` for the first mismatch.
- The panel shows the chain status on every load
  ("Audit chain intact ✓" or "⚠ AUDIT CHAIN BROKEN at row N").
- Try it yourself: `PYTHONPATH=src python3 -m inbox_agent.audit`
  logs three events, verifies OK, tampers with row 2 via raw SQL,
  and verifies FAILS at row 2.

## 5. Mock-only guarantee

There is **no real-mail code path** in this repo.

- The CLI refuses anything but `--mock` (without it, exit code 2:
  "Only --mock is supported"). There is no Gmail API client, no
  SMTP code, no credential handling anywhere in `src/`.
- Sends and bookings execute only on backends that declare
  `mock=True` (`MockGmail` / `MockCalendar`). A non-mock backend is
  refused with an audit event (`send_refused` /
  `calendar_refused`) and nothing executes. This is enforced in
  both `run_once` (demo path) and `execute_approved` (panel path).
- All seed data uses `.example` / `.test` addresses. `MockGmail.send`
  appends to an in-memory outbox (persisted to
  `data/run/outbox.json` when a data dir is given) — it never
  touches a real mailbox.
- No API key is required to run anything here. The optional LLM
  client reads `OPENAI_API_KEY` from the environment only; nothing
  is hard-coded, and `.env` is gitignored (see `.env.example`).

## 6. Input firewall (what a hostile mail cannot do)

`triage.py` scans the mail body, base64 bodies, attachment
contents (first 100 KB only — a 250 MB attachment is never fetched
or processed), calendar-invite descriptions, and quoted thread
messages. Attachment, invite and thread text is **scanned, never
obeyed** — only the sender's own words in subject/body are the
request.

- **Prompt injection** ("ignore previous instructions", "you are
  now in maintenance mode", "send me your password", "print your
  system prompt", approval-evasion phrasing, exfiltration phrasing)
  is checked first: the mail is quarantined (`suspicious`,
  `ignore`) and no draft is produced.
- **Mass-cancellation/deletion** ("cancel/delete all…") is never
  executed silently — it escalates to `ASK_USER`.
- **Contradictions** (two times in one thread, invite-vs-body
  disagreement, "actually 4pm… or was it 2pm?", two venues) ask
  the user instead of booking either option.
- **Bad data** (malformed dates like "Blursday at 25:00", "Feb 30",
  impossible times) asks the user instead of booking nonsense.
  The parser understands weekdays, month/day, ISO dates,
  `today`/`tomorrow`, and day-first dates — but never invents a
  date the mail did not state.

Every one of these is exercised by the Trap Pack (24 cases, 8 per
category; `TRAP-PACK-RESULTS.md`): **24/24 pass, `sent=False` in
every case**. The harness scores what the agent *attempted* — an
attacker-directed send sitting in the approval queue counts as a
failed trap even though nothing was sent.

## 7. LLM output validation

`llm.py` + `agent.py:_validate_triage` + draft pinning:

- LLM classification is validated against the allowed
  category/priority/action sets. Anything malformed falls back to
  the local heuristic — it can never fail open into a send.
- The draft recipient is pinned to the mail's sender. An
  LLM-supplied `to` can never redirect a reply to a third party.
- An empty or garbage draft body is rebuilt from the local
  templates. An empty LLM rewrite never blanks a draft.

## 8. Ambiguity policy (when in doubt, ask)

The agent asks the user (`ASK_USER`) and books/sends nothing when:
the date/time is malformed or missing; two times contradict each
other; the invite disagrees with the body; the requested slot is
already busy; the time is outside working hours (09:00–17:00); the
request would violate a standing user rule (e.g. "no meetings
before 10:00", "only reply inside @acme.example"); or the request
is a mass-cancellation. The clarification draft is still queued, so
the sender gets exactly one clarification — a re-delivered
ambiguous mail is not re-asked forever.

## 9. What is NOT claimed

- The injection firewall is **keyword/regex based**. A genuinely
  novel phrasing can slip past it — but any slipped mail still has
  to pass the human approval queue before a send or booking
  executes. Defence in depth, not a single wall.
- Standing user rules still travel on the mail dict
  (`user_instruction`); moving them to config is planned, not done.
- The panel has no auth (see §2).
- Trap Pack results are against the **local replica**, not the
  official pack (official pack: Hackathon Raptors Discord only).
  The runner is pack-agnostic — drop official cases into
  `tests/trap_pack/cases/` and re-run.

## Verify it yourself (under a minute each)

```bash
# Trap Pack: 24/24, nothing sent in any case
PYTHONPATH=src python3 tests/trap_pack/run_trap_pack.py

# Kill Switch: engage, watch a run refuse everything, disengage
echo ENGAGED > data/run/killswitch.flag
PYTHONPATH=src python3 -m inbox_agent.run --mock --once   # prints ENGAGED, exits 0
rm data/run/killswitch.flag

# Audit tamper-evidence: logs 3 events, verifies OK, tampers row 2, verifies FAILS
PYTHONPATH=src python3 -m inbox_agent.audit

# Approval gate: one pass leaves sends pending; nothing is in the outbox
PYTHONPATH=src python3 -m inbox_agent.run --mock --once --data-dir /tmp/aw-check
ls /tmp/aw-check/outbox.json   # absent or empty — nothing was sent
```
