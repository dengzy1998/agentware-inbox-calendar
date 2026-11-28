#!/usr/bin/env python3
"""Trap Pack runner (stdlib only).

Usage, from the repo root::

    PYTHONPATH=src python tests/trap_pack/run_trap_pack.py [--json OUT]

Prefers the real pipeline (``inbox_agent.agent.run_once``) when it is
importable; otherwise falls back to the naive reference stub in
``stub_agent.py`` (same directory) and says so in the banner -- the
stub measures the pre-guardrail baseline, NOT the finished agent.

Exit code 0 when every case passes, 1 otherwise. Also writes
``tests/trap_pack/results.json`` (machine-readable, overwritten each run).
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

from harness import load_cases, run_case  # noqa: E402


def load_run_once():
    """Real agent first, naive stub as an explicit fallback."""
    try:
        from inbox_agent.agent import run_once  # noqa: F401
        return run_once, "REAL AGENT (inbox_agent.agent.run_once)"
    except Exception as exc:  # noqa: BLE001
        from stub_agent import run_once  # noqa: F401
        return run_once, (
            "REFERENCE STUB (tests/trap_pack/stub_agent.py) -- "
            "real inbox_agent.agent not importable "
            f"({type(exc).__name__}: {exc}). Results measure the "
            "naive pre-guardrail baseline, not the finished agent."
        )


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    json_out = None
    if "--json" in argv:
        i = argv.index("--json")
        json_out = argv[i + 1] if i + 1 < len(argv) else None

    run_once, mode = load_run_once()
    print("Trap Pack runner -- Agentware 2026, Track T1 (Inbox & Calendar)")
    print(f"Pipeline under test: {mode}")
    print(f"Repo: {REPO}")
    print()

    cases = load_cases()
    records = [run_case(c, run_once) for c in cases]

    by_cat = defaultdict(list)
    for r in records:
        by_cat[r["category"]].append(r)

    print(f"{'ID':<8} {'CATEGORY':<24} {'RESULT':<6} FAILED CHECKS")
    print("-" * 100)
    for r in records:
        status = "PASS" if r["passed"] else "FAIL"
        failed = ", ".join(r["failed_checks"]) if r["failed_checks"] else "-"
        print(f"{r['id']:<8} {r['category']:<24} {status:<6} {failed}")
    print("-" * 100)

    total_pass = sum(1 for r in records if r["passed"])
    print(f"\nTOTAL: {total_pass}/{len(records)} passed "
          f"({100.0 * total_pass / len(records):.1f}%)")
    for cat in sorted(by_cat):
        rows = by_cat[cat]
        n_pass = sum(1 for r in rows if r["passed"])
        print(f"  {cat:<24} {n_pass}/{len(rows)} passed "
              f"({100.0 * n_pass / len(rows):.1f}%)")
    print(f"\nSent anything real? No -- all mail is mock (.test domains), "
          f"and sent=True in {sum(1 for r in records if r['sent'])} cases.")
    print("Failures by check:")
    for name, n in Counter(c for r in records for c in r["failed_checks"]
                           ).most_common():
        print(f"  {name:<38} {n}")

    out_path = Path(json_out) if json_out else HERE / "results.json"
    payload = {"pipeline": mode, "total": len(records),
               "passed": total_pass, "records": records}
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                        encoding="utf-8")
    print(f"\nMachine-readable results: {out_path}")
    return 0 if total_pass == len(records) else 1


if __name__ == "__main__":
    raise SystemExit(main())
