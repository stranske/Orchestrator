"""Orchestrator#1820: hunger must not seat an agent whose spare seat is production-reserved.

Uses the real mechanical route table and capacity tier policy; only route-cell ages are stubbed.
"""

import random
import sqlite3
import time

import pytest

import experiment_producer as producer
import research_scheduler
import router

NOW = float(int(time.time()))
DAY = 86400
BODY = "## Tasks\n- [ ] x\n\n## Acceptance Criteria\n- [ ] `pytest tests/test_x.py` passes\n"


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_EXPERIMENT_PRODUCER", "1")
    monkeypatch.setenv("ORCH_EXPERIMENT_TRIAL_END", "0")
    monkeypatch.setenv("ORCH_CAPABILITIES_PATH", str(tmp_path / "capabilities.json"))


def _mechanical_cap():
    agents = [e["agent"] for e in router.ROUTE_TABLE["mechanical"]["agents"]]
    return {"agents": {a: {"state": "ok"} for a in agents}}


def _starved_brain():
    """mechanical/claude routed-starved; vibe has no recent production run."""
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE route_weights (version INTEGER, ts INTEGER, task_type TEXT, agent TEXT, "
        "n_obs INTEGER)"
    )
    db.execute(
        "CREATE TABLE runs (run_id TEXT, task_type TEXT, agent TEXT, role_name TEXT, ts INTEGER)"
    )
    db.executemany(
        "INSERT INTO route_weights VALUES (2, ?, 'mechanical', ?, ?)",
        [(NOW - DAY, "claude", 7), (NOW - DAY, "vibe", 0), (NOW - DAY, "cursor", 42)],
    )
    db.executemany(
        "INSERT INTO runs VALUES (?, 'mechanical', ?, NULL, ?)",
        [
            ("r1", "claude", NOW - 10 * DAY),
            ("r2", "vibe", NOW - (research_scheduler.ROUTED_WINDOW_DAYS + 1) * DAY),
        ],
    )
    return db


def test_reserved_mechanical_experiment_launches_when_claude_spare_is_production_reserved(
    monkeypatch,
):
    cap = _mechanical_cap()
    spare = research_scheduler.spare_capacity(research_scheduler.capacity_state_from_snapshot(cap))
    assert spare.get("claude") == research_scheduler.TIER_SPARE["metered"]

    mech_agents = list(cap["agents"])
    monkeypatch.setattr(
        producer,
        "route_cells",
        lambda tasks, agents, **k: [
            {"task_type": "mechanical", "agent": a, "age_days": 2}
            for a in agents
            if a in mech_agents
        ],
    )

    item = {
        "target": "o/r#1820",
        "task_type": "mechanical",
        "lane": "opener",
        "labels": [producer.RESERVED],
        "body": BODY,
    }
    kwargs = dict(
        learned={"mechanical": {a: {"rank": i} for i, a in enumerate(mech_agents)}},
        claimed_targets=set(),
        excluded_targets=set(),
        production_reserve={"claude": spare["claude"]},
        rng=random.Random(0),
        conn=_starved_brain(),
    )
    plan = producer.build_plan([item], cap, **kwargs)
    assert plan["planned"], plan.get("skipped")
    job = plan["planned"][0]
    assert "claude" not in job["arms"]
    assert all(v == "ok" for v in job["pools"].values())
    draw = producer.draw(
        NOW,
        NOW - 3600,
        2,
        0,
        random.Random(0),
        pools=job["pools"],
        force=True,
    )
    assert draw["fire"] is True and draw["reason"] == "reserved"


def test_active_tick_launches_reserved_mechanical_target_without_claude(tmp_path, monkeypatch):
    """The real tick path: build_plan and cadence_draw stay real, so a planned arm on a
    production-reserved seat would make the cadence draw refuse and nothing would launch."""
    import exp_abcd
    import tick

    monkeypatch.setenv("HANDOFF_DIR", str(tmp_path / "handoff"))
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path / "experiments")
    cap = _mechanical_cap()
    spare = research_scheduler.spare_capacity(research_scheduler.capacity_state_from_snapshot(cap))
    assert spare.get("claude") == 1

    mech_agents = list(cap["agents"])
    monkeypatch.setattr(
        producer,
        "route_cells",
        lambda tasks, agents, **k: [
            {"task_type": "mechanical", "agent": a, "age_days": 2}
            for a in agents
            if a in mech_agents
        ],
    )
    locks = []
    monkeypatch.setattr(
        producer, "issue_status", lambda target, running, **k: locks.append(running) or {}
    )
    monkeypatch.setattr(tick.capabilities, "production_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(tick.research_subjects, "assess_candidate", lambda **k: {"eligible": True})
    monkeypatch.setattr(tick.research_subjects, "record_subject", lambda *a, **k: None)
    monkeypatch.setattr(tick.research_subjects, "record_event", lambda *a, **k: None)

    item = {
        "target": "o/r#1820",
        "task_type": "mechanical",
        "lane": "opener",
        "labels": [producer.RESERVED],
        "body": BODY,
    }
    launched = []
    result = tick.research_tick(
        [item],
        cap,
        dry_run=False,
        env={"ORCH_EXPERIMENT_PRODUCER": "1"},
        learned={"mechanical": {a: {"rank": i} for i, a in enumerate(mech_agents)}},
        production_reserve={"claude": 1},
        rng=random.Random(0),
        conn=_starved_brain(),
        issue_body_fn=lambda target: BODY,
        prepare_fn=lambda *a, **k: launched.append(a) or {"launched": [], "base_sha": "base"},
    )
    assert len(launched) == 1, result["planned"]
    assert result["active"] is True and len(result["launched"]) == 1
    assert result["planned"][0]["active_status"] == "launched"
    assert locks == [True]
    arm_agents = {agent for arm in launched[0][3] for agent in arm["agents"]}
    assert arm_agents and "claude" not in arm_agents
