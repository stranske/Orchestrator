"""The operator log stays short while the complete tick plan remains inspectable."""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest

import tick


def test_summary_prints_one_headline_and_writes_the_plan(monkeypatch, tmp_path, capsys):
    owned = "already in agent pipeline (agent:codex) — not re-delegating"
    plan = {
        "chosen": [
            {"target": "stranske/Ready#1", "applied": None, "skip": owned, "labels_read": True}
        ],
        "no_capacity": [{"target": "stranske/Ready#2"}],
        "deferred": ["stranske/Ready#3"],
        "blocked": [],
        "cap": 3,
        "examine_cap": 12,
        "delegations": 0,
        "refused": 1,
        "errors": 0,
        "examined": 2,
        "deferral": {
            "delegable": 1,
            "drainable": 0,
            "by_cap": [],
            "by_examine_cap": ["stranske/Ready#3"],
            "delegable_targets": ["stranske/Ready#3"],
        },
    }
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(tick.router, "load_capacity", lambda: {})
    monkeypatch.setattr(tick.router, "load_backlog", lambda: [])
    monkeypatch.setattr(tick.router, "learned_ranks", lambda **kwargs: {})
    monkeypatch.setattr(tick, "remote_tick", lambda *args, **kwargs: plan)
    monkeypatch.setattr(tick.feedback, "DB_PATH", tmp_path / "brain.db")
    tick.feedback.record_start_lock_event("cursor", "refused")
    tick.feedback.record_start_lock_event("codex", "saved")

    assert tick.main(["--summary"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 1 and lines[0].startswith("TICK-PLAN:")
    assert "delegations 0/3 would apply (shadow); 1 refused; examined 2/12;" in lines[0]
    assert "1 no capacity, 0 blocked; deferred 1 (delegable 1, drainable 0)" in lines[0]
    assert "start locks total 1 refused, 1 saved" in lines[0]
    assert str(tmp_path / "tick-plan.json") in lines[0]
    assert json.loads((tmp_path / "tick-plan.json").read_text()) == plan

    assert tick.main([]) == 0
    assert json.loads(capsys.readouterr().out) == plan


def test_tick_records_locked_research_step_and_still_ingests(monkeypatch):
    steps = []
    monkeypatch.setattr(tick.roles, "activate_tick_triage", lambda *a, **k: {})

    def locked(*args, **kwargs):
        steps.append("research")
        raise sqlite3.OperationalError("database is locked")

    def ingest(**kwargs):
        steps.append("ingest")
        return {"ingested": 1}

    monkeypatch.setattr(tick.outcomes, "ingest_outcomes", ingest)
    plan = tick.remote_tick([], {}, research_tick_fn=locked, ingest_dry_run=False)
    assert plan["step_failures"] == [{"step": "research", "error": "database is locked"}]
    assert plan["research"]["status"] == "failed"
    assert plan["ingest"] == {"ingested": 1}
    assert steps == ["research", "ingest"]
    assert "database locked in research" in tick.plan_headline(plan, "PLAN", lane_live=False)


def test_summary_records_locked_weight_read_and_still_ingests(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(tick.feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(tick.router, "load_capacity", lambda: {})
    monkeypatch.setattr(tick.router, "load_backlog", lambda: [])
    monkeypatch.setattr(tick.roles, "activate_tick_triage", lambda *a, **k: {})

    def read_weights(task_type):
        if task_type == "implement":
            raise sqlite3.OperationalError("database is locked")
        if task_type == "review":
            return [{"agent": "codex"}]
        return []

    def research(*args, learned, **kwargs):
        assert set(learned) == {"review"}
        assert learned["review"]["codex"]["rank"] == 0
        return {}

    monkeypatch.setattr(tick.feedback, "current_weights", read_weights)
    monkeypatch.setattr(tick, "research_tick", research)
    monkeypatch.setattr(tick.outcomes, "ingest_outcomes", lambda **kwargs: {"ingested": 1})

    assert tick.main(["--summary"]) == 0
    plan = json.loads((tmp_path / "tick-plan.json").read_text())
    assert plan["step_failures"] == [
        {"step": "read learned weights for implement", "error": "database is locked"}
    ]
    assert plan["ingest"] == {"ingested": 1}
    assert "database locked in read learned weights for implement" in capsys.readouterr().out


def test_tick_propagates_other_operational_errors(monkeypatch):
    monkeypatch.setattr(tick.roles, "activate_tick_triage", lambda *a, **k: {})

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("no such table: fixture")

    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        tick.remote_tick([], {}, research_tick_fn=broken)


def test_tick_keeps_applied_delegations_when_feedback_is_locked(monkeypatch):
    dispatcher = tick.dispatcher
    posts = []
    edges = []
    monkeypatch.setattr(
        tick.roles, "activate_tick_triage", lambda *a, **k: {"result": {"role_run_id": "triage-1"}}
    )
    monkeypatch.setattr(
        tick.feedback, "record_influence_edge", lambda **kwargs: edges.append(kwargs)
    )
    monkeypatch.setattr(tick.claims, "reap_stale", lambda: None)
    monkeypatch.setattr(tick.claims, "holder", lambda _: None)
    monkeypatch.setattr(tick.router, "select_remote_agent", lambda *a, **k: {"agent": "codex"})
    monkeypatch.setattr(dispatcher, "_target_labels", lambda _: (set(), ""))
    monkeypatch.setattr(dispatcher.adapters, "model_identity", lambda *a: "fixture")

    def post(cmd, **kwargs):
        posts.append(cmd)
        return SimpleNamespace(returncode=0, stderr="")

    def save_run(run_id, target, *args, **kwargs):
        if target == "o/r#1":
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(dispatcher.subprocess, "run", post)
    monkeypatch.setattr(tick.feedback, "record_run", save_run)
    plan = tick.remote_tick(
        [{"target": f"o/r#{n}"} for n in (1, 2)],
        {},
        dry_run=False,
        do_ingest=False,
        research_tick_fn=lambda *a, **k: {},
    )
    assert plan["step_failures"] == [
        {"step": "record delegation for o/r#1", "error": "database is locked"}
    ]
    assert len(posts) == plan["delegations"] == 2
    assert all(row["applied"] for row in plan["chosen"])
    assert [edge["target_run_id"] for edge in edges] == ["remote:o/r#2:codex"]


def _headline(monkeypatch, tmp_path, capsys, chosen: list[dict]) -> str:
    plan = {"chosen": chosen, "no_capacity": [], "deferred": [], "blocked": []}
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(tick.router, "load_capacity", lambda: {})
    monkeypatch.setattr(tick.router, "load_backlog", lambda: [])
    monkeypatch.setattr(tick.router, "learned_ranks", lambda **kwargs: {})
    monkeypatch.setattr(tick, "remote_tick", lambda *args, **kwargs: plan)
    monkeypatch.setattr(tick.feedback, "DB_PATH", tmp_path / "brain.db")
    assert tick.main(["--summary"]) == 0
    [line] = capsys.readouterr().out.splitlines()
    return line


def test_summary_counts_the_label_reads_github_did_not_answer(monkeypatch, tmp_path, capsys):
    """A target whose labels did not come back is refused; the headline carries that count beside
    the reads that answered, so a refusal that persists across ticks is visible in the log."""
    owned = "already in agent pipeline (agent:codex) — not re-delegating"
    unread = "labels unread (gh exit 1: HTTP 502) — ownership unknown, not delegating"
    line = _headline(
        monkeypatch,
        tmp_path,
        capsys,
        [
            {"target": "o/r#1", "applied": None, "skip": None, "labels_read": True},
            {"target": "o/r#2", "applied": None, "skip": owned, "labels_read": True},
            {"target": "o/r#3", "applied": None, "skip": unread, "labels_read": False},
            {"target": "o/r", "applied": None, "skip": None},  # an error row: no read happened
        ],
    )
    assert "label reads 2 answered, 1 unanswered (refused)" in line, line


def test_summary_prints_the_refusal_fully_drained(monkeypatch, tmp_path, capsys):
    """Fully drained must be a line some input produces: every read answered, zero refused."""
    row = {"target": "o/r#1", "applied": None, "skip": None, "labels_read": True}
    line = _headline(monkeypatch, tmp_path, capsys, [dict(row) for _ in range(3)])
    assert "label reads 3 answered, 0 unanswered (refused)" in line, line
