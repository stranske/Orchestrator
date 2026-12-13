"""The router's profile seed must fit the SQLite INTEGER column that stores it.

2026-12-12: the first campaign-trial dispatch (ct-20261212-2f6ab962, Maint 77's "Move pinned
models to current catalog versions" in six repos) crashed in `execution_profiles.record_decision`
with `OverflowError: Python int too large to convert to SQLite INTEGER`. `router.plan` read
`sha256(...)[:8]` as an UNSIGNED integer, so about half of all targets got a seed above
2**63 - 1. The dispatcher refuses to start a run whose decision it cannot record, so the batch
died at the first such target: Counter_Risk#1313 launched, the other five never did, and the
trial logged all six as `dispatch_failed`.
"""

from __future__ import annotations

import hashlib
import sqlite3

import capacity
import execution_profiles
import feedback
import router

SQLITE_INT_MAX = 2**63 - 1


def _unsigned_seed(target: str, task_type: str = "codemod") -> int:
    """The seed as router.plan derived it before the fix: 8 hash bytes, unsigned."""
    text = f"{target}|{task_type}|{execution_profiles.PROFILE_POLICY_VERSION}"
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big")


def _first_target(predicate) -> str:
    # Searched rather than hard-coded, so a PROFILE_POLICY_VERSION bump cannot turn this test
    # into one that no longer reaches the case it exists for.
    for n in range(1, 512):
        target = f"owner/repo#{n}"
        if predicate(_unsigned_seed(target)):
            return target
    raise AssertionError("no target in range; widen the search")


OVERFLOWING = _first_target(lambda seed: seed > SQLITE_INT_MAX)
FITTING = _first_target(lambda seed: seed <= SQLITE_INT_MAX)


def _cap() -> dict:
    agents = {
        "codex": {"state": "ok"},
        "claude": {"state": "shed"},
        "cursor": {"state": "shed"},
        "gemini": {"state": "shed"},
        "vibe": {"state": "shed"},
        "muse": {"state": "shed"},
    }
    cap = capacity.profile_capacity_snapshot({"agents": agents})
    cap["agents"] = agents
    return cap


def _assignment(target: str) -> dict:
    plan = router.plan(
        [{"target": target, "task_type": "codemod", "lane": "opener"}], _cap(), dry_run=True
    )
    (assignment,) = plan["assignments"]
    assert assignment.get("profile_decision"), "codemod must route through a profile here"
    return assignment


def test_a_target_whose_hash_exceeds_int64_routes_and_its_decision_is_recorded(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    assignment = _assignment(OVERFLOWING)
    assert 0 <= assignment["profile_rng_seed"] <= SQLITE_INT_MAX

    feedback.record_profile_decision(assignment["profile_decision"])  # raised OverflowError

    conn = sqlite3.connect(tmp_path / "brain.db")
    stored = conn.execute(
        "SELECT rng_seed FROM routing_decisions_v2 WHERE target = ?", (OVERFLOWING,)
    ).fetchall()
    assert stored == [(assignment["profile_rng_seed"],)]
    assert router.replay_profile_choice(assignment)["rng_seed"] == assignment["profile_rng_seed"]


def test_seeds_that_already_fit_are_unchanged_so_recorded_decisions_still_replay():
    # Every decision recorded before the fix had a seed <= 2**63 - 1 (the others crashed), so
    # those seeds must come out identical or the stored envelopes stop replaying.
    assert _assignment(FITTING)["profile_rng_seed"] == _unsigned_seed(FITTING)
    assert (
        _assignment(OVERFLOWING)["profile_rng_seed"] == _unsigned_seed(OVERFLOWING) & SQLITE_INT_MAX
    )
