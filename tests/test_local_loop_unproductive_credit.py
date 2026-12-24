"""Local-loop rounds closed unproductive must not earn merge/durable credit in the Brain (#1973).

When `local_loop.Tick.close_round` judges a round `productive=False` (pushed nothing, ticked no
box, did not heal CI), it records `local_loop_productive=False` on `runs.routing_metadata` keyed
by `run_id`. `outcomes.ingest_outcomes(mode="local")` remains the single writer of `outcomes`:
when the PR later merges (typically via a later round), the unproductive round receives
`feedback.UNPRODUCTIVE_LOCAL_ROUND` (excluded from learning, never turned into a FAIL) while the
productive round earns the merge credit. `outcomes.backfill_unproductive_local_rounds` applies the
same class idempotently to historical Brain rows from local-loop state files.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest

import feedback
import local_loop as ll
import outcomes
import rate_incidents


@pytest.fixture
def isolated_brain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Isolate Brain DB, local-loop state dir, dispatch logs, and state dir per test."""
    db_path = tmp_path / "feedback.db"
    loop_dir = tmp_path / "local-loop"
    monkeypatch.setattr(feedback, "DB_PATH", db_path)
    monkeypatch.setenv("ORCH_FEEDBACK_DB", str(db_path))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(tmp_path))
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_LOCAL_LOOP_STATE", str(loop_dir))
    monkeypatch.setattr(ll, "STATE_DIR", loop_dir)
    monkeypatch.setattr(ll, "DISPATCH_LOG_DIR", tmp_path / "dispatch-logs")
    monkeypatch.setattr(rate_incidents, "HANDOFF", tmp_path)
    monkeypatch.setattr(rate_incidents, "INCIDENT_FILE", tmp_path / "rate-limit-incidents.ndjson")
    return tmp_path


