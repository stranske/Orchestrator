"""A lane start's router exploration reaches exploration_review (2026-12-07).

The lanes ask `router.choose_mode` for the agent, then start it with `dispatcher delegate --agent`,
so the run is a caller pin and the router's pick travels as `route_decision`. Exploration skips the
pacing draw, and `route_decision_record` returned None for a pick with no pacing draw, so every
explored lane pick left no trace: 0 exploration runs in 120 days of ~2,700 router-chosen starts,
and the thompson-hybrid evidence gate (30 outcome-bearing exploration runs per mode) could never
fill. A caller pin without the router's decision still never credits the router.
"""

from __future__ import annotations

import json
import random

import exploration_review
import feedback
import router
import value_chain_monitor


def _neutral():
    return exploration_review._neutral_capacity()


def test_an_explored_pick_keeps_its_exploration_in_the_decision_record(monkeypatch):
    monkeypatch.setenv("ORCH_EXPLORATION_MODE", "epsilon-greedy")
    pick = router.select_agent("implement", _neutral(), exploration_rate=1.0, rng=random.Random(7))
    assert pick and pick["exploration"] is True, pick
    record = router.route_decision_record(pick)
    assert record is not None, "an exploration pick is a decision; it must be recorded"
    assert record["chosen"] == pick["agent"]
    assert record["exploration"] is True
    assert record["exploration_mode"] == pick["exploration_mode"] == "epsilon-greedy"


def test_an_unexplored_pick_without_a_draw_still_records_nothing():
    pick = {"agent": "codex", "exploration": False, "route_source": "route_weights"}
    assert router.route_decision_record(pick) is None


def test_the_thompson_mode_name_travels_with_the_record(monkeypatch):
    monkeypatch.setenv("ORCH_EXPLORATION_MODE", "thompson-hybrid")
    pick = router.select_agent(
        "implement", _neutral(), exploration_rate=1.0, rng=random.Random(3), simulate=True
    )
    assert pick and pick["exploration"] is True, pick
    assert router.route_decision_record(pick)["exploration_mode"] == "thompson-hybrid"


def _run(run_id, agent, metadata):
    feedback.record_run(run_id, f"o/r#{run_id}", "implement", agent, routing_metadata=metadata)
    feedback.record_outcome(run_id, adjudicated_verdict="PASS", merged=True, durability="durable")


def test_exploration_review_counts_a_lane_start_the_router_explored(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    explored = {"chosen": "codex", "route_source": "route_weights", "policy": None}
    explored |= {"exploration": True, "exploration_mode": "thompson-hybrid"}
    _run("lane-explored", "codex", {"source": "caller_pinned", "route_decision": explored})
    exploited = {"chosen": "codex", "route_source": "route_weights", "policy": "posterior*pacing"}
    _run("lane-exploited", "codex", {"source": "caller_pinned", "route_decision": exploited})
    # The caller overrode the router (decision names another agent): never the router's.
    _run("lane-overridden", "gemini", {"source": "caller_pinned", "route_decision": explored})
    # A caller pin with no router decision at all: the caller's choice.
    _run("lane-pinned", "codex", {"source": "caller_pinned", "exploration": True})
    _run("dispatch", "cursor", {"source": "router_assignment", "exploration": True})
    evidence = exploration_review._recorded_exploration_evidence()
    assert evidence["router_decision_runs"] == 3, evidence
    assert evidence["exploration_runs"] == 2, evidence
    modes = {row["mode"]: row["outcome_runs"] for row in evidence["mode_counts"]}
    assert modes == {"thompson-hybrid": 1, "epsilon-greedy": 1}, modes


def test_an_explored_lane_start_is_not_comparative_tilt_demand():
    """Exploration skips pacing and the comparative tilt with it; its new record must not inflate
    comparative-tilt's situation count (value_chain_monitor counts runs carrying a decision)."""
    exploit = {"chosen": "codex", "route_source": "route_weights", "policy": "posterior*pacing"}
    explore = {"chosen": "codex", "route_source": "route_weights", "policy": None}
    explore |= {"exploration": True, "exploration_mode": "epsilon-greedy"}
    runs = [
        {
            "mode": "local",
            "task_type": "implement",
            "agent": "codex",
            "routing_metadata": json.dumps({"source": "caller_pinned", "route_decision": d}),
        }
        for d in (exploit, explore)
    ]
    assert value_chain_monitor._comparative_tilt_counts(runs)["demand"] == 1
