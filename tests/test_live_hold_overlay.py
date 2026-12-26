"""Live capacity-shed markers must constrain routing and delegate, not only by-name offload."""

from __future__ import annotations

import json
import subprocess
import time
from unittest.mock import Mock

import pytest

import capacity
import dispatcher
import rate_incidents
import router

TARGET = "stranske/Orchestrator#1977"


@pytest.fixture
def scratch_state(tmp_path, monkeypatch):
    handoff = tmp_path / "handoff"
    handoff.mkdir()
    shed = handoff / "capacity-shed"
    shed.mkdir()
    monkeypatch.setenv("HANDOFF_DIR", str(handoff))
    # The router explores on 5% of picks; these tests are about holds, so the pick must be its first choice.
    monkeypatch.setenv("ORCH_EXPLORATION_RATE", "0")
    monkeypatch.setattr(router, "CAPACITY_JSON", handoff / "capacity.json")
    monkeypatch.setattr(rate_incidents, "HANDOFF", handoff)
    monkeypatch.setattr(rate_incidents, "INCIDENT_FILE", handoff / "rate-limit-incidents.ndjson")
    monkeypatch.setattr(rate_incidents, "LOCK_FILE", handoff / "rate-limit-incidents.ndjson.lock")
    monkeypatch.setattr(rate_incidents, "SHED_DIR", shed)
    monkeypatch.setattr(capacity, "SHED_DIR", shed)
    capacity_payload = {
        "agents": {
            "cursor": {"state": "ok"},
            "vibe": {"state": "ok"},
            "codex": {"state": "ok"},
            "claude": {"state": "ok"},
            "gemini": {"state": "ok"},
        }
    }
    (handoff / "capacity.json").write_text(json.dumps(capacity_payload))
    return handoff


def _write_hold(agent: str, expires_at: float, *, category: str = "owner_capacity_reserve") -> None:
    capacity.SHED_DIR.mkdir(parents=True, exist_ok=True)
    (capacity.SHED_DIR / agent).write_text(
        json.dumps({"category": category, "created_at": 1.0, "expires_at": expires_at})
    )


def test_load_capacity_excludes_an_agent_held_after_the_file_was_written(scratch_state):
    cap_before = router.load_capacity()
    assert router.select_agent("implement", cap_before)["agent"] == "claude"
    _write_hold("claude", time.time() + 3600)
    assert dispatcher.shed_hold("claude") is not None
    cap = router.load_capacity()
    assert router._state(cap, "claude") == "shed"
    pick = router.select_agent("implement", cap)
    assert pick is not None and pick["agent"] != "claude"


@pytest.fixture
def delegate_world(monkeypatch, tmp_path, scratch_state):
    answers = {
        "rest": [[]],
        "graph": [
            {
                "data": {
                    "repository": {
                        "pullRequests": {"pageInfo": {"hasNextPage": False}, "nodes": []}
                    }
                }
            }
        ],
    }
    claim = Mock(return_value=True)
    spawn = Mock(return_value=42)

    def run(argv, **kwargs):
        if argv[2] == "graphql":
            answer = answers["graph"]
        else:
            answer = answers["rest"]
        if isinstance(answer, Exception):
            raise answer
        return subprocess.CompletedProcess(argv, 0, json.dumps(answer), "")

    monkeypatch.setattr(dispatcher.subprocess, "run", run)
    monkeypatch.setattr(dispatcher.claims, "claim", claim)
    monkeypatch.setattr(dispatcher.claims, "reap_stale", Mock())
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", tmp_path)
    monkeypatch.setattr(
        dispatcher,
        "plan_dispatch",
        lambda a, **kw: {**a, "cwd": str(tmp_path), "run_id": "test-run"},
    )
    monkeypatch.setattr(dispatcher, "_spawn", spawn)
    monkeypatch.setattr(dispatcher, "_delegate_lane_heartbeat", Mock())
    monkeypatch.setattr(dispatcher.feedback, "record_run", Mock())
    return claim, spawn


def test_delegate_refuses_a_held_agent_without_taking_a_claim(delegate_world):
    claim, spawn = delegate_world
    _write_hold("cursor", time.time() + 3600)
    out = dispatcher.delegate("cursor", TARGET, "opener", "work")
    assert (out["exit"], out["refused"], out.get("run_id")) == (2, "capacity_shed", None)
    assert "is held by" in out["error"]
    claim.assert_not_called()
    spawn.assert_not_called()
    claim.reset_mock()
    spawn.reset_mock()
    out_ok = dispatcher.delegate("cursor", TARGET, "opener", "probe", allow_shed=True)
    assert "error" not in out_ok
    claim.assert_called_once()


def test_expired_hold_does_not_exclude_the_agent(scratch_state):
    _write_hold("claude", 1.0)
    assert capacity._shed("claude") is False
    cap = router.load_capacity()
    assert router._state(cap, "claude") == "ok"
    assert router.select_agent("implement", cap)["agent"] == "claude"
