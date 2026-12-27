"""Regression test for issue #2138: closer-core inconsistent_chain due to unit mismatch.

The test reproduces the unit mismatch where acted_on counted runs while usable counted
issues (targets), causing acted_on > usable when there were multiple runs per issue.

Before the fix:
- usable from _closer_core_rounds counted unique targets (issues) from rounds.jsonl
- acted_on from _closer_core_outcomes counted all runs from the Brain
- This caused chain_violations: "acted_on 1287 > usable 1279" (more runs than issues)

After the fix:
- _closer_core_outcomes counts distinct targets (one per issue), matching usable's unit
- acted_on <= usable in the same unit (targets/issues)
"""

import sqlite3
import tempfile
from pathlib import Path

import pytest

import value_chain_monitor as monitor

NOW = 1_800_000_000
SINCE = NOW - 90 * 86400


@pytest.fixture
def brain_db_with_duplicate_targets():
    """Create a brain.db with two runs for the same target (issue)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "brain.db"
        with sqlite3.connect(db_path) as con:
            con.execute("""
                CREATE TABLE runs (
                    run_id TEXT,
                    target TEXT,
                    task_type TEXT,
                    source TEXT,
                    mode TEXT,
                    ts INTEGER
                )
            """)
            con.execute("""
                CREATE TABLE outcomes (
                    run_id TEXT,
                    adjudicated_verdict TEXT,
                    verifier_verdict TEXT,
                    durability TEXT,
                    merged INTEGER,
                    failure_class TEXT
                )
            """)
            con.execute("""
                CREATE TABLE completion_events (
                    run_id TEXT,
                    capability_id TEXT,
                    capability_version_id TEXT,
                    validation_status TEXT,
                    event_type TEXT,
                    phase TEXT
                )
            """)

            # Insert two runs for the SAME target (issue)
            # This simulates a retry or follow-up run on the same issue
            target = "stranske/Orchestrator#123"
            con.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "closer-core:run1",
                    target,
                    "issue_closure",
                    "orchestrator_local",
                    "deterministic",
                    NOW - 1000,
                ),
            )
            con.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "closer-core:run2",
                    target,
                    "issue_closure",
                    "orchestrator_local",
                    "deterministic",
                    NOW - 500,
                ),
            )

            # Insert outcomes for both runs
            con.execute(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?)",
                ("closer-core:run1", "PASS", "PASS", "durable", 1, ""),
            )
            con.execute(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?)",
                ("closer-core:run2", "PASS", "PASS", "durable", 1, ""),
            )

            # Insert completion events for both runs
            con.execute(
                "INSERT INTO completion_events VALUES (?, ?, ?, ?, ?, ?)",
                ("closer-core:run1", "closer-core", "v1", "accepted", "decision", "decision"),
            )
            con.execute(
                "INSERT INTO completion_events VALUES (?, ?, ?, ?, ?, ?)",
                ("closer-core:run2", "closer-core", "v1", "accepted", "decision", "decision"),
            )

            con.commit()

        yield db_path


@pytest.fixture
def brain_db_with_multiple_targets():
    """Create a brain.db with runs for three different targets."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "brain.db"
        with sqlite3.connect(db_path) as con:
            con.execute("""
                CREATE TABLE runs (
                    run_id TEXT,
                    target TEXT,
                    task_type TEXT,
                    source TEXT,
                    mode TEXT,
                    ts INTEGER
                )
            """)
            con.execute("""
                CREATE TABLE outcomes (
                    run_id TEXT,
                    adjudicated_verdict TEXT,
                    verifier_verdict TEXT,
                    durability TEXT,
                    merged INTEGER,
                    failure_class TEXT
                )
            """)
            con.execute("""
                CREATE TABLE completion_events (
                    run_id TEXT,
                    capability_id TEXT,
                    capability_version_id TEXT,
                    validation_status TEXT,
                    event_type TEXT,
                    phase TEXT
                )
            """)

            # Insert runs for THREE different targets
            targets = [
                "stranske/Orchestrator#1",
                "stranske/Orchestrator#2",
                "stranske/Orchestrator#3",
            ]
            for i, target in enumerate(targets):
                run_id = f"closer-core:run{i}"
                con.execute(
                    "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        target,
                        "issue_closure",
                        "orchestrator_local",
                        "deterministic",
                        NOW - 1000 + i * 100,
                    ),
                )
                con.execute(
                    "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, "PASS", "PASS", "durable", 1, ""),
                )
                con.execute(
                    "INSERT INTO completion_events VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, "closer-core", "v1", "accepted", "decision", "decision"),
                )

            con.commit()

        yield db_path