@pytest.fixture
def in_memory_brain(isolated_brain: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Keep the round state on disk and share one in-memory Brain across the public calls."""
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.executescript(feedback.SCHEMA)
        feedback._migrate_schema(conn)
        conn.commit()
        monkeypatch.setattr(feedback, "_conn", lambda: conn)
        yield isolated_brain


def _pr_node(*, head: str = "h1", state: str = "FAILURE") -> dict:
    return {
        "number": 3,
        "state": "OPEN",
        "isDraft": False,
        "headRefName": "codex/issue-7",
        "headRefOid": head,
        "body": "Closes #7",
        "author": {"login": "stranske"},
        "repository": {"nameWithOwner": "o/r"},
        "labels": {"nodes": [{"name": "agent:gemini"}, {"name": ll.LABEL}]},
        "closingIssuesReferences": {
            "nodes": [
                {
                    "number": 7,
                    "title": "Fix bug",
                    "state": "OPEN",
                    "body": "## Tasks\n- [ ] Fix it\n\n## Acceptance Criteria\n- [ ] Passes\n",
                }
            ]
        },
        "reviewThreads": {"nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "oid": head,
                        "statusCheckRollup": {
                            "state": state,
                            "contexts": {"nodes": []},
                        },
                    }
                }
            ]
        },
    }


def _route_weights(version: int, task_type: str = "implement") -> dict[str, dict]:
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT agent, prior, posterior, n_obs, score, rationale "
            "FROM route_weights WHERE version=? AND task_type=?",
            (version, task_type),
        ).fetchall()
    return {
        agent: {
            "prior": prior,
            "posterior": posterior,
            "n_obs": n_obs,
            "score": score,
            "rationale": rationale,
        }
        for agent, prior, posterior, n_obs, score, rationale in rows
    }


def test_unproductive_round_is_not_scored_when_a_later_round_merges_the_pr(
    isolated_brain: Path,
):
    """Build two rounds on one PR (first unproductive, second productive & merged) and assert
    only the productive second round is scored by feedback.relearn_quality."""
    now = int(time.time())
    target = "o/r#3"
    round1_id = "o__r_3-gemini-1"
    round2_id = "o__r_3-claude-2"

    # Record both local-loop rounds in the temporary Brain ledger.
    feedback.record_run(
        round1_id,
        target,
        "implement",
        "gemini",
        mode="local",
        pr_number=3,
        ts=now - 1200,
    )
    feedback.record_run(
        round2_id,
        target,
        "implement",
        "claude",
        mode="local",
        pr_number=3,
        ts=now - 600,
    )

    tick = ll.Tick(
        gh=None,
        apply=True,
        now=lambda: float(now),
        running=lambda _targets: False,
        capacity=lambda: {"ok": True, "reason": "local agents 0/3", "drainable": 3},
        rotate=lambda _task, _tried: None,
        hosted_agent=lambda _task, _cur: "codex",
        acceptance=lambda *_a: {"result": "PASS", "detail": "ok"},
        launch=lambda *_a, **_kw: {},
        record_handoff=lambda *_a: None,
        log_reader=lambda _path: "",
    )

    issue = {"number": 7, "body": "## Tasks\n- [ ] Fix it\n"}
    state = {
        "target": target,
        "issue": "o/r#7",
        "agent": "gemini",
        "tried": ["gemini"],
        "status": "active",
        "last_ci": "FAILURE",
        "unproductive": 0,
        "rounds": [
            {
                "n": 1,
                "agent": "gemini",
                "head_before": "h1",
                "started": now - 1200,
                "run_id": round1_id,
            }
        ],
    }

    # Close round 1 with same head and still-red CI -> productive=False, marked on runs metadata.
    pr_r1 = _pr_node(head="h1", state="FAILURE")
    tick.close_round(state, state["rounds"][-1], pr_r1, issue, "o/r", ll.rollup(pr_r1))
    assert state["rounds"][-1]["closed"] is True
    assert state["rounds"][-1]["productive"] is False
    assert state["unproductive"] == 1

    # Round 2 pushes a new head and heals CI -> productive=True.
    state["rounds"].append(
        {
            "n": 2,
            "agent": "claude",
            "head_before": "h1",
            "started": now - 600,
            "run_id": round2_id,
        }
    )
    pr_r2 = _pr_node(head="h2", state="SUCCESS")
    tick.close_round(state, state["rounds"][-1], pr_r2, issue, "o/r", ll.rollup(pr_r2))
    assert state["rounds"][-1]["closed"] is True
    assert state["rounds"][-1]["productive"] is True
    assert state["unproductive"] == 0

    # Verify runs.routing_metadata carries the mark on round 1 only (single-writer: no outcomes yet).
    with feedback._conn() as c:
        meta1 = feedback._routing_metadata_dict(
            c.execute("SELECT routing_metadata FROM runs WHERE run_id=?", (round1_id,)).fetchone()[
                0
            ]
        )
        meta2 = feedback._routing_metadata_dict(
            c.execute("SELECT routing_metadata FROM runs WHERE run_id=?", (round2_id,)).fetchone()[
                0
            ]
        )
        assert c.execute("SELECT COUNT(*) FROM outcomes").fetchone()[0] == 0
    assert meta1.get(ll.UNPRODUCTIVE_METADATA_KEY) is False
    assert meta2.get(ll.UNPRODUCTIVE_METADATA_KEY) is None

    # Later the PR merges; outcome ingest runs for local runs.
    ingest = outcomes.ingest_outcomes(
        mode="local",
        _state_fn=lambda t: {"state": "MERGED", "number": 3} if t == target else None,
    )
    assert ingest["recorded"] == 2
    assert ingest["unattributed"] == 1

    with feedback._conn() as c:
        o1 = c.execute(
            "SELECT merged, adjudicated_verdict, durability, failure_class, notes "
            "FROM outcomes WHERE run_id=?",
            (round1_id,),
        ).fetchone()
        o2 = c.execute(
            "SELECT merged, adjudicated_verdict, durability, failure_class, notes "
            "FROM outcomes WHERE run_id=?",
            (round2_id,),
        ).fetchone()
    # Round 1 is excluded (never turned into FAIL, never credited PASS, no `PR #3 merged` note).
    assert o1[0] is None
    assert o1[1] is None
    assert o1[2] == "abandoned"
    assert o1[3] == feedback.UNPRODUCTIVE_LOCAL_ROUND
    assert "PR #3 merged" not in (o1[4] or "")
    # Round 2 receives the merge credit.
    assert o2[0] == 1
    assert o2[1] == "PASS"
    assert o2[2] == "pending"
    assert o2[3] is None

    # Confirm durability on the productive second round, then run relearn_quality.
    feedback.record_outcome(round2_id, durability="durable", notes="durability confirmed")
    ver = feedback.relearn_quality({"implement": {"gemini": 0.5, "claude": 0.5}})
    weights = _route_weights(ver, "implement")

    # Only the productive second round (claude) is scored; the unproductive first round (gemini) is not.
    assert weights["gemini"]["n_obs"] == 0, weights
    assert weights["gemini"]["posterior"] == pytest.approx(0.5), weights
    assert weights["claude"]["n_obs"] == 1, weights
    assert weights["claude"]["posterior"] > 0.5, weights

    # Classic relearn also excludes round 1 and scores only round 2.
    ver_classic = feedback.relearn({"implement": {"gemini": 0.5, "claude": 0.5}})
    classic = _route_weights(ver_classic, "implement")
    assert classic["gemini"]["n_obs"] == 0, classic
    assert classic["claude"]["n_obs"] == 1, classic


def test_same_agent_unproductive_then_productive_round_counts_once(isolated_brain: Path):
    """When one agent has an unproductive round followed by a productive merged round, n_obs is 1."""
    now = int(time.time())
    target = "o/r#11"
    r1 = "o__r_11-codex-1"
    r2 = "o__r_11-codex-2"
    feedback.record_run(
        r1,
        target,
        "implement",
        "codex",
        mode="local",
        ts=now - 600,
        routing_metadata={ll.UNPRODUCTIVE_METADATA_KEY: False},
    )
    feedback.record_run(r2, target, "implement", "codex", mode="local", ts=now - 300)

    outcomes.ingest_outcomes(mode="local", _state_fn=lambda _t: {"state": "MERGED"})
    feedback.record_outcome(r2, durability="durable")
    ver = feedback.relearn_quality({"implement": {"codex": 0.5}})
    weights = _route_weights(ver, "implement")
    assert weights["codex"]["n_obs"] == 1, weights


def test_unproductive_round_on_closed_unmerged_pr_keeps_fail(isolated_brain: Path):
    """Unproductive rounds on a PR that closes unmerged are not turned into false exclusions."""
    now = int(time.time())
    r1 = "o__r_15-gemini-1"
    feedback.record_run(
        r1,
        "o/r#15",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        routing_metadata={ll.UNPRODUCTIVE_METADATA_KEY: False},
    )
    ingest = outcomes.ingest_outcomes(mode="local", _state_fn=lambda _t: {"state": "CLOSED"})
    assert ingest["recorded"] == 1
    assert ingest["unattributed"] == 0
    with feedback._conn() as c:
        row = c.execute(
            "SELECT merged, adjudicated_verdict, durability, failure_class FROM outcomes WHERE run_id=?",
            (r1,),
        ).fetchone()
    assert row == (0, "FAIL", "abandoned", None)


def test_close_round_dry_run_does_not_mutate_brain(isolated_brain: Path):
    """With apply=False, close_round must not write to runs.routing_metadata."""
    now = int(time.time())
    rid = "o__r_20-gemini-1"
    feedback.record_run(rid, "o/r#20", "implement", "gemini", mode="local", ts=now - 600)
    tick = ll.Tick(gh=None, apply=False, now=lambda: float(now), log_reader=lambda _p: "")
    state = {
        "target": "o/r#20",
        "last_ci": "FAILURE",
        "unproductive": 0,
        "rounds": [{"n": 1, "head_before": "h1", "run_id": rid}],
    }
    pr = _pr_node(head="h1", state="FAILURE")
    tick.close_round(state, state["rounds"][0], pr, {"number": 7, "body": ""}, "o/r", ll.rollup(pr))
    assert state["rounds"][0]["productive"] is False
    with feedback._conn() as c:
        meta = feedback._routing_metadata_dict(
            c.execute("SELECT routing_metadata FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
        )
    assert ll.UNPRODUCTIVE_METADATA_KEY not in meta


def test_backfill_unproductive_local_rounds_is_idempotent_and_reports_counts(
    isolated_brain: Path,
):
    """Exercise backfill on throwaway Brain + loop state files and verify reproduction query -> 0."""
    now = int(time.time())
    state_dir = isolated_brain / "local-loop"
    state_dir.mkdir(parents=True, exist_ok=True)

    # Seed throwaway Brain rows covering every backfill branch:
    # 1. Unproductive PASS + durable (empty failure_class) -> must be patched.
    feedback.record_run("r-durable", "o/r#1", "implement", "gemini", mode="local", ts=now - 1000)
    feedback.record_outcome(
        "r-durable",
        merged=True,
        adjudicated_verdict="PASS",
        durability="durable",
        notes="PR #1 merged",
    )
    # 2. Unproductive PASS + pending (empty failure_class) -> patched + durability closed abandoned.
    feedback.record_run("r-pending", "o/r#1", "implement", "cursor", mode="local", ts=now - 900)
    feedback.record_outcome(
        "r-pending",
        merged=True,
        adjudicated_verdict="PASS",
        durability="pending",
        notes="PR #1 merged",
    )
    # 3. Unproductive already classified transient_infra -> preserved, never clobbered.
    feedback.record_run("r-infra", "o/r#1", "implement", "muse", mode="local", ts=now - 800)
    feedback.record_outcome(
        "r-infra",
        merged=False,
        adjudicated_verdict="FAIL",
        durability="abandoned",
        failure_class="transient_infra",
    )
    # 4. Unproductive closed-unmerged FAIL -> kept as FAIL.
    feedback.record_run("r-fail", "o/r#2", "implement", "vibe", mode="local", ts=now - 700)
    feedback.record_outcome(
        "r-fail", merged=False, adjudicated_verdict="FAIL", durability="abandoned"
    )
    # 5. Unproductive run on still-open PR (no outcome row yet) -> runs metadata marked.
    feedback.record_run("r-open", "o/r#3", "implement", "gemini", mode="local", ts=now - 600)
    # 6. Productive PASS + durable -> untouched, still scored.
    feedback.record_run("r-productive", "o/r#1", "implement", "claude", mode="local", ts=now - 500)
    feedback.record_outcome(
        "r-productive", merged=True, adjudicated_verdict="PASS", durability="durable"
    )

    # Write throwaway loop state files, including an unmatched run_id and a missing run_id.
    (state_dir / "o__r_1.json").write_text(
        json.dumps(
            {
                "target": "o/r#1",
                "rounds": [
                    {"n": 1, "productive": False},  # start round with no run_id
                    {"n": 2, "run_id": "r-durable", "productive": False},
                    {"n": 3, "run_id": "r-pending", "productive": False},
                    {"n": 4, "run_id": "r-infra", "productive": False},
                    {"n": 5, "run_id": "r-productive", "productive": True},
                    {"n": 6, "run_id": "r-missing-from-brain", "productive": False},
                ],
            }
        )
    )
    (state_dir / "o__r_2.json").write_text(
        json.dumps(
            {
                "target": "o/r#2",
                "rounds": [
                    {"n": 1, "run_id": "r-fail", "productive": False},
                    {"n": 2, "run_id": "r-open", "productive": False},
                ],
            }
        )
    )

    # Before backfill, the reproduction query sees 1 scored durable unproductive row (r-durable).
    collected = outcomes.collect_unproductive_local_loop_runs(state_dir)
    assert outcomes.count_scored_unproductive_durable(collected["run_ids"]) == 1

    # Dry-run reports counts without writing anything.
    dry = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=True)
    assert dry["changed"] == 2
    assert dry["unmatched"] == 1
    assert dry["already_excluded"] == 1
    assert dry["kept_non_pass"] == 1
    assert dry["no_outcome"] == 1
    assert dry["still_scored_durable"] == 1

    # Live backfill on throwaway DB.
    first = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert first["changed"] == 2
    assert first["unmatched"] == 1
    assert first["already_excluded"] == 1
    assert first["kept_non_pass"] == 1
    assert first["no_outcome"] == 1
    assert first["runs_marked"] == 5
    assert first["missing_run_id"] == 1
    assert first["still_scored_durable"] == 0
    assert outcomes.count_scored_unproductive_durable(collected["run_ids"]) == 0

    with feedback._conn() as c:
        assert c.execute(
            "SELECT durability, failure_class FROM outcomes WHERE run_id='r-durable'"
        ).fetchone() == ("durable", feedback.UNPRODUCTIVE_LOCAL_ROUND)
        assert c.execute(
            "SELECT durability, failure_class FROM outcomes WHERE run_id='r-pending'"
        ).fetchone() == ("abandoned", feedback.UNPRODUCTIVE_LOCAL_ROUND)
        assert c.execute(
            "SELECT failure_class FROM outcomes WHERE run_id='r-infra'"
        ).fetchone() == ("transient_infra",)
        assert c.execute(
            "SELECT adjudicated_verdict, failure_class FROM outcomes WHERE run_id='r-fail'"
        ).fetchone() == ("FAIL", None)
        assert c.execute(
            "SELECT durability, failure_class FROM outcomes WHERE run_id='r-productive'"
        ).fetchone() == ("durable", None)
        open_meta = feedback._routing_metadata_dict(
            c.execute("SELECT routing_metadata FROM runs WHERE run_id='r-open'").fetchone()[0]
        )
        assert open_meta.get(ll.UNPRODUCTIVE_METADATA_KEY) is False

    # Relearn scores only r-productive (claude) and r-fail (vibe); none of the backfilled rows.
    ver = feedback.relearn_quality(
        {"implement": {"gemini": 0.5, "cursor": 0.5, "claude": 0.5, "vibe": 0.5}}
    )
    weights = _route_weights(ver, "implement")
    assert weights["gemini"]["n_obs"] == 0
    assert weights["cursor"]["n_obs"] == 0
    assert weights["claude"]["n_obs"] == 1
    assert weights["vibe"]["n_obs"] == 1

    # Second backfill pass is a complete no-op (idempotent).
    second = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert second["changed"] == 0
    assert second["runs_marked"] == 0
    assert second["already_excluded"] == 3
    assert second["unmatched"] == 1
    assert second["still_scored_durable"] == 0


def test_backfill_cli_prints_changed_and_unmatched_on_throwaway_data(
    isolated_brain: Path, capsys: pytest.CaptureFixture[str]
):
    """CLI --backfill-unproductive-local-rounds prints changed, unmatched, and 0 still scored."""
    now = int(time.time())
    state_dir = isolated_brain / "cli-loop"
    state_dir.mkdir(parents=True, exist_ok=True)
    feedback.record_run("r-cli-1", "o/r#42", "implement", "gemini", mode="local", ts=now - 100)
    feedback.record_outcome(
        "r-cli-1", merged=True, adjudicated_verdict="PASS", durability="durable"
    )
    (state_dir / "o__r_42.json").write_text(
        json.dumps(
            {
                "target": "o/r#42",
                "rounds": [
                    {"n": 1, "run_id": "r-cli-1", "productive": False},
                    {"n": 2, "run_id": "r-cli-ghost", "productive": False},
                ],
            }
        )
    )
    rc = outcomes.main(
        ["--backfill-unproductive-local-rounds", "--local-loop-state-dir", str(state_dir)]
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "changed 1, unmatched 1" in out
    assert "still_scored_durable 0" in out


def test_unproductive_local_round_class_membership():
    assert feedback.UNPRODUCTIVE_LOCAL_ROUND in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES
    assert feedback.UNPRODUCTIVE_LOCAL_ROUND in feedback.NONATTRIBUTABLE_FAILURE_CLASSES
    assert feedback.UNPRODUCTIVE_LOCAL_ROUND in outcomes.UNATTRIBUTED_CLASSES
    assert outcomes.UNATTRIBUTED_CLASSES <= feedback.LEARNING_EXCLUDED_FAILURE_CLASSES


@pytest.fixture
def backfill_predicate_alignment_fixture(isolated_brain: Path) -> dict:
    """Seed throwaway Brain + loop state covering unclassified merge PASS vs durable non-PASS,
    merged non-PASS, unmerged PASS, already-classified, no-outcome, and unmatched/unknown runs."""
    now = int(time.time())
    state_dir = isolated_brain / "predicate-alignment-loop"
    state_dir.mkdir(parents=True, exist_ok=True)

    # 3 unclassified merge PASS rows (the exact production shapes that should be excluded):
    # - durable (359 rows in production snapshot)
    # - pending (129 rows in production snapshot)
    # - broke_later (2 rows in production snapshot)
    feedback.record_run(
        "r-merge-pass-durable", "o/r#101", "implement", "gemini", mode="local", ts=now - 1000
    )
    feedback.record_outcome(
        "r-merge-pass-durable",
        merged=True,
        adjudicated_verdict="PASS",
        durability="durable",
        notes="PR #101 merged",
    )
    feedback.record_run(
        "r-merge-pass-pending", "o/r#101", "implement", "cursor", mode="local", ts=now - 950
    )
    feedback.record_outcome(
        "r-merge-pass-pending",
        merged=True,
        adjudicated_verdict="PASS",
        durability="pending",
        notes="PR #101 merged",
    )
    feedback.record_run(
        "r-merge-pass-broke", "o/r#102", "implement", "cursor", mode="local", ts=now - 900
    )
    feedback.record_outcome(
        "r-merge-pass-broke",
        merged=True,
        adjudicated_verdict="PASS",
        durability="broke_later",
        notes="durability_sweep: later fix PR repaired",
    )

    # Non-PASS / non-merged rows that backfill MUST NEVER touch:
    # 1. Durable CONCERNS with merged=None (real Brain schema shape)
    feedback.record_run(
        "r-durable-concerns", "o/r#103", "issue_closure", "codex", mode="local", ts=now - 850
    )
    feedback.record_outcome(
        "r-durable-concerns",
        merged=None,
        adjudicated_verdict="CONCERNS",
        durability="durable",
        notes="durable concerns verdict",
    )
    # 2. Durable FAIL with merged=False
    feedback.record_run(
        "r-durable-fail", "o/r#104", "implement", "claude", mode="local", ts=now - 800
    )
    feedback.record_outcome(
        "r-durable-fail",
        merged=False,
        adjudicated_verdict="FAIL",
        durability="durable",
        notes="durable fail verdict",
    )
    # 3. Merged=True with verdict=None and durable (real Brain schema shape)
    feedback.record_run(
        "r-merged-none-durable", "o/r#105", "implement", "gemini", mode="local", ts=now - 750
    )
    feedback.record_outcome(
        "r-merged-none-durable",
        merged=True,
        adjudicated_verdict=None,
        durability="durable",
        notes="merged without pass verdict",
    )
    # 4. Merged=True with verdict=FAIL (non-PASS)
    feedback.record_run("r-merged-fail", "o/r#106", "implement", "vibe", mode="local", ts=now - 700)
    feedback.record_outcome(
        "r-merged-fail",
        merged=True,
        adjudicated_verdict="FAIL",
        durability="pending",
        notes="merged but adjudicated fail",
    )
    # 5. Unmerged PASS + durable (not a merge credit)
    feedback.record_run(
        "r-unmerged-pass-durable", "o/r#107", "implement", "muse", mode="local", ts=now - 650
    )
    feedback.record_outcome(
        "r-unmerged-pass-durable",
        merged=False,
        adjudicated_verdict="PASS",
        durability="durable",
        notes="unmerged durable pass",
    )
    # 6. Closed unmerged FAIL
    feedback.record_run("r-closed-fail", "o/r#108", "implement", "vibe", mode="local", ts=now - 600)
    feedback.record_outcome(
        "r-closed-fail",
        merged=False,
        adjudicated_verdict="FAIL",
        durability="abandoned",
        notes="remote keepalive PR closed unmerged",
    )

    # Already-classified merge PASS (57 broke_later_unstated rows in production snapshot)
    feedback.record_run(
        "r-already-classified", "o/r#109", "implement", "claude", mode="local", ts=now - 550
    )
    feedback.record_outcome(
        "r-already-classified",
        merged=True,
        adjudicated_verdict="PASS",
        durability="unjudgeable",
        failure_class="broke_later_unstated",
        notes="unstated repair",
    )

    # In runs only (still-open PR, no outcome yet)
    feedback.record_run(
        "r-no-outcome", "o/r#110", "implement", "gemini", mode="local", ts=now - 500
    )

    (state_dir / "o__r_101.json").write_text(
        json.dumps(
            {
                "target": "o/r#101",
                "rounds": [
                    {"n": 1, "productive": False},  # missing run_id
                    {"n": 2, "run_id": "r-merge-pass-durable", "productive": False},
                    {"n": 3, "run_id": "r-merge-pass-pending", "productive": False},
                    {"n": 4, "run_id": "r-merge-pass-broke", "productive": False},
                    {"n": 5, "run_id": "r-already-classified", "productive": False},
                    {"n": 6, "run_id": "r-unknown-ghost", "productive": False},
                ],
            }
        )
    )
    (state_dir / "o__r_103.json").write_text(
        json.dumps(
            {
                "target": "o/r#103",
                "rounds": [
                    {"n": 1, "run_id": "r-durable-concerns", "productive": False},
                    {"n": 2, "run_id": "r-durable-fail", "productive": False},
                    {"n": 3, "run_id": "r-merged-none-durable", "productive": False},
                    {"n": 4, "run_id": "r-merged-fail", "productive": False},
                    {"n": 5, "run_id": "r-unmerged-pass-durable", "productive": False},
                    {"n": 6, "run_id": "r-closed-fail", "productive": False},
                    {"n": 7, "run_id": "r-no-outcome", "productive": False},
                ],
            }
        )
    )

    return {
        "state_dir": state_dir,
        "excluded_ids": ["r-merge-pass-durable", "r-merge-pass-pending", "r-merge-pass-broke"],
        "preserved_non_pass_ids": [
            "r-durable-concerns",
            "r-durable-fail",
            "r-merged-none-durable",
            "r-merged-fail",
            "r-unmerged-pass-durable",
            "r-closed-fail",
        ],
    }


def test_backfill_only_excludes_unclassified_merge_pass_and_preserves_durable_non_pass(
    backfill_predicate_alignment_fixture: dict,
):
    """Backfill matches live ingest's merged-AND-PASS predicate: excludes only unclassified merge
    PASS rows, never touches durable non-PASS / merged non-PASS / unmerged PASS rows, counts
    unmatched/unknown runs, and is strictly idempotent."""
    state_dir = backfill_predicate_alignment_fixture["state_dir"]
    preserved_ids = backfill_predicate_alignment_fixture["preserved_non_pass_ids"]

    def _snapshot_outcomes() -> dict[str, tuple]:
        with feedback._conn() as c:
            rows = c.execute(
                "SELECT run_id, merged, adjudicated_verdict, durability, failure_class, notes "
                "FROM outcomes"
            ).fetchall()
        return {row[0]: row[1:] for row in rows}

    before = _snapshot_outcomes()

    # Dry-run must match exact counts and make zero mutations.
    dry = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=True)
    assert dry["changed"] == 3, dry
    assert dry["kept_non_pass"] == 6, dry
    assert dry["already_excluded"] == 1, dry
    assert dry["unmatched"] == 1, dry
    assert dry["no_outcome"] == 1, dry
    assert dry["missing_run_id"] == 1, dry
    assert _snapshot_outcomes() == before

    # First live backfill pass on throwaway DB.
    first = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert first["changed"] == 3, first
    assert first["kept_non_pass"] == 6, first
    assert first["already_excluded"] == 1, first
    assert first["unmatched"] == 1, first
    assert first["no_outcome"] == 1, first
    assert first["missing_run_id"] == 1, first
    assert first["runs_marked"] == 11, first

    after_first = _snapshot_outcomes()

    # Only the 3 unclassified merge PASS rows were excluded.
    assert after_first["r-merge-pass-durable"][2:4] == (
        "durable",
        feedback.UNPRODUCTIVE_LOCAL_ROUND,
    )
    assert after_first["r-merge-pass-pending"][2:4] == (
        "abandoned",
        feedback.UNPRODUCTIVE_LOCAL_ROUND,
    )
    assert after_first["r-merge-pass-broke"][2:4] == (
        "broke_later",
        feedback.UNPRODUCTIVE_LOCAL_ROUND,
    )

    # Every durable non-PASS, merged non-PASS, unmerged PASS, and closed-unmerged FAIL row is untouched.
    for rid in preserved_ids:
        assert after_first[rid] == before[rid], (rid, after_first[rid], before[rid])
        assert after_first[rid][3] is None, (rid, after_first[rid])

    # Pre-existing failure_class is never clobbered.
    assert after_first["r-already-classified"] == before["r-already-classified"]

    # Second pass is a strict no-op (idempotent).
    second = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert second["changed"] == 0, second
    assert second["runs_marked"] == 0, second
    assert second["already_excluded"] == 4, second
    assert second["kept_non_pass"] == 6, second
    assert second["unmatched"] == 1, second
    assert second["no_outcome"] == 1, second
    assert _snapshot_outcomes() == after_first


def test_count_scored_unproductive_durable_matches_merged_pass_predicate_only(
    backfill_predicate_alignment_fixture: dict,
):
    """Residual credit count includes only durable merged PASS rows, not other durable shapes."""
    collected = outcomes.collect_unproductive_local_loop_runs(
        backfill_predicate_alignment_fixture["state_dir"]
    )
    assert outcomes.count_scored_unproductive_durable(collected["run_ids"]) == 1
    outcomes.backfill_unproductive_local_rounds(
        backfill_predicate_alignment_fixture["state_dir"], dry_run=False
    )
    assert outcomes.count_scored_unproductive_durable(collected["run_ids"]) == 0


def test_never_ran_without_push_is_excluded_when_pr_later_merges(
    isolated_brain: Path, monkeypatch: pytest.MonkeyPatch
):
    """Terminal never-ran rounds that never pushed must not earn merge credit."""
    now = int(time.time())
    rid = "o__r_8-gemini-1"
    feedback.record_run(rid, "o/r#8", "implement", "gemini", mode="local", ts=now - 600)
    monkeypatch.setattr(
        ll,
        "run_never_ran",
        lambda *_a, **_kw: "agent exited 1 after 5s",
    )
    tick = ll.Tick(gh=None, apply=True, now=lambda: float(now), log_reader=lambda _p: "")
    state = {
        "target": "o/r#8",
        "last_ci": "FAILURE",
        "unproductive": 0,
        "rounds": [{"n": 1, "head_before": "h1", "run_id": rid}],
    }
    pr = _pr_node(head="h1", state="FAILURE")
    tick.close_round(state, state["rounds"][0], pr, {"number": 7, "body": ""}, "o/r", ll.rollup(pr))
    assert state["rounds"][0]["never_ran"]
    with feedback._conn() as c:
        meta = feedback._routing_metadata_dict(
            c.execute("SELECT routing_metadata FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
        )
    assert meta.get(ll.UNPRODUCTIVE_METADATA_KEY) is False
    outcomes.ingest_outcomes(mode="local", _state_fn=lambda _t: {"state": "MERGED"})
    with feedback._conn() as c:
        row = c.execute(
            "SELECT failure_class, merged FROM outcomes WHERE run_id=?", (rid,)
        ).fetchone()
    assert row == (feedback.UNPRODUCTIVE_LOCAL_ROUND, None)


def test_ingest_honors_unproductive_marker_written_during_pr_lookup(isolated_brain: Path):
    """Ingest re-reads routing_metadata after the PR lookup so a late marker is respected."""
    now = int(time.time())
    rid = "o__r_55-gemini-1"
    feedback.record_run(rid, "o/r#55", "implement", "gemini", mode="local", ts=now - 600)

    def _state_fn(_target: str) -> dict:
        with feedback._conn() as c:
            c.execute(
                "UPDATE runs SET routing_metadata=? WHERE run_id=?",
                (json.dumps({ll.UNPRODUCTIVE_METADATA_KEY: False}, sort_keys=True), rid),
            )
        return {"state": "MERGED", "number": 55}

    outcomes.ingest_outcomes(mode="local", _state_fn=_state_fn)
    with feedback._conn() as c:
        row = c.execute(
            "SELECT failure_class, merged FROM outcomes WHERE run_id=?", (rid,)
        ).fetchone()
    assert row == (feedback.UNPRODUCTIVE_LOCAL_ROUND, None)


def test_annotation_failure_is_visible_and_backfill_recovers(isolated_brain: Path):
    """A failed Brain annotation sets a round flag; loop state + backfill still repair the row."""
    now = int(time.time())
    state_dir = isolated_brain / "recover-loop"
    state_dir.mkdir(parents=True, exist_ok=True)
    rid = "o__r_60-gemini-1"
    feedback.record_run(rid, "o/r#60", "implement", "gemini", mode="local", ts=now - 600)
    feedback.record_outcome(
        rid, merged=True, adjudicated_verdict="PASS", durability="durable", notes="PR #60 merged"
    )
    tick = ll.Tick(
        gh=None,
        apply=True,
        now=lambda: float(now),
        log_reader=lambda _p: "",
        record_unproductive=lambda *_a, **_kw: False,
    )
    state = {
        "target": "o/r#60",
        "last_ci": "FAILURE",
        "unproductive": 0,
        "rounds": [{"n": 1, "head_before": "h1", "run_id": rid}],
    }
    pr = _pr_node(head="h1", state="FAILURE")
    tick.close_round(state, state["rounds"][0], pr, {"number": 7, "body": ""}, "o/r", ll.rollup(pr))
    assert state["rounds"][0].get("unproductive_annotation_failed") is True
    assert state["rounds"][0]["productive"] is False
    (state_dir / "o__r_60.json").write_text(
        json.dumps(
            {
                "target": "o/r#60",
                "rounds": [{"n": 1, "run_id": rid, "productive": False}],
            }
        )
    )
    assert outcomes.count_scored_unproductive_durable([rid]) == 1
    summary = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert summary["changed"] == 1
    assert outcomes.count_scored_unproductive_durable([rid]) == 0


def test_ingest_recovers_missing_unproductive_annotation_from_closed_round(
    isolated_brain: Path, monkeypatch: pytest.MonkeyPatch
):
    state_dir = isolated_brain / "ingest-recovery"
    state_dir.mkdir()
    monkeypatch.setattr(ll, "STATE_DIR", state_dir)
    rid = "o__r_60-gemini-1"
    feedback.record_run(rid, "o/r#60", "implement", "gemini", mode="local")
    ll.state_path("o/r#60").write_text(
        json.dumps(
            {
                "target": "o/r#60",
                "rounds": [
                    {
                        "n": 1,
                        "run_id": rid,
                        "closed": True,
                        "productive": False,
                        "unproductive_annotation_failed": True,
                    }
                ],
            }
        )
    )
    result = outcomes.ingest_outcomes(
        "local", _state_fn=lambda _: {"state": "MERGED", "number": 60}
    )
    assert result["details"][0]["failure_class"] == feedback.UNPRODUCTIVE_LOCAL_ROUND


def test_backfill_does_not_clobber_concurrent_failure_class(isolated_brain: Path):
    """Conditional backfill UPDATE keeps a failure_class written after the snapshot."""
    now = int(time.time())
    state_dir = isolated_brain / "concurrent-loop"
    state_dir.mkdir(parents=True, exist_ok=True)
    rid = "r-race"
    feedback.record_run(rid, "o/r#70", "implement", "gemini", mode="local", ts=now - 600)
    feedback.record_outcome(
        rid, merged=True, adjudicated_verdict="PASS", durability="durable", notes="PR #70 merged"
    )
    (state_dir / "o__r_70.json").write_text(
        json.dumps({"target": "o/r#70", "rounds": [{"n": 1, "run_id": rid, "productive": False}]})
    )
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET failure_class='transient_infra', failure_class_origin='own' "
            "WHERE run_id=?",
            (rid,),
        )
    summary = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert summary["changed"] == 0
    assert summary["already_excluded"] == 1
    with feedback._conn() as c:
        assert c.execute(
            "SELECT failure_class FROM outcomes WHERE run_id=?", (rid,)
        ).fetchone() == ("transient_infra",)


def test_deliberate_break_removing_exclusion_allows_unproductive_credit(
    isolated_brain: Path, monkeypatch: pytest.MonkeyPatch
):
    """Deliberate-break → revert: without the exclusion class, relearn_quality scores the row."""
    now = int(time.time())
    r1 = "o__r_90-gemini-1"
    r2 = "o__r_90-claude-2"
    feedback.record_run(
        r1,
        "o/r#90",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        routing_metadata={ll.UNPRODUCTIVE_METADATA_KEY: False},
    )
    feedback.record_run(r2, "o/r#90", "implement", "claude", mode="local", ts=now - 300)
    outcomes.ingest_outcomes(mode="local", _state_fn=lambda _t: {"state": "MERGED"})
    feedback.record_outcome(r2, durability="durable")
    excluded = set(feedback.LEARNING_EXCLUDED_FAILURE_CLASSES)
    monkeypatch.setattr(
        feedback,
        "LEARNING_EXCLUDED_FAILURE_CLASSES",
        frozenset(excluded - {feedback.UNPRODUCTIVE_LOCAL_ROUND}),
    )
    ver = feedback.relearn_quality({"implement": {"gemini": 0.5, "claude": 0.5}})
    weights = _route_weights(ver, "implement")
    assert weights["gemini"]["n_obs"] == 1, weights


def test_backfill_propagates_unproductive_exclusion_to_upstream_role(in_memory_brain: Path):
    """Backfill must propagate UNPRODUCTIVE_LOCAL_ROUND through lineage to accepted upstream roles.

    Regression test for #2010: the direct SQL UPDATE in `backfill_unproductive_local_rounds`
    bypassed `feedback._propagate_outcome_lineage_in_conn`, leaving `still_scored_durable == 0`
    for the worker outcome while an accepted upstream triage role kept its inherited PASS/durable
    credit and received 1 full success observation in `relearn_quality`.
    """
    now = int(time.time())
    state_dir = in_memory_brain / "lineage-backfill"
    state_dir.mkdir(parents=True, exist_ok=True)

    role_rid = "o__r_2010-role-triage"
    acting_rid = "o__r_2010-gemini-1"
    feedback.record_role_run(role_rid, "triage", "o/r#2010", "codex", ts=now - 1200)
    feedback.record_run(
        acting_rid,
        "o/r#2010",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        influenced_by_role_run_ids=[role_rid],
    )
    feedback.record_outcome(
        acting_rid,
        merged=True,
        adjudicated_verdict="PASS",
        durability="durable",
        notes="PR #2010 merged",
    )

    # Pre-backfill: the accepted upstream triage role inherited PASS/durable and scores 1 obs.
    with feedback._conn() as c:
        role_before = c.execute(
            "SELECT adjudicated_verdict, durability, failure_class FROM outcomes WHERE run_id=?",
            (role_rid,),
        ).fetchone()
    assert role_before == ("PASS", "durable", None), role_before
    ver_before = feedback.relearn_quality({"role:triage": {"codex": 0.5}})
    assert _route_weights(ver_before, "role:triage")["codex"]["n_obs"] == 1

    (state_dir / "o__r_2010.json").write_text(
        json.dumps(
            {
                "target": "o/r#2010",
                "rounds": [{"n": 1, "run_id": acting_rid, "productive": False}],
            }
        )
    )

    # Dry-run leaves both worker and upstream role untouched.
    dry = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=True)
    assert dry["changed"] == 1, dry
    assert dry["still_scored_durable"] == 1, dry
    with feedback._conn() as c:
        assert c.execute(
            "SELECT failure_class FROM outcomes WHERE run_id=?", (role_rid,)
        ).fetchone() == (None,)

    # Live backfill excludes the worker (still_scored_durable == 0) AND propagates to the role.
    summary = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert summary["changed"] == 1, summary
    assert summary["still_scored_durable"] == 0, summary
    assert "still_scored_durable 0" in summary["summary_line"], summary["summary_line"]

    ver_after = feedback.relearn_quality({"role:triage": {"codex": 0.5}})
    role_weights_after = _route_weights(ver_after, "role:triage")
    assert role_weights_after["codex"]["n_obs"] == 0, role_weights_after

    ver_classic_after = feedback.relearn({"role:triage": {"codex": 0.5}})
    assert _route_weights(ver_classic_after, "role:triage")["codex"]["n_obs"] == 0

    with feedback._conn() as c:
        acting_after = c.execute(
            "SELECT failure_class, failure_class_origin FROM outcomes WHERE run_id=?",
            (acting_rid,),
        ).fetchone()
        role_after = c.execute(
            "SELECT failure_class, failure_class_origin FROM outcomes WHERE run_id=?",
            (role_rid,),
        ).fetchone()
        events_after_first = c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0]
    assert acting_after == (feedback.UNPRODUCTIVE_LOCAL_ROUND, "own"), acting_after
    assert role_after == (feedback.UNPRODUCTIVE_LOCAL_ROUND, "inherited"), role_after

    # Second pass is strictly idempotent (no duplicate writes or completion events).
    second = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert second["changed"] == 0, second
    assert second["already_excluded"] == 1, second
    with feedback._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0] == (
            events_after_first
        )


def test_backfill_lineage_preserves_productive_peer_and_recovers_stale_role(isolated_brain: Path):
    """Lineage propagation preserves credit from a productive peer and heals pre-fix stale roles."""
    now = int(time.time())
    state_dir = isolated_brain / "lineage-edge-cases"
    state_dir.mkdir(parents=True, exist_ok=True)

    # Case 1: role influenced BOTH an unproductive round and a productive durable round.
    shared_role = "o__r_2011-role-triage"
    unprod_rid = "o__r_2011-gemini-1"
    prod_rid = "o__r_2011-claude-2"
    feedback.record_role_run(shared_role, "triage", "o/r#2011", "codex", ts=now - 1200)
    feedback.record_run(
        unprod_rid,
        "o/r#2011",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        influenced_by_role_run_ids=[shared_role],
    )
    feedback.record_run(
        prod_rid,
        "o/r#2011",
        "implement",
        "claude",
        mode="local",
        ts=now - 300,
        influenced_by_role_run_ids=[shared_role],
    )
    feedback.record_outcome(
        unprod_rid, merged=True, adjudicated_verdict="PASS", durability="durable"
    )
    feedback.record_outcome(prod_rid, merged=True, adjudicated_verdict="PASS", durability="durable")

    # Case 2: worker was already backfilled by pre-fix SQL while its sole upstream role stayed stale.
    stale_role = "o__r_2012-role-triage"
    stale_worker = "o__r_2012-gemini-1"
    feedback.record_role_run(stale_role, "triage", "o/r#2012", "claude", ts=now - 1200)
    feedback.record_run(
        stale_worker,
        "o/r#2012",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        influenced_by_role_run_ids=[stale_role],
    )
    feedback.record_outcome(
        stale_worker, merged=True, adjudicated_verdict="PASS", durability="durable"
    )
    # Simulate pre-fix direct SQL backfill that excluded stale_worker without propagating lineage.
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET failure_class=?, failure_class_origin='own' WHERE run_id=?",
            (feedback.UNPRODUCTIVE_LOCAL_ROUND, stale_worker),
        )

    (state_dir / "o__r_2011.json").write_text(
        json.dumps(
            {
                "target": "o/r#2011",
                "rounds": [
                    {"n": 1, "run_id": unprod_rid, "productive": False},
                    {"n": 2, "run_id": prod_rid, "productive": True},
                ],
            }
        )
    )
    (state_dir / "o__r_2012.json").write_text(
        json.dumps(
            {
                "target": "o/r#2012",
                "rounds": [{"n": 1, "run_id": stale_worker, "productive": False}],
            }
        )
    )

    # Dry-run must not heal stale_role.
    outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=True)
    with feedback._conn() as c:
        assert c.execute(
            "SELECT failure_class FROM outcomes WHERE run_id=?", (stale_role,)
        ).fetchone() == (None,)

    # Live run excludes unprod_rid (preserving shared_role's productive credit) and heals stale_role.
    summary = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert summary["changed"] == 1, summary
    assert summary["already_excluded"] == 1, summary
    assert summary["still_scored_durable"] == 0, summary

    with feedback._conn() as c:
        assert c.execute(
            "SELECT failure_class FROM outcomes WHERE run_id=?", (shared_role,)
        ).fetchone() == (None,)
        assert c.execute(
            "SELECT failure_class, failure_class_origin FROM outcomes WHERE run_id=?",
            (stale_role,),
        ).fetchone() == (feedback.UNPRODUCTIVE_LOCAL_ROUND, "inherited")
        events_after = c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0]

    ver = feedback.relearn_quality({"role:triage": {"codex": 0.5, "claude": 0.5}})
    weights = _route_weights(ver, "role:triage")
    assert weights["codex"]["n_obs"] == 1, weights
    assert weights["claude"]["n_obs"] == 0, weights

    # Next pass is a strict no-op for both cases.
    outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    with feedback._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0] == events_after


def test_deliberate_break_bypassing_lineage_propagation_leaves_role_credit(
    isolated_brain: Path, monkeypatch: pytest.MonkeyPatch
):
    """Deliberate-break: bypassing lineage propagation in backfill reproduces #2010."""
    now = int(time.time())
    state_dir = isolated_brain / "deliberate-break-lineage"
    state_dir.mkdir(parents=True, exist_ok=True)

    role_rid = "o__r_2013-role-triage"
    acting_rid = "o__r_2013-gemini-1"
    feedback.record_role_run(role_rid, "triage", "o/r#2013", "codex", ts=now - 1200)
    feedback.record_run(
        acting_rid,
        "o/r#2013",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        influenced_by_role_run_ids=[role_rid],
    )
    feedback.record_outcome(
        acting_rid,
        merged=True,
        adjudicated_verdict="PASS",
        durability="durable",
        notes="PR #2013 merged",
    )
    (state_dir / "o__r_2013.json").write_text(
        json.dumps(
            {
                "target": "o/r#2013",
                "rounds": [{"n": 1, "run_id": acting_rid, "productive": False}],
            }
        )
    )

    monkeypatch.setattr(feedback, "_propagate_outcome_lineage_in_conn", lambda _c, _rid: 0)
    summary = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert summary["still_scored_durable"] == 0, summary
    assert "still_scored_durable 0" in summary["summary_line"], summary["summary_line"]
    ver = feedback.relearn_quality({"role:triage": {"codex": 0.5}})
    weights = _route_weights(ver, "role:triage")
    assert weights["codex"]["n_obs"] == 1, weights


def test_backfill_stale_role_check_matches_propagation_guards(isolated_brain: Path):
    """Stale-role recovery skips non-role source runs (idempotent) and heals non-excluded classes."""
    now = int(time.time())
    state_dir = isolated_brain / "stale-role-guards"
    state_dir.mkdir(parents=True, exist_ok=True)

    # Case 1: accepted role-typed edge whose source_run_id is NOT a role run (role_name IS NULL).
    non_role_src = "o__r_2014-non-role"
    worker_non_role = "o__r_2014-gemini-1"
    feedback.record_run(non_role_src, "o/r#2014", "implement", "codex", mode="local", ts=now - 1200)
    feedback.record_outcome(
        non_role_src, merged=True, adjudicated_verdict="PASS", durability="durable"
    )
    feedback.record_run(
        worker_non_role, "o/r#2014", "implement", "gemini", mode="local", ts=now - 600
    )
    feedback.record_outcome(
        worker_non_role,
        merged=True,
        adjudicated_verdict="PASS",
        durability="durable",
        failure_class=feedback.UNPRODUCTIVE_LOCAL_ROUND,
    )
    with feedback._conn() as c:
        feedback._record_influence_edge_in_conn(
            c,
            target_run_id=worker_non_role,
            influence_type="role",
            influence_id=non_role_src,
            source_run_id=non_role_src,
            accepted=True,
            allow_unlinked=True,
        )

    # Case 2: real upstream role with a non-excluded failure_class still scored by relearn_quality.
    non_excl_role = "o__r_2015-role-triage"
    worker_non_excl = "o__r_2015-gemini-1"
    feedback.record_role_run(non_excl_role, "triage", "o/r#2015", "claude", ts=now - 1200)
    feedback.record_run(
        worker_non_excl,
        "o/r#2015",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        influenced_by_role_run_ids=[non_excl_role],
    )
    feedback.record_outcome(
        worker_non_excl, merged=True, adjudicated_verdict="PASS", durability="durable"
    )
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET failure_class=?, failure_class_origin='own' WHERE run_id=?",
            (feedback.UNPRODUCTIVE_LOCAL_ROUND, worker_non_excl),
        )
        c.execute(
            "UPDATE outcomes SET failure_class='non_excluded_tag' WHERE run_id=?",
            (non_excl_role,),
        )

    (state_dir / "o__r_2014.json").write_text(
        json.dumps(
            {
                "target": "o/r#2014",
                "rounds": [{"n": 1, "run_id": worker_non_role, "productive": False}],
            }
        )
    )
    (state_dir / "o__r_2015.json").write_text(
        json.dumps(
            {
                "target": "o/r#2015",
                "rounds": [{"n": 1, "run_id": worker_non_excl, "productive": False}],
            }
        )
    )

    # Pre-backfill: non_excluded_tag is not in LEARNING_EXCLUDED_FAILURE_CLASSES, so claude scores.
    ver_before = feedback.relearn_quality({"role:triage": {"claude": 0.5}})
    assert _route_weights(ver_before, "role:triage")["claude"]["n_obs"] == 1

    # First backfill heals non_excl_role and does not touch non_role_src.
    outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    ver_after = feedback.relearn_quality({"role:triage": {"claude": 0.5}})
    assert _route_weights(ver_after, "role:triage")["claude"]["n_obs"] == 0
    with feedback._conn() as c:
        assert c.execute(
            "SELECT failure_class, failure_class_origin FROM outcomes WHERE run_id=?",
            (non_excl_role,),
        ).fetchone() == (feedback.UNPRODUCTIVE_LOCAL_ROUND, "inherited")
        assert c.execute(
            "SELECT failure_class FROM outcomes WHERE run_id=?",
            (non_role_src,),
        ).fetchone() == (None,)
        prop_ts_after_first = c.execute(
            "SELECT propagated_ts FROM influence_edges WHERE target_run_id=?",
            (worker_non_role,),
        ).fetchone()[0]
        events_after_first = c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0]

    # Second pass must not re-propagate non_role_src's edge or emit extra completion events.
    outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    with feedback._conn() as c:
        assert (
            c.execute(
                "SELECT propagated_ts FROM influence_edges WHERE target_run_id=?",
                (worker_non_role,),
            ).fetchone()[0]
            == prop_ts_after_first
        )
        assert c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0] == (
            events_after_first
        )


