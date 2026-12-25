"""Value-chain rows whose consumer acts through records, not through an edge naming the capability.

feedback-store, completion-event-lineage and research-scheduler read `acted_on` from influence edges
naming them, and nothing names them: on 2026-12-13 all three printed acted_on 0 while the router
ranked 2,512 runs from the store's weights, 4,444 runs' lineage anchored capability edges, and 34
launched experiments fed the quality learner. These tests pin the readers that count those acts.
"""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

import capabilities
import feedback
import router
import value_chain_monitor as monitor

T0 = 1_797_100_000  # 2026-12-12
NOW = T0 + 60


@pytest.fixture
def brain(monkeypatch, tmp_path):
    db_path = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db_path)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(time, "time", lambda: float(T0))
    ledger = tmp_path / "capabilities.json"
    capabilities.load(ledger)
    monkeypatch.setattr(capabilities, "REG", ledger)
    return ledger, db_path


def _row(ledger, db_path, cid: str) -> dict:
    inputs = monitor._brain(db_path, NOW - monitor.WINDOW_DAYS * 86400, NOW)
    section = monitor.report(now=NOW, path=ledger, env={}, inputs=inputs)
    return next(r for r in section["rows"] if r["capability"] == cid)


def _routed(run_id: str, n_obs: int, *, role_name: str | None = None) -> None:
    feedback.record_run(
        run_id,
        f"o/r#{run_id}",
        "implement",
        "codex",
        mode="local",
        pr_number=7,
        role_name=role_name,
        routing_metadata={
            "route_decision": {
                "chosen": "codex",
                "policy": "posterior*pacing",
                "learned_n_obs": n_obs,
            }
        },
    )


def test_feedback_store_is_acted_on_when_the_router_ranks_from_its_weights(brain):
    """Break demo: count every recorded decision (drop the n_obs test) and acted_on reads 2."""
    ledger, db_path = brain
    _routed("learned", 12)
    feedback.record_outcome("learned", adjudicated_verdict="PASS", merged=1, durability="durable")
    _routed("prior-only", 0)  # ranked with no observations for the chosen agent: not the store
    feedback.record_outcome(
        "prior-only", adjudicated_verdict="PASS", merged=1, durability="durable"
    )
    feedback.record_run("unrouted", "o/r#9", "implement", "codex", mode="local")

    row = _row(ledger, db_path, monitor.FEEDBACK_STORE_CAPABILITY)
    assert row["acted_on"] == 1, row
    assert row["outcome"] == 1 and row["outcome_success"] == 1, row
    assert row["acted_on_scope"] == monitor.CONSUMER_ACT_SCOPES[monitor.FEEDBACK_STORE_CAPABILITY]
    index, _ = monitor.acted_on_index(db_path, NOW, [monitor.FEEDBACK_STORE_CAPABILITY])
    assert index == {monitor.FEEDBACK_STORE_CAPABILITY: 1}


def test_feedback_store_acts_stay_open_until_the_outcome_is_judged(brain):
    ledger, db_path = brain
    _routed("pending", 3)
    feedback.record_outcome("pending", adjudicated_verdict="PASS", merged=1, durability="pending")
    row = _row(ledger, db_path, monitor.FEEDBACK_STORE_CAPABILITY)
    assert row["acted_on"] == 1 and row["outcome"] == 0, row
    assert row["outcome_awaiting_sweep"] == 1, row


def test_a_judge_offloads_held_verdict_is_never_a_merges_only_outcome(brain):
    """2026-12-13: feedback-store read `outcome 275, success 0` because every outcome it had was a
    lane-judge offload graded by review_outcomes (durable PASS, never merged), counted at the
    merges-only step a run that never merges cannot pass. Such a run is scored by its verdict
    (`outcome_no_merge`); a merge-path run beside it still reaches `outcome` and `success`.
    Break demo: restore the `unjudged` condition in capability_effectiveness._classify and this
    reads outcome 3, success 1, no_merge 0."""
    ledger, db_path = brain
    for run_id, verdict, durability in (
        ("offload:gemini:1", "PASS", "durable"),
        ("offload:gemini:2", "FAIL", "broke_later"),
    ):
        feedback.record_run(
            run_id,
            "offload:/x/opener-core",
            "review",
            "gemini",
            mode="offload",
            routing_metadata={
                "route_decision": {
                    "chosen": "gemini",
                    "learned_bucket": "review",
                    "learned_n_obs": 125,
                }
            },
        )
        feedback.record_outcome(run_id, adjudicated_verdict=verdict, durability=durability)
    _routed("merged", 12)
    feedback.record_outcome("merged", adjudicated_verdict="PASS", merged=1, durability="durable")

    row = _row(ledger, db_path, monitor.FEEDBACK_STORE_CAPABILITY)
    assert row["acted_on"] == 3, row
    assert (row["outcome"], row["outcome_success"], row["outcome_no_merge"]) == (1, 1, 2), row


