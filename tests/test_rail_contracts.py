"""Every committed rail contract, on every PR (owner decision 2026-12-20).

The contracts under `tests/rail_exercises/` are hermetic: `rail_exercise.run_contract` copies the
contract's fixtures into a temporary sandbox and points ORCH_STATE_DIR, ORCH_LOCAL_RUNTIME and
HANDOFF_DIR there, so a contract reads nothing but its own fixtures. Until 2026-12-20 they ran only
in the weekly `rail-exercise` tick step on the deployed mirror, whose verdict reached an FYI line and
nothing else: it was red for 9 weeks in a row (2026-10-17..2026-12-13, 4-5 contracts failing) and
nobody acted, while CI ran 1 of the 49. A check on the code belongs in CI (owner rule 2026-11-08), where
a broken contract fails the PR that broke it. The weekly step is retired
(`cadence_registry`, `capabilities.DECLARED_RETIREMENTS["rail-exercise-cadence"]`).

Deliberately NOT `rail_exercise.main()`: that records a production invocation for the retired
`rail-exercise-cadence` row, which the firing monitor would rightly report as `retired_but_invoked`.
`run_contract` writes nothing outside its temporary directory.
"""

from __future__ import annotations

import json

import rail_exercise

CONTRACTS = rail_exercise.contracts()


def _failure(row: dict) -> dict:
    failed = {
        name: [
            {"rc": step.get("rc"), "output": str(step.get("output") or "")[-600:]}
            for step in steps
            if step.get("rc")
        ]
        for name, steps in (row.get("commands") or {}).items()
    }
    return {
        "contract": row.get("contract"),
        "reason": row.get("reason"),
        "pass_rc": row.get("pass_rc"),
        "break_ok": row.get("break_ok"),
        "failed_steps": {k: v for k, v in failed.items() if v},
    }


def test_every_rail_contract_passes_and_its_break_is_caught() -> None:
    """ONE test, run SERIALLY, on purpose. Arms of one capability share fixed paths outside their
    sandbox (several setups write to an absolute scratch path), so under xdist's load distribution
    two arms on two workers collide: measured 2026-12-20, 4 of 5 parallel runs had 1-4 failing
    `arm-b` contracts that all pass serially. One test keeps them on one worker in order, as the
    weekly runner ran them; the message names every failing contract."""
    # A zero-contract tree would pass vacuously; the layout regressions in
    # `test_rail_exercise_layout.py` are what make it empty, so fail loudly here too.
    assert len(CONTRACTS) >= 49, [str(path) for path, _ in CONTRACTS]
    rows = [rail_exercise.run_contract(path, contract) for path, contract in CONTRACTS]
    skipped = [r for r in rows if r["status"] == "skip"]
    # A skip is a contract-declared absence with a reason (CLAUDE.md §1); none is declared today.
    assert all(str(r.get("reason") or "").strip() for r in skipped), skipped
    failures = [_failure(r) for r in rows if r["status"] not in ("pass", "skip")]
    assert failures == [], json.dumps(failures, indent=1, default=str)