def test_backfill_stale_role_heals_stale_durability_and_whitespace_class(isolated_brain: Path):
    """Stale-role recovery heals inherited durability drift and non-exact excluded tags."""
    now = int(time.time())
    state_dir = isolated_brain / "stale-role-durability-and-whitespace"
    state_dir.mkdir(parents=True, exist_ok=True)

    # Case 1: role influenced a pre-fix-backfilled unproductive durable round AND a pending peer.
    # Pre-fix direct SQL left the role with durability='durable' from the unproductive round.
    peer_role = "o__r_2016-role-triage"
    unprod_worker = "o__r_2016-gemini-1"
    pending_peer = "o__r_2016-claude-2"
    feedback.record_role_run(peer_role, "triage", "o/r#2016", "codex", ts=now - 1200)
    feedback.record_run(
        unprod_worker,
        "o/r#2016",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        influenced_by_role_run_ids=[peer_role],
    )
    feedback.record_run(
        pending_peer,
        "o/r#2016",
        "implement",
        "claude",
        mode="local",
        ts=now - 300,
        influenced_by_role_run_ids=[peer_role],
    )
    feedback.record_outcome(
        unprod_worker, merged=True, adjudicated_verdict="PASS", durability="durable"
    )
    feedback.record_outcome(pending_peer, merged=True, durability="pending")
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET failure_class=?, failure_class_origin='own' WHERE run_id=?",
            (feedback.UNPRODUCTIVE_LOCAL_ROUND, unprod_worker),
        )
        assert c.execute(
            "SELECT durability FROM outcomes WHERE run_id=?", (peer_role,)
        ).fetchone() == ("durable",)

    # Case 2: role carries a whitespace-padded excluded class that relearn_quality still scores.
    padded_role = "o__r_2017-role-triage"
    padded_worker = "o__r_2017-gemini-1"
    feedback.record_role_run(padded_role, "triage", "o/r#2017", "claude", ts=now - 1200)
    feedback.record_run(
        padded_worker,
        "o/r#2017",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        influenced_by_role_run_ids=[padded_role],
    )
    feedback.record_outcome(
        padded_worker, merged=True, adjudicated_verdict="PASS", durability="durable"
    )
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET failure_class=?, failure_class_origin='own' WHERE run_id=?",
            (feedback.UNPRODUCTIVE_LOCAL_ROUND, padded_worker),
        )
        c.execute(
            "UPDATE outcomes SET failure_class=? WHERE run_id=?",
            (f" {feedback.UNPRODUCTIVE_LOCAL_ROUND} ", padded_role),
        )

    (state_dir / "o__r_2016.json").write_text(
        json.dumps(
            {
                "target": "o/r#2016",
                "rounds": [
                    {"n": 1, "run_id": unprod_worker, "productive": False},
                    {"n": 2, "run_id": pending_peer, "productive": True},
                ],
            }
        )
    )
    (state_dir / "o__r_2017.json").write_text(
        json.dumps(
            {
                "target": "o/r#2017",
                "rounds": [{"n": 1, "run_id": padded_worker, "productive": False}],
            }
        )
    )

    # Pre-backfill: both roles still score (peer_role via stale PASS/durable, padded_role via
    # whitespace-padded exclusion class that _has_outcome_evidence does not treat as excluded).
    ver_before = feedback.relearn_quality({"role:triage": {"codex": 0.5, "claude": 0.5}})
    weights_before = _route_weights(ver_before, "role:triage")
    assert weights_before["codex"]["n_obs"] == 1, weights_before
    assert weights_before["claude"]["n_obs"] == 1, weights_before

    # First backfill clears peer_role's stale PASS/durable to pending/None and canonicalizes
    # padded_role so neither role earns any observation in relearn_quality.
    outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    ver_after = feedback.relearn_quality({"role:triage": {"codex": 0.5, "claude": 0.5}})
    weights_after = _route_weights(ver_after, "role:triage")
    assert weights_after["codex"]["n_obs"] == 0, weights_after
    assert weights_after["claude"]["n_obs"] == 0, weights_after
    with feedback._conn() as c:
        assert c.execute(
            "SELECT adjudicated_verdict, durability, failure_class FROM outcomes WHERE run_id=?",
            (peer_role,),
        ).fetchone() == (None, "pending", None)
        assert c.execute(
            "SELECT failure_class, failure_class_origin FROM outcomes WHERE run_id=?",
            (padded_role,),
        ).fetchone() == (feedback.UNPRODUCTIVE_LOCAL_ROUND, "inherited")
        events_after_first = c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0]

    # Second pass is strictly idempotent.
    outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    with feedback._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0] == (
            events_after_first
        )


