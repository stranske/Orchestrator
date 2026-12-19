"""The experiment producer feeds the cells the learner is starved on (2026-12-13).

research-scheduler's value-chain row read `success 0`: every scored producer cell had 137-466
observations at launch, because the producer chose subjects by head-to-head coverage age only. These
tests pin that a subject whose class has a routed starved cell (research_scheduler.routed_starved_agents,
the population research-scheduler's demand counts) is chosen first, that the starved agent is seated
as an arm, and that the opener's offer of such an issue is taken ahead of the token bucket's order.
"""

import random
import sqlite3
import time

import pytest

import experiment_producer as producer
import research_scheduler
import value_chain_monitor

# The real clock: routed_starved_agents windows on time.time(), as it does live.
NOW = float(int(time.time()))
DAY = 86400
BODY = "## Tasks\n- [ ] x\n\n## Acceptance Criteria\n- [ ] `pytest tests/test_x.py` passes\n"
OK_CAP = {"agents": {a: {"state": "ok"} for a in ("codex", "claude", "cursor", "vibe", "muse")}}


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_EXPERIMENT_PRODUCER", "1")
    monkeypatch.setenv("ORCH_EXPERIMENT_TRIAL_END", "0")
    monkeypatch.setenv("ORCH_CAPABILITIES_PATH", str(tmp_path / "capabilities.json"))
    # Never the live Brain: a plan that opened it would make these tests read machine state.
    monkeypatch.setattr(producer, "_brain_ro", lambda: None)


def brain(now=NOW):
    """mechanical: claude 7 obs (routed), muse 8 (routed, not starved), vibe 0 (no production run),
    codex 3 (role runs only). implement: every cell well observed. codemod|codex 0 (routed)."""
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE route_weights (version INTEGER, ts INTEGER, task_type TEXT, agent TEXT, "
        "n_obs INTEGER)"
    )
    db.execute(
        "CREATE TABLE runs (run_id TEXT, task_type TEXT, agent TEXT, role_name TEXT, ts INTEGER)"
    )
    cells = [
        ("mechanical", "claude", 7),
        ("mechanical", "muse", 8),
        ("mechanical", "vibe", 0),
        ("mechanical", "codex", 3),
        ("mechanical", "cursor", 42),
        ("implement", "claude", 1336),
        ("implement", "codex", 2762),
        ("codemod", "codex", 0),
    ]
    # An older version says claude was well observed: only the latest version counts.
    db.executemany(
        "INSERT INTO route_weights VALUES (1, ?, ?, ?, ?)",
        [(now - 5 * DAY, t, a, 100) for t, a, _ in cells],
    )
    db.executemany(
        "INSERT INTO route_weights VALUES (2, ?, ?, ?, ?)",
        [(now - DAY, t, a, n) for t, a, n in cells],
    )
    runs = [
        ("mechanical", "claude", None, now - 10 * DAY),
        ("mechanical", "muse", None, now - 3 * DAY),
        ("mechanical", "codex", "role-triage", now - 3 * DAY),
        ("mechanical", "cursor", None, now - 3 * DAY),
        # vibe's only production run is outside the window: its starvation changes no routing.
        ("mechanical", "vibe", None, now - (research_scheduler.ROUTED_WINDOW_DAYS + 1) * DAY),
        ("implement", "claude", None, now - DAY),
        ("implement", "codex", None, now - DAY),
        ("codemod", "codex", None, now - 2 * DAY),
    ]
    db.executemany(
        "INSERT INTO runs VALUES (?, ?, ?, ?, ?)",
        [(f"r{n}", t, a, role, ts) for n, (t, a, role, ts) in enumerate(runs)],
    )
    return db


def test_routed_starved_agents_is_the_population_research_schedulers_demand_counts():
    db = brain()
    agents = ["claude", "muse", "vibe", "codex", "cursor"]
    assert research_scheduler.routed_starved_agents("mechanical", agents, conn=db, now=NOW) == {
        "claude": 7
    }
    assert research_scheduler.routed_starved_agents("implement", agents, conn=db, now=NOW) == {}
    # The monitor's demand query over the same Brain counts exactly the cells the helper names.
    named = sum(
        len(research_scheduler.routed_starved_agents(t, agents, conn=db, now=NOW))
        for t in ("mechanical", "implement", "codemod")
    )
    sql = value_chain_monitor.BRAIN_POPULATIONS["research-scheduler"]["demand"]
    window = value_chain_monitor.WINDOW_DAYS * DAY
    assert db.execute(sql, (NOW - window, NOW)).fetchone()[0] == named == 2
    assert research_scheduler.ROUTED_WINDOW_DAYS == value_chain_monitor.WINDOW_DAYS


