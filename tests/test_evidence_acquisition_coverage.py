"""Hermetic unit coverage for the default-off evidence-acquisition lane."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import evidence_acquisition as ea


@pytest.fixture()
def isolated_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "state"
    runtime = tmp_path / "runtime"
    state.mkdir()
    runtime.mkdir()
    monkeypatch.setenv("ORCH_STATE_DIR", str(state))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(runtime))
    return tmp_path


def _feedable_cap(matcher: dict | None = None) -> dict:
    return {
        "matcher": matcher or {"field": "task_type", "operator": "in", "value": ["implement"]},
        "status": "shadow",
    }


def test_plan_sorts_matches_and_caps_without_routing(isolated_runtime, monkeypatch):
    def unblock(cap, *, now):
        return {"feed": True, "blocker": "needs evidence", "action": "route"}

    def debt(cap):
        return {"remaining": cap["remaining"]}

    monkeypatch.setattr(ea.capabilities, "unblock", unblock)
    monkeypatch.setattr(ea.capabilities, "evidence_debt", debt)
    monkeypatch.setattr(ea, "MAX_FEEDS_PER_CYCLE", 1)
    # Routed needs a consumer (2026-12-06); this one accepts every matched item.
    monkeypatch.setattr(
        ea, "CONSUMERS", {"first": {"consumer": "test:consumer", "accepts": lambda items: items}}
    )
    ledger = {
        "capabilities": {
            "later": {**_feedable_cap(), "remaining": 3},
            "first": {**_feedable_cap(), "remaining": 1},
        }
    }
    candidates = [
        {"target": "o/r#1", "task_type": "implement"},
        {"target": "o/r#2", "task_type": "review"},
    ]
    plan = ea.plan(candidates, ledger=ledger, now=9, env={})
    assert plan["state"] == "planned"
    assert plan["assignments"][0]["capability_id"] == "first"
    assert plan["assignments"][0]["items"] == ["o/r#1"]
    assert plan["deferred"] == ["later"]
    written = isolated_runtime / "plan.json"
    result = ea.run(candidates, ledger=ledger, now=9, env={ea.LIVE_FLAG: "0"}, write=written)
    assert result["routed"] == [] and json.loads(written.read_text())["live"] is False
    assert ea.run(candidates, ledger=ledger, now=9, env={ea.LIVE_FLAG: "1"})["routed"]


def test_empty_and_bad_tick_plans_are_named_not_silenced(isolated_runtime, monkeypatch):
    monkeypatch.setattr(ea.capabilities, "unblock", lambda *_a, **_k: {"feed": False})
    assert ea.plan([], ledger={"capabilities": {}}, now=1)["state"] == "nothing_to_feed"
    path = isolated_runtime / "plan.json"
    path.write_text(json.dumps(["not", "an", "object"]))
    assert "not a JSON object" in ea.render_tick_line(path)
    path.write_text("bad json")
    assert "plan unreadable" in ea.render_tick_line(path)
    assert ea.main(["tick-line", "--plan", str(path)]) == 0


def _held_range_cap() -> dict:
    """range-lane-rollout as the live ledger declares it (2026-12-06): gated, 3 reuses short, and
    held by the documented default-off ORCH_RANGE_LANE_ROLLOUT."""
    return {
        "capability_id": "range-lane-rollout",
        "kill_switch": "restore documented default-off gate",
        "matcher": {"field": "task_type", "operator": "in", "value": ["testgen"]},
    }


def _gated_branch(monkeypatch):
    caps = ea.capabilities
    monkeypatch.setattr(caps, "classify_liveness", lambda cap, now=None: "deliberately_gated")
    monkeypatch.setattr(caps, "usage_rate", lambda cap, now=None: {"age_days": 1})
    monkeypatch.setattr(caps, "evidence_debt", lambda cap: {"blocked_by": [], "remaining": 3})
    monkeypatch.setattr(
        caps,
        "gate_readiness",
        lambda cap, now=None: {"ready": False, "encoded": True, "unevaluated": False},
    )


def test_a_switched_on_default_off_capability_becomes_feedable(monkeypatch):
    """The latch (2026-12-06): `_has_default_off_switch` reads the DECLARATION, which does not change
    when the owner flips the flag, so range-lane-rollout read 'unfeedable' with its switch ON too and
    evidence acquisition could never feed it. Off: held. On: feedable."""
    _gated_branch(monkeypatch)
    cap = _held_range_cap()
    monkeypatch.delenv("ORCH_RANGE_LANE_ROLLOUT", raising=False)
    held = ea.capabilities.unblock(cap, now=1)
    assert held["feed"] is False and "default-off switch prevents" in held["blocker"]
    monkeypatch.setenv("ORCH_RANGE_LANE_ROLLOUT", "1")
    lifted = ea.capabilities.unblock(cap, now=1)
    assert (
        lifted["feed"] is True and lifted["blocker"] == "needs 3 more independent durable reuse(s)"
    )


def test_a_switch_lift_needs_the_mapped_flag_set_to_one():
    lifted = ea.capabilities._default_off_switch_lifted
    cap = _held_range_cap()
    assert lifted(cap, env={"ORCH_RANGE_LANE_ROLLOUT": "1"}) is True
    assert lifted(cap, env={"ORCH_RANGE_LANE_ROLLOUT": "0"}) is False
    assert lifted(cap, env={}) is False
    # a capability no switch maps to stays held, whatever else is set
    other = {**cap, "capability_id": "synthesis-promotion"}
    assert lifted(other, env={"ORCH_RANGE_LANE_ROLLOUT": "1"}) is False
    assert lifted({"kill_switch": "default-off"}, env={"ORCH_RANGE_LANE_ROLLOUT": "1"}) is False