def test_backfill_clears_inherited_verdict_when_role_falls_back_to_pending_peer(
    isolated_brain: Path,
):
    """Lineage replacement clears stale PASS/verifier verdicts when a pending peer wins aggregate."""
    now = int(time.time())
    state_dir = isolated_brain / "pending-peer-verdict-clear"
    state_dir.mkdir(parents=True, exist_ok=True)

    # Case 1: Live first-time backfill where role influenced an unproductive PASS/durable round
    # and a pending unadjudicated peer.
    live_role = "o__r_2018-role-triage"
    live_unprod = "o__r_2018-gemini-1"
    live_pending = "o__r_2018-claude-2"
    feedback.record_role_run(live_role, "triage", "o/r#2018", "codex", ts=now - 1200)
    feedback.record_run(
        live_unprod,
        "o/r#2018",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        influenced_by_role_run_ids=[live_role],
    )
    feedback.record_run(
        live_pending,
        "o/r#2018",
        "implement",
        "claude",
        mode="local",
        ts=now - 300,
        influenced_by_role_run_ids=[live_role],
    )
    feedback.record_outcome(
        live_unprod,
        merged=True,
        verifier_verdict="PASS",
        adjudicated_verdict="PASS",
        ci_status="success",
        durability="durable",
    )
    feedback.record_outcome(live_pending, merged=True, durability="pending")

    # Case 2: Already-backfilled unproductive round whose role still holds stale adjudicated_verdict
    # even though its durability already matches the pending peer ('pending').
    stale_verdict_role = "o__r_2019-role-triage"
    stale_verdict_unprod = "o__r_2019-gemini-1"
    stale_verdict_pending = "o__r_2019-claude-2"
    feedback.record_role_run(stale_verdict_role, "triage", "o/r#2019", "claude", ts=now - 1200)
    feedback.record_run(
        stale_verdict_unprod,
        "o/r#2019",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        influenced_by_role_run_ids=[stale_verdict_role],
    )
    feedback.record_run(
        stale_verdict_pending,
        "o/r#2019",
        "implement",
        "claude",
        mode="local",
        ts=now - 300,
        influenced_by_role_run_ids=[stale_verdict_role],
    )
    feedback.record_outcome(
        stale_verdict_unprod,
        merged=True,
        adjudicated_verdict="PASS",
        durability="pending",
    )
    feedback.record_outcome(stale_verdict_pending, merged=True, durability="pending")
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET failure_class=?, failure_class_origin='own', "
            "durability='abandoned' WHERE run_id=?",
            (feedback.UNPRODUCTIVE_LOCAL_ROUND, stale_verdict_unprod),
        )
        assert c.execute(
            "SELECT adjudicated_verdict, durability FROM outcomes WHERE run_id=?",
            (stale_verdict_role,),
        ).fetchone() == ("PASS", "pending")

    (state_dir / "o__r_2018.json").write_text(
        json.dumps(
            {
                "target": "o/r#2018",
                "rounds": [
                    {"n": 1, "run_id": live_unprod, "productive": False},
                    {"n": 2, "run_id": live_pending, "productive": True},
                ],
            }
        )
    )
    (state_dir / "o__r_2019.json").write_text(
        json.dumps(
            {
                "target": "o/r#2019",
                "rounds": [
                    {"n": 1, "run_id": stale_verdict_unprod, "productive": False},
                    {"n": 2, "run_id": stale_verdict_pending, "productive": True},
                ],
            }
        )
    )

    ver_before = feedback.relearn_quality({"role:triage": {"codex": 0.5, "claude": 0.5}})
    weights_before = _route_weights(ver_before, "role:triage")
    assert weights_before["codex"]["n_obs"] == 1, weights_before
    assert weights_before["claude"]["n_obs"] == 1, weights_before

    summary = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert summary["changed"] == 1, summary
    assert summary["already_excluded"] == 1, summary
    assert summary["still_scored_durable"] == 0, summary

    ver_after = feedback.relearn_quality({"role:triage": {"codex": 0.5, "claude": 0.5}})
    weights_after = _route_weights(ver_after, "role:triage")
    assert weights_after["codex"]["n_obs"] == 0, weights_after
    assert weights_after["claude"]["n_obs"] == 0, weights_after

    with feedback._conn() as c:
        assert c.execute(
            "SELECT verifier_verdict, adjudicated_verdict, merged, ci_status, durability, "
            "failure_class FROM outcomes WHERE run_id=?",
            (live_role,),
        ).fetchone() == (None, None, 1, None, "pending", None)
        assert c.execute(
            "SELECT verifier_verdict, adjudicated_verdict, merged, ci_status, durability, "
            "failure_class FROM outcomes WHERE run_id=?",
            (stale_verdict_role,),
        ).fetchone() == (None, None, 1, None, "pending", None)
        latest_outcome_event = c.execute(
            "SELECT status, payload_json FROM completion_events "
            "WHERE run_id=? AND phase='outcome' ORDER BY rowid DESC LIMIT 1",
            (live_role,),
        ).fetchone()
        assert latest_outcome_event is not None
        assert latest_outcome_event[0] == "recorded", latest_outcome_event
        assert json.loads(latest_outcome_event[1])["verification"] == {
            "verifier_verdict": None,
            "adjudicated_verdict": None,
        }
        events_after_first = c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0]

    # Second pass is strictly idempotent.
    outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    with feedback._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0] == (
            events_after_first
        )