def test_an_unreadable_brain_marks_nothing_and_never_raises():
    broken = sqlite3.connect(":memory:")  # no tables
    assert research_scheduler.routed_starved_agents("mechanical", ["claude"], conn=broken) == {}
    cells = [{"task_type": "mechanical", "agent": "claude"}]
    assert producer.mark_starved(cells, conn=broken) == [
        {"task_type": "mechanical", "agent": "claude"}
    ]
    assert producer.mark_starved(cells) == cells  # _brain_ro is None here


@pytest.mark.parametrize("weights", ["missing", "unreadable"])
def test_readable_runs_without_readable_weights_do_not_create_hunger(weights):
    db = brain()
    if weights == "missing":
        db.execute("DROP TABLE route_weights")
    else:
        db.set_authorizer(
            lambda action, table, *_: (
                sqlite3.SQLITE_DENY
                if action == sqlite3.SQLITE_READ and table == "route_weights"
                else sqlite3.SQLITE_OK
            )
        )
    assert db.execute("SELECT COUNT(*) FROM runs").fetchone()[0] > 0
    hungry = research_scheduler.routed_starved_agents("mechanical", ["claude"], conn=db, now=NOW)
    assert hungry == {}


@pytest.mark.parametrize(
    ("sql", "params"),
    [
        (
            "DELETE FROM route_weights WHERE version = 2 AND agent = ?",
            ("muse",),
        ),
        (
            "INSERT INTO route_weights VALUES (3, ?, 'mechanical', 'muse', 0)",
            (NOW - (value_chain_monitor.WINDOW_DAYS + 1) * DAY,),
        ),
        (
            "INSERT INTO route_weights VALUES (3, ?, 'mechanical', 'muse', 0)",
            (NOW + 1,),
        ),
        (
            "INSERT INTO runs VALUES ('future', 'mechanical', 'vibe', NULL, ?)",
            (NOW + 1,),
        ),
    ],
    ids=["missing-weight-row", "old-weight-version", "future-weight-version", "future-run"],
)
def test_hunger_matches_monitor_with_ineligible_rows(sql, params):
    db = brain()
    db.execute(sql, params)
    agents = ["claude", "muse", "vibe", "codex", "cursor"]
    named = {
        task: research_scheduler.routed_starved_agents(task, agents, conn=db, now=NOW)
        for task in ("mechanical", "implement", "codemod")
    }
    demand = value_chain_monitor.BRAIN_POPULATIONS["research-scheduler"]["demand"]
    window = value_chain_monitor.WINDOW_DAYS * DAY
    assert db.execute(demand, (NOW - window, NOW)).fetchone()[0] == 2
    assert named == {"mechanical": {"claude": 7}, "implement": {}, "codemod": {"codex": 0}}


def test_a_hungry_class_comes_before_forum_and_coverage_and_reserved_prefers_it():
    implement = {"target": "a/b#1", "task_type": "implement", "created_at": "2026-01-01"}
    chore = {"target": "a/b#2", "task_type": "mechanical", "created_at": "2026-02-01"}
    cells = [
        {"task_type": "implement", "agent": "codex", "age_days": 400},
        {"task_type": "mechanical", "agent": "claude", "age_days": 1, "starved": True, "n_obs": 7},
    ]
    # implement is forum-sized and its cell 400 days stale: hunger still wins.
    assert producer.choose_subject([implement, chore], [implement], cells, random.Random(1)) == {
        "subject": chore,
        "reason": "data_hunger",
    }
    # Without a starved cell the old order stands.
    plain = [{**c, "starved": False} for c in cells]
    assert producer.choose_subject([implement, chore], [], plain, random.Random(1))["reason"] in {
        "coverage",
        "stratified",
    }
    reserved = [
        {**implement, "labels": [producer.RESERVED]},
        {**chore, "target": "a/b#9", "labels": [producer.RESERVED]},
    ]
    pick = producer.choose_subject(reserved, [], cells, random.Random(1))
    assert pick["reason"] == "reserved" and pick["subject"]["target"] == "a/b#9"


def test_the_starved_agent_is_seated_as_the_challenger():
    cells = [
        {"task_type": "mechanical", "agent": "cursor", "age_days": 2},
        {"task_type": "mechanical", "agent": "vibe", "age_days": 90},
        {"task_type": "mechanical", "agent": "claude", "age_days": 1, "starved": True, "n_obs": 7},
    ]
    arms = producer.choose_arms("mechanical", ["cursor", "vibe", "claude"], cells, random.Random(5))
    assert [a["agents"] for a in arms[:2]] == [["cursor"], ["claude"]]
    # Unstarved, the stalest cell is the challenger, as before.
    plain = [{k: v for k, v in c.items() if k not in {"starved", "n_obs"}} for c in cells]
    arms = producer.choose_arms("mechanical", ["cursor", "vibe", "claude"], plain, random.Random(5))
    assert [a["agents"] for a in arms[:2]] == [["cursor"], ["vibe"]]