@pytest.fixture
def brain_db_with_mixed_runs():
    """Create a brain.db with 6 runs across 3 targets (A:2, B:1, C:3)."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "brain.db"
        with sqlite3.connect(db_path) as con:
            con.execute("""
                CREATE TABLE runs (
                    run_id TEXT,
                    target TEXT,
                    task_type TEXT,
                    source TEXT,
                    mode TEXT,
                    ts INTEGER
                )
            """)
            con.execute("""
                CREATE TABLE outcomes (
                    run_id TEXT,
                    adjudicated_verdict TEXT,
                    verifier_verdict TEXT,
                    durability TEXT,
                    merged INTEGER,
                    failure_class TEXT
                )
            """)
            con.execute("""
                CREATE TABLE completion_events (
                    run_id TEXT,
                    capability_id TEXT,
                    capability_version_id TEXT,
                    validation_status TEXT,
                    event_type TEXT,
                    phase TEXT
                )
            """)

            # Target A: 2 runs, Target B: 1 run, Target C: 3 runs
            # Total: 6 runs, but only 3 unique targets
            runs_data = [
                ("closer-core:run1", "stranske/Orchestrator#A", NOW - 600),
                ("closer-core:run2", "stranske/Orchestrator#A", NOW - 500),
                ("closer-core:run3", "stranske/Orchestrator#B", NOW - 400),
                ("closer-core:run4", "stranske/Orchestrator#C", NOW - 300),
                ("closer-core:run5", "stranske/Orchestrator#C", NOW - 200),
                ("closer-core:run6", "stranske/Orchestrator#C", NOW - 100),
            ]

            for run_id, target, ts in runs_data:
                con.execute(
                    "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, target, "issue_closure", "orchestrator_local", "deterministic", ts),
                )
                con.execute(
                    "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, "PASS", "PASS", "durable", 1, ""),
                )
                con.execute(
                    "INSERT INTO completion_events VALUES (?, ?, ?, ?, ?, ?)",
                    (run_id, "closer-core", "v1", "accepted", "decision", "decision"),
                )

            con.commit()

        yield db_path


def test_closer_core_acted_on_counts_targets_not_runs(brain_db_with_duplicate_targets):
    """Verify _closer_core_outcomes counts distinct targets, not runs.

    Before the fix: acted_on counted all runs, so with 2 runs for 1 target,
    acted_on would be 2 while usable (counting unique targets) would be 1.

    After the fix: acted_on counts distinct targets, matching usable's unit.
    """
    result = monitor._closer_core_outcomes(brain_db_with_duplicate_targets, SINCE, NOW)

    assert result is not None, "Failed to read closer-core outcomes"
    # With the fix, acted_on should be 1 (one unique target), not 2 (two runs)
    assert result["acted_on"] == 1, (
        f"Expected acted_on=1 (one target), got {result['acted_on']} "
        "(counting runs instead of targets)"
    )


def test_closer_core_multiple_targets(brain_db_with_multiple_targets):
    """Verify _closer_core_outcomes correctly counts multiple distinct targets."""
    result = monitor._closer_core_outcomes(brain_db_with_multiple_targets, SINCE, NOW)

    assert result is not None, "Failed to read closer-core outcomes"
    assert result["acted_on"] == 3, f"Expected acted_on=3 (three targets), got {result['acted_on']}"


def test_closer_core_mixed_duplicate_and_unique(brain_db_with_mixed_runs):
    """Test with a mix: some targets with multiple runs, some with one.

    Target A: 2 runs, Target B: 1 run, Target C: 3 runs
    Total: 6 runs, but only 3 unique targets

    Before fix: acted_on would be 6 (counting all runs)
    After fix: acted_on should be 3 (counting unique targets)
    """
    result = monitor._closer_core_outcomes(brain_db_with_mixed_runs, SINCE, NOW)

    assert result is not None, "Failed to read closer-core outcomes"
    # Should count 3 unique targets (A, B, C), not 6 runs
    assert result["acted_on"] == 3, (
        f"Expected acted_on=3 (three unique targets), got {result['acted_on']} "
        "(counting runs instead of targets)"
    )


def test_closer_core_no_targets():
    """Verify _closer_core_outcomes handles empty results correctly."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "brain.db"
        with sqlite3.connect(db_path) as con:
            con.execute("""
                CREATE TABLE runs (
                    run_id TEXT,
                    target TEXT,
                    task_type TEXT,
                    source TEXT,
                    mode TEXT,
                    ts INTEGER
                )
            """)
            # No data inserted
            con.commit()

        result = monitor._closer_core_outcomes(db_path, SINCE, NOW)
        # Empty result should return None or empty dict
        assert result is None or result.get("acted_on", 0) == 0