def test_backfill_clears_stale_durability_checked_ts_when_peer_durability_is_null(
    isolated_brain: Path,
):
    """When role lineage falls back to a peer with NULL durability, stale checked_ts is cleared."""
    now = int(time.time())
    state_dir = isolated_brain / "null-durability-peer"
    state_dir.mkdir(parents=True, exist_ok=True)

    role_rid = "o__r_2020-role-triage"
    unprod_rid = "o__r_2020-gemini-1"
    null_dur_peer = "o__r_2020-claude-2"
    feedback.record_role_run(role_rid, "triage", "o/r#2020", "codex", ts=now - 1200)
    feedback.record_run(
        unprod_rid,
        "o/r#2020",
        "implement",
        "gemini",
        mode="local",
        ts=now - 600,
        influenced_by_role_run_ids=[role_rid],
    )
    feedback.record_run(
        null_dur_peer,
        "o/r#2020",
        "implement",
        "claude",
        mode="local",
        ts=now - 300,
        influenced_by_role_run_ids=[role_rid],
    )
    feedback.record_outcome(
        unprod_rid,
        merged=True,
        adjudicated_verdict="PASS",
        durability="durable",
    )
    # Seed a peer outcome row whose durability is explicitly NULL (unchecked).
    with feedback._conn() as c:
        c.execute(
            "INSERT INTO outcomes (run_id, merged, durability, durability_checked_ts) "
            "VALUES (?, 1, NULL, NULL)",
            (null_dur_peer,),
        )
        before_role = c.execute(
            "SELECT adjudicated_verdict, durability, durability_checked_ts "
            "FROM outcomes WHERE run_id=?",
            (role_rid,),
        ).fetchone()
    assert before_role[0] == "PASS", before_role
    assert before_role[1] == "durable", before_role
    assert before_role[2] is not None, before_role

    (state_dir / "o__r_2020.json").write_text(
        json.dumps(
            {
                "target": "o/r#2020",
                "rounds": [
                    {"n": 1, "run_id": unprod_rid, "productive": False},
                    {"n": 2, "run_id": null_dur_peer, "productive": True},
                ],
            }
        )
    )

    summary = outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    assert summary["changed"] == 1, summary
    assert summary["still_scored_durable"] == 0, summary

    ver_after = feedback.relearn_quality({"role:triage": {"codex": 0.5}})
    assert _route_weights(ver_after, "role:triage")["codex"]["n_obs"] == 0

    with feedback._conn() as c:
        after_role = c.execute(
            "SELECT adjudicated_verdict, durability, durability_checked_ts, failure_class "
            "FROM outcomes WHERE run_id=?",
            (role_rid,),
        ).fetchone()
        assert after_role == (None, "pending", None, None), after_role
        latest_event = c.execute(
            "SELECT payload_json FROM completion_events "
            "WHERE run_id=? AND phase='outcome' ORDER BY rowid DESC LIMIT 1",
            (role_rid,),
        ).fetchone()
        assert latest_event is not None
        assert json.loads(latest_event[0])["durability"] == {
            "status": "pending",
            "checked_ts": None,
        }
        events_after = c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0]

    # Second pass is strictly idempotent.
    outcomes.backfill_unproductive_local_rounds(state_dir, dry_run=False)
    with feedback._conn() as c:
        assert c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0] == events_after