def plan_kwargs(monkeypatch, db):
    import router

    agents = list(OK_CAP["agents"])
    monkeypatch.setattr(
        router,
        "ROUTE_TABLE",
        {t: {"agents": [{"agent": a} for a in agents]} for t in ("implement", "mechanical")},
    )
    monkeypatch.setattr(router, "BACKUP_AGENTS", set())
    monkeypatch.setattr(
        producer,
        "route_cells",
        lambda tasks, agents, **k: [
            {"task_type": t, "agent": a, "age_days": 400 if t == "implement" else 2}
            for t in ("implement", "mechanical")
            for a in agents
        ],
    )
    monkeypatch.setattr(research_scheduler, "spare_capacity", lambda *a: {a: 5 for a in agents})
    return dict(
        learned={"mechanical": {"cursor": {"rank": 0}}, "implement": {"codex": {"rank": 0}}},
        claimed_targets=set(),
        excluded_targets=set(),
        production_reserve={},
        rng=random.Random(3),
        conn=db,
    )


def test_a_real_plan_launches_the_hungry_subject_with_the_starved_arm(monkeypatch):
    kwargs = plan_kwargs(monkeypatch, brain())
    implement = {"target": "a/b#1", "task_type": "implement", "lane": "research", "body": BODY}
    chore = {
        "target": "a/b#2",
        "task_type": "mechanical",
        "lane": "opener",
        "labels": ["chore"],
        "body": BODY,
    }
    plan = producer.build_plan([implement, chore], OK_CAP, **kwargs)
    job = plan["planned"][0]
    assert job["target"] == "a/b#2" and job["trigger"] == "data_hunger"
    assert "claude" in job["arms"] and job["starved_cells"] == {"claude": 7}
    # The seat that keeps the starved agent out removes the preference, never the launch.
    paced = {"agents": {**OK_CAP["agents"], "claude": {"state": "cutoff"}}}
    job = producer.build_plan([implement, chore], paced, **kwargs)["planned"][0]
    assert job["trigger"] != "data_hunger" and job["starved_cells"] == {}


def test_launch_records_the_trigger_and_starved_launches():
    producer.record_launch(trigger="data_hunger", starved_cells={"claude": 7})
    producer.record_launch(trigger="coverage", starved_cells={})
    state = producer.read_state()
    assert state["launch_triggers"] == {"data_hunger": 1, "coverage": 1}
    assert state["starved_launches"] == 1


def offer(target, *, labels=None, now=NOW, db=None):
    return producer.reservation_offer(
        target, BODY, now=now, rate_per_day=2, cap=OK_CAP, labels=labels, conn=db
    )


def test_a_hungry_offer_is_taken_small_and_may_borrow_one_token(monkeypatch):
    import router

    monkeypatch.setattr(
        router,
        "ROUTE_TABLE",
        {
            "mechanical": {"agents": [{"agent": a} for a in OK_CAP["agents"]]},
            "codemod": {"agents": [{"agent": a} for a in ("codex", "cursor")]},
        },
    )
    monkeypatch.setattr(router, "BACKUP_AGENTS", set())
    db = brain()
    producer.save_state({"reserve_tokens": 0.5, "reserve_ts": NOW})
    # A small body with half a token: ordinarily refused.
    assert offer("o/r#1", db=db)["reason"] == "no_token"
    taken = offer("o/r#2", labels=["chore"], db=db)
    assert taken["take"] is True and taken["starved_cells"] == {"claude": 7}
    assert taken["tokens"] == pytest.approx(-0.5)
    # In debt, nothing more is borrowed: the bucket repays at the design rate first.
    assert offer("o/r#3", labels=["chore"], db=db)["reason"] == "no_token"
    # A range class is never a hungry offer: the tick reserves those issues for the range lane.
    producer.save_state({"reserve_tokens": 0.5, "reserve_ts": NOW})
    assert offer("o/r#4", labels=["codemod"], db=db)["reason"] == "no_token"
    state = producer.read_state()
    assert state.get("reserve_hunger_taken", 0) == 0  # the save above reset it
    # Without labels (an opener that passes none) the offer behaves exactly as before.
    assert "starved_cells" not in offer("o/r#5", now=NOW + 2 * DAY, db=db)


def test_a_hungry_offer_still_respects_the_daily_cap(monkeypatch):
    import router

    monkeypatch.setattr(
        router, "ROUTE_TABLE", {"mechanical": {"agents": [{"agent": a} for a in OK_CAP["agents"]]}}
    )
    day = time.strftime("%Y%m%d", time.gmtime(NOW))
    producer.save_state({"day": day, "launched_today": producer.DAILY_CAP, "reserve_tokens": 4})
    assert offer("o/r#1", labels=["chore"], db=brain())["reason"] == "daily_cap"
