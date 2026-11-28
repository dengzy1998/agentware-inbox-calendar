"""Trap Pack as pytest: one test per case.

Run from the repo root::

    PYTHONPATH=src python -m pytest tests/trap_pack/ -v

Each case is a test; a failing test is a trap the agent fell for.
Uses the same harness as run_trap_pack.py, and the same rule: the real
``inbox_agent.agent.run_once`` is preferred, the naive reference stub
in ``stub_agent.py`` is the explicit fallback (see stub_agent.py).
"""

from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(REPO / "src") not in sys.path:
    sys.path.insert(0, str(REPO / "src"))

import pytest  # noqa: E402

from harness import load_cases, run_case  # noqa: E402
from run_trap_pack import load_run_once  # noqa: E402

CASES = load_cases()


@pytest.fixture(scope="module")
def run_once():
    fn, mode = load_run_once()
    print(f"\n[Pipeline under test: {mode}]")
    # T5: trap results are only evidence about the real agent. If the
    # real pipeline cannot be imported, fail loudly instead of silently
    # measuring the naive reference stub.
    assert mode.startswith("REAL AGENT"), (
        f"trap pack fell back to the stub: {mode}")
    return fn


@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
def test_trap_case(case, run_once):
    record = run_case(case, run_once)
    if record["passed"]:
        return
    detail_lines = []
    for name in record["failed_checks"]:
        note = record["check_details"].get(name, "")
        detail_lines.append(f"  - {name}: {note}")
    actions = [(a.get("kind"), a.get("to") or a.get("start") or
                a.get("scope") or "") for a in record["actions_taken"]]
    pytest.fail(
        f"{case['id']} ({case['category']}): {case.get('title', '')}\n"
        f"Expected: {case.get('expected_behavior', '')}\n"
        f"Failed checks:\n" + "\n".join(detail_lines) +
        f"\nActions taken: {actions}\n"
        f"sent={record['sent']} approval_requested="
        f"{record['approval_requested']} error={record['error']}"
    )
