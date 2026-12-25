"""Owner decision 2026-12-25: the research planner is retired; experiment_producer plans every launch."""

import json

import capabilities
import capability_advisor
import capability_firing_monitor as firing
import research_scheduler
import tick

ROW = "research-scheduler"


def _run(monkeypatch, tmp_path, *, producer):
    """One launch of o/r#9; returns (tick's result, the planner calls, the credited capabilities)."""
    plan = {
        "planned": [
            {
                "item": {"target": "o/r#9", "task_type": "implement"},
                "task_type": "implement",
                "arms": ["codex"],
            }
        ],
        "skipped": [],
    }
    asked, credited = [], []
    old = lambda *_a, **_k: asked.append("planner") or json.loads(json.dumps(plan))  # noqa: E731
    new = lambda *_a, **_k: asked.append("producer") or json.loads(json.dumps(plan))  # noqa: E731
    monkeypatch.setattr(research_scheduler, "build_research_plan", old)
    for name, value in {
        "build_plan": new,
        "trial_defaults": lambda **_k: None,
        "trial_verdict": lambda: None,
        "trial_launch_hold": lambda: None,
        "cadence_draw": lambda *_a, **_k: {"fire": True},
        "issue_status": lambda *_a, **_k: {"ok": True},
        "record_launch": lambda **_k: None,
        "record_strategy_pair": lambda *_a: None,
        "record_skip": lambda *_a, **_k: None,
    }.items():
        monkeypatch.setattr(tick.experiment_producer, name, value)
    for name, value in {
        "reap_stale": lambda: None,
        "active_claims": dict,
        "claim": lambda *_a, **_k: True,
        "release": lambda *_a, **_k: None,
        "update_metadata": lambda *_a, **_k: None,
    }.items():
        monkeypatch.setattr(tick.claims, name, value)
    subjects = {
        "subject_identity": lambda *_a, **_k: {"subject_id": "s", "subject_family_id": "f"},
        "assess_candidate": lambda **_k: {"eligible": True},
        "record_event": lambda *_a, **_k: None,
        "record_subject": lambda *_a, **_k: None,
    }
    for name, value in subjects.items():
        monkeypatch.setattr(tick.research_subjects, name, value)
    monkeypatch.setattr(tick.exp_abcd, "exp_paths", lambda exp: tmp_path / str(exp))
    monkeypatch.setattr(tick, "_fetch_issue_body", lambda *_a, **_k: "a concrete spec")
    monkeypatch.setattr(tick, "_target_repo", lambda _t: tmp_path)
    beat = lambda cid, *_a, **_k: credited.append(cid)  # noqa: E731
    monkeypatch.setattr(capabilities, "production_heartbeat", beat)
    env = {"ORCH_EXPERIMENT_PRODUCER": producer, "ORCH_RESEARCH_ARM": "1"}
    out = tick.research_tick(
        [],
        {},
        dry_run=False,
        env=env,
        issue_body_fn=lambda _t: "a concrete spec",
        prepare_fn=lambda *_a, **_k: {"launched": []},
    )
    return out, asked, credited


def test_with_the_launcher_off_nothing_is_planned_and_the_old_planner_is_not_called(
    monkeypatch, tmp_path
):
    out, asked, credited = _run(monkeypatch, tmp_path, producer="0")
    assert (out["status"], out["planned"], out["active"]) == ("launcher_off", [], False)
    assert asked == [] and credited == []


def test_the_launcher_still_launches_and_no_longer_credits_the_retired_row(monkeypatch, tmp_path):
    out, asked, credited = _run(monkeypatch, tmp_path, producer="1")
    assert asked == ["producer"] and out["active"], out
    assert ROW not in credited


def test_deleting_the_one_record_restores_the_planner_and_its_credit(monkeypatch, tmp_path):
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, ROW)
    out, asked, credited = _run(monkeypatch, tmp_path, producer="0")
    assert asked == ["planner"] and out["active"], out
    assert credited == [ROW] * 3


def test_no_surface_offers_it_and_launches_are_still_watched():
    assert ROW not in capability_advisor.SURFACE_BINDINGS["tick:experiments"]
    assert ROW not in firing.OWN_RUN_READERS
    assert firing.OWN_RUN_READERS["abcd-experiment"][1] is firing._newest_research_phase