def test_lineage_is_acted_on_once_per_run_its_event_anchors(brain):
    """Two accepted edges onto one run with an event count once; an edge with no event does not."""
    ledger, db_path = brain
    feedback.record_run(
        "anchored",
        "o/r#1",
        "implement",
        "gemini",
        mode="local",
        pr_number=1,
        capability_ids=["agy-runtime-isolation", "repo-playbook"],
        capability_version_ids=["capability-version:a", "capability-version:b"],
    )
    feedback.record_outcome("anchored", adjudicated_verdict="PASS", merged=1, durability="durable")
    edges = monitor._brain(db_path, NOW - monitor.WINDOW_DAYS * 86400, NOW)["edges"]
    anchored = [e for e in edges if e["target_run_id"] == "anchored"]
    assert len(anchored) >= 2 and all(e["target_event_id"] for e in anchored), anchored

    unanchored = {**anchored[0], "target_run_id": "bare", "target_event_id": None}
    acts = monitor._lineage_anchored_runs(edges + [unanchored])
    assert [a["target_run_id"] for a in acts] == ["anchored"], acts
    assert monitor._lineage_anchored_runs(None) is None  # unread edges: unmeasured, never zero

    row = _row(ledger, db_path, monitor.LINEAGE_CAPABILITY)
    assert row["acted_on"] == 1 and row["outcome_success"] == 1, row


def _experiment(con: sqlite3.Connection, exp_id: str, task_type: str, agent: str, ts: int) -> None:
    con.execute(
        "INSERT INTO runs (run_id, ts, target, task_type, agent, mode, experiment_id, assignment, "
        "routing_metadata) VALUES (?,?,?,?,?,?,?,?,?)",
        (
            f"{exp_id}:{agent}",
            ts,
            "o/r#5",
            task_type,
            agent,
            "full",
            exp_id,
            "experimental",
            json.dumps({"experiment_member_id": f"m-{agent}"}),
        ),
    )
    con.execute(
        "INSERT INTO evaluations_v2 (experiment_id, implementer_arm_id, implementer_member_id, "
        "implementation_agent, evaluator_id, evaluator_agent, score, ts) VALUES (?,?,?,?,?,?,?,?)",
        (exp_id, f"arm-{agent}", f"m-{agent}", agent, "judge", "vibe", 7.0, ts + 60),
    )


def test_research_scheduler_launch_is_acted_on_when_the_learner_scores_it(brain, monkeypatch):
    """A launch whose arm carries an evaluation is acted on; it succeeds only where the learner
    held fewer than PRIOR_STRENGTH observations of that cell at launch."""
    # Retired 2026-12-25, so its row is reported only once restored.
    monkeypatch.delitem(monitor.capabilities.DECLARED_RETIREMENTS, "research-scheduler")
    ledger, db_path = brain
    feedback.record_run("seed", "o/r#0", "implement", "codex")  # creates the schema
    with sqlite3.connect(db_path) as con:
        con.execute(
            "INSERT INTO route_weights (version, ts, task_type, agent, n_obs) VALUES "
            "(1, ?, 'implement', 'codex', 400), (1, ?, 'polish', 'codex', 2)",
            (T0 - 7200, T0 - 7200),
        )
        _experiment(con, "exp-known", "implement", "codex", T0 - 3600)
        _experiment(con, "exp-starved", "polish", "codex", T0 - 3600)
    scored = monitor._scored_experiments(
        sqlite3.connect(db_path), NOW - monitor.WINDOW_DAYS * 86400, NOW
    )
    assert scored == {
        "exp-known": {"under_observed": False},
        "exp-starved": {"under_observed": True},
    }
    chain = monitor.research_scheduler_chain(
        ["exp-known", "exp-starved", "exp-unscored", "exp-known"], scored
    )
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (2, 2, 1), chain
    assert monitor.research_scheduler_chain(["exp-known"], None)["acted_on"] is None

    data = json.loads(ledger.read_text())
    caps = data.get("capabilities", data)
    caps[monitor.RESEARCH_SCHEDULER_CAPABILITY]["status"] = "wired"  # the fixture seeded it retired
    caps[monitor.RESEARCH_SCHEDULER_CAPABILITY].setdefault("event_history", []).extend(
        [
            {"type": "success", "ref": exp, "timestamp": T0 - 3000}
            for exp in ("exp-known", "exp-starved", "exp-unscored")
        ]
    )
    ledger.write_text(json.dumps(data))
    row = _row(ledger, db_path, monitor.RESEARCH_SCHEDULER_CAPABILITY)
    assert (row["acted_on"], row["outcome_success"]) == (2, 1), row
    index, _ = monitor.acted_on_index(db_path, NOW, [monitor.RESEARCH_SCHEDULER_CAPABILITY])
    assert index == {monitor.RESEARCH_SCHEDULER_CAPABILITY: 2}


def test_every_router_pick_records_the_learned_observations_it_was_ranked_by():
    """select_agent carries the chosen agent's learned n_obs; route_decision_record keeps it on a
    decision it records, and never records a decision for it alone (comparative-tilt's population).
    """
    pick = {"agent": "codex", "route_source": "route_weights", "learned_n_obs": 9}
    assert router.route_decision_record(pick) is None
    drawn = {**pick, "pacing_decision": {"policy": "posterior*pacing"}}
    assert router.route_decision_record(drawn)["learned_n_obs"] == 9
    role = {**pick, "learned_bucket": "review"}
    assert router.route_decision_record(role)["learned_bucket"] == "review"