def test_closer_core_null_target_filtered():
    """Verify runs with NULL target are filtered out."""
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "brain.db"
        with sqlite3.connect(db_path) as con:
            con.execute("""
                CREATE TABLE runs (
                    run_id TEXT,
                    target TEXT,
                    task_type TEXT,
                    source TEXT,
                    mode TEXT,
                    ts INTEGER
                )
            """)
            con.execute("""
                CREATE TABLE outcomes (
                    run_id TEXT,
                    adjudicated_verdict TEXT,
                    verifier_verdict TEXT,
                    durability TEXT,
                    merged INTEGER,
                    failure_class TEXT
                )
            """)
            con.execute("""
                CREATE TABLE completion_events (
                    run_id TEXT,
                    capability_id TEXT,
                    capability_version_id TEXT,
                    validation_status TEXT,
                    event_type TEXT,
                    phase TEXT
                )
            """)

            # Insert one run with NULL target (should be filtered)
            con.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "closer-core:run1",
                    None,
                    "issue_closure",
                    "orchestrator_local",
                    "deterministic",
                    NOW,
                ),
            )
            con.execute(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?)",
                ("closer-core:run1", "PASS", "PASS", "durable", 1, ""),
            )
            con.execute(
                "INSERT INTO completion_events VALUES (?, ?, ?, ?, ?, ?)",
                ("closer-core:run1", "closer-core", "v1", "accepted", "decision", "decision"),
            )

            # Insert one valid run
            con.execute(
                "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?)",
                (
                    "closer-core:run2",
                    "stranske/Orchestrator#1",
                    "issue_closure",
                    "orchestrator_local",
                    "deterministic",
                    NOW,
                ),
            )
            con.execute(
                "INSERT INTO outcomes VALUES (?, ?, ?, ?, ?, ?)",
                ("closer-core:run2", "PASS", "PASS", "durable", 1, ""),
            )
            con.execute(
                "INSERT INTO completion_events VALUES (?, ?, ?, ?, ?, ?)",
                ("closer-core:run2", "closer-core", "v1", "accepted", "decision", "decision"),
            )

            con.commit()

        result = monitor._closer_core_outcomes(db_path, SINCE, NOW)

        assert result is not None, "Failed to read closer-core outcomes"
        # Should only count the one valid target, not the NULL one
        assert result["acted_on"] == 1, (
            f"Expected acted_on=1 (one valid target), got {result['acted_on']} "
            "(NULL targets should be filtered)"
        )
