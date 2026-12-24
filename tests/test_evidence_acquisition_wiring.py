"""Evidence acquisition, wired end to end (owner decision 2026-12-06).

"pass it candidates from the tick, wire a reader for its routed output, and turn
ORCH_EVIDENCE_ACQUISITION on". Each test pins one link of that chain:

* the tick passes candidates, and reads them only when something is feedable;
* a routed target reaches its consumer (range_lane_rollout) first and is tagged so the launched run
  carries the `evidence-acquisition` edge, and a dispatched one fires the success heartbeat;
* a capability whose gate needs an observation run records cannot supply is NAMED `unacquirable`;
* `ORCH_EVIDENCE_ACQUISITION=0` routes nothing and the consumer then changes nothing;
* a stale plan is refused by the consumer, on the one shared window constant.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

import capability_firing_monitor as monitor
import evidence_acquisition as ea
import paths
import range_lane_rollout as rlr

NOW = 1_700_000_000


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("state", "runtime", "handoff"):
        (tmp_path / name).mkdir()
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(tmp_path / "runtime"))
    monkeypatch.delenv("ORCH_CAPABILITY_HEARTBEATS", raising=False)
    return tmp_path


def _gated_cap(**over) -> dict:
    """A deliberately gated capability, 2 reuses short, with no failures (the selftest's shape)."""
    base = {
        "status": "shadow",
        "liveness": None,
        "evidence_threshold": {"min_independent_durable_reuse": 3},
        "gate_blocks_execution": True,
        "gate_reason": "needs independent durable reuses",
        "gate_criteria": {"min_independent_durable_reuse": 3},
        "causal_evidence": {
            "readiness": {
                "durable_subjects": ["subject-a"],
                "terminal_outcomes": 1,
                "failures": 0,
                "rework": 0,
                "latest_evidence_ts": NOW - 3600,
                "ready": False,
            }
        },
        "matcher": {"field": "task_type", "operator": "in", "value": ["testgen"]},
        "kill_switch": "disable via config",
        "rollback": "revert",
        "outcome_links": [],
        "event_history": [],
    }
    base.update(over)
    return {**ea.capabilities._blank_capability("c"), **base}


def _range_ledger() -> dict:
    return {"capabilities": {"range-lane-rollout": _gated_cap()}}


ITEMS = [
    {"target": "o/r#1", "task_type": "testgen", "lane": "opener"},
    {"target": "o/r#2", "task_type": "testgen", "lane": "opener"},
    {"target": "o/r#3", "task_type": "testgen", "lane": "closer"},  # range lane refuses it
]


# --- candidates are passed ------------------------------------------------------------------------


def test_the_tick_passes_candidates_when_a_capability_is_feedable(monkeypatch, tmp_path):
    monkeypatch.setattr(ea, "feedable", lambda *a, **k: [{"capability_id": "x"}])
    calls = []

    def loader(*, gh_defer_reason=None):
        calls.append(gh_defer_reason)
        return list(ITEMS), "live"

    seen = {}
    monkeypatch.setattr(ea, "load_tick_candidates", loader)
    monkeypatch.setattr(
        ea,
        "run",
        lambda candidates, **kw: seen.update(candidates=candidates, **kw)
        or {"state": "s", "summary": "x"},
    )
    assert ea.main(["--candidates-from-backlog", "--gh-defer-reason", "rate"]) == 0
    assert calls == ["rate"]
    assert seen["candidates"] == ITEMS and seen["candidates_source"] == "live"


def test_nothing_feedable_reads_no_backlog_and_says_unread_not_zero(monkeypatch, tmp_path):
    monkeypatch.setattr(ea, "feedable", lambda *a, **k: [])
    monkeypatch.setattr(
        ea,
        "load_tick_candidates",
        lambda **_k: (_ for _ in ()).throw(AssertionError("backlog read with nothing feedable")),
    )
    monkeypatch.setattr(ea, "short_of_threshold", lambda *a, **k: [])
    out = tmp_path / "plan.json"
    assert ea.main(["--candidates-from-backlog", "--write", str(out)]) == 0
    plan = json.loads(out.read_text())
    assert plan["candidates_count"] is None
    assert plan["candidates_source"].startswith("unread: nothing feedable")
    assert "candidates unread" in plan["summary"]


def test_read_zero_candidates_is_zero_not_unread():
    plan = ea.plan([], ledger=_range_ledger(), now=NOW, env={})
    assert plan["candidates_count"] == 0 and "candidates 0" in plan["summary"]
    assert ea.plan(None, ledger=_range_ledger(), now=NOW)["state"] == "candidates_unread"


def test_the_tick_wires_both_ends():
    """Fragment pins, each unique: the tick passes candidates and hands the plan to the consumer."""
    text = (paths.REPO_ROOT / "orchestrate.sh").read_text(encoding="utf-8")
    assert text.count("evidence_args=(--json --candidates-" + "from-backlog") == 1
    assert text.count('--evidence-plan "$STAMP_DIR/evidence-' + 'acquisition-plan.json"') == 1
    assert (
        text.count('ORCH_EVIDENCE_ACQUISITION="${ORCH_EVIDENCE_' + 'ACQUISITION:-0}"') == 1
    )  # retired 2026-12-23


# --- routed items reach the consumer ---------------------------------------------------------------


def _write_plan(tmp_path: Path, env: dict) -> tuple[Path, dict]:
    """Plan against the fixture clock, then stamp it as written now: the consumer reads it at wall
    time, and a plan stamped years ago is (correctly) refused as stale."""
    path = tmp_path / "evidence-plan.json"
    result = ea.run(list(ITEMS), ledger=_range_ledger(), now=NOW, env=env, write=path)
    result["generated_at"] = int(time.time())
    path.write_text(json.dumps(result), encoding="utf-8")
    return path, result


def test_only_what_the_consumer_accepts_is_routed(tmp_path):
    _path, result = _write_plan(tmp_path, env={})
    assert result["live"] is True and result["state"] == "planned"
    (routed,) = result["routed"]
    assert routed["capability_id"] == "range-lane-rollout"
    assert routed["consumer"] == "range_lane_rollout.py:build_rollout"
    # the closer-lane item matched the capability's matcher but the range lane would refuse it
    assert routed["items"] == ["o/r#1", "o/r#2"]
    assert result["unconsumed"] == []


def _plan_router(monkeypatch):
    def plan(selected, capacity, **_kw):
        return {
            "assignments": [
                {
                    "target": i["target"],
                    "task_type": i["task_type"],
                    "lane": "opener",
                    "agent": "codex",
                }
                for i in selected
            ]
        }

    monkeypatch.setattr(rlr.router, "plan", plan)
    monkeypatch.setattr(rlr.router, "learned_ranks", lambda: {})
    monkeypatch.setattr(rlr, "_dispatch_preview", lambda decision: [])


def test_a_routed_target_reaches_the_range_lane_first_and_is_tagged(monkeypatch, tmp_path):
    _plan_router(monkeypatch)
    plan_path, result = _write_plan(tmp_path, env={})
    # Backlog order puts the routed target LAST; the daily cap of 1 must still spend on it.
    backlog = {
        "source": "test",
        "items": [
            {"target": "o/r#9", "task_type": "testgen", "lane": "opener"},
            {"target": "o/r#2", "task_type": "testgen", "lane": "opener"},
        ],
    }
    rollout = rlr.build_rollout(
        max_dispatches=1,
        backlog_payload=backlog,
        capacity_payload={},
        dry_run=True,
        evidence_plan=plan_path,
    )
    assert [row["target"] for row in rollout["selected_backlog"]] == ["o/r#2"]
    (assignment,) = rollout["decision"]["assignments"]
    assert ea.CAPABILITY_ID in assignment["capability_ids"]
    report = rollout["evidence_acquisition"]
    assert report["status"] == "routed" and report["routed"] == ["o/r#1", "o/r#2"]
    assert report["assigned"] == ["o/r#2"]
    assert report["not_assigned"] == [
        {"target": "o/r#1", "reason": "not in the backlog this run read"}
    ]


def test_a_dispatched_routed_target_is_recorded_as_used(monkeypatch, tmp_path):
    plan_path, _ = _write_plan(tmp_path, env={})
    decision = {"assignments": [{"target": "o/r#1", "capability_ids": [ea.CAPABILITY_ID]}]}
    monkeypatch.setattr(
        rlr,
        "build_rollout",
        lambda **_kw: {
            "eligible": True,
            "decision": decision,
            "counts": {},
            "evidence_acquisition": {"routed": ["o/r#1"], "dispatched": []},
        },
    )
    launched = []
    monkeypatch.setattr(rlr.dispatcher, "linked_open_prs", lambda _target: [])
    monkeypatch.setattr(
        rlr.dispatcher,
        "run",
        lambda d, dry_run=False: launched.append(d) or {"launched": [{"target": "o/r#1"}]},
    )
    beats = []
    monkeypatch.setattr(
        rlr.capabilities, "production_heartbeat", lambda cid, typ, **kw: beats.append((cid, typ))
    )
    monkeypatch.setattr(rlr.router, "HANDOFF", tmp_path / "handoff")
    monkeypatch.setattr(rlr.router, "DECISION_JSON", tmp_path / "handoff" / "decision.json")
    monkeypatch.setenv(rlr.ENV_FLAG, "1")
    argv = ["--apply", "--confirm-rollout", "--json", "--evidence-plan", str(plan_path)]
    assert rlr.main(argv) == 0
    ids = launched[0]["assignments"][0]["capability_ids"]
    assert ea.CAPABILITY_ID in ids and "range-lane-rollout" in ids
    assert (ea.CAPABILITY_ID, "success") in beats


# --- unacquirable named ------------------------------------------------------------------------------


def test_a_gate_needing_unsuppliable_evidence_is_named_unacquirable(tmp_path):
    ledger = {
        "capabilities": {
            "needs-review": _gated_cap(
                gate_criteria={"min_independent_durable_reuse": 3, "requires": ["external_review"]}
            ),
            "range-lane-rollout": _gated_cap(),
        }
    }
    plan = ea.plan(list(ITEMS), ledger=ledger, now=NOW, env={})
    assert plan["unacquirable"] == ["needs-review"]
    assert plan["buckets"] == {"unacquirable": ["needs-review"], "feedable": ["range-lane-rollout"]}
    assert "short 2 / held 1 / feedable 1" in plan["summary"]
    path = tmp_path / "p.json"
    path.write_text(json.dumps(plan))
    assert "held: needs-review (unacquirable)" in ea.render_tick_line(path)


def test_a_switch_held_capability_names_its_flag_or_says_none(monkeypatch):
    monkeypatch.delenv("ORCH_RANGE_LANE_ROLLOUT", raising=False)
    held = {"kill_switch": "restore documented default-off gate"}
    ledger = {
        "capabilities": {
            "range-lane-rollout": _gated_cap(capability_id="range-lane-rollout", **held),
            "synthesis-promotion": _gated_cap(capability_id="synthesis-promotion", **held),
        }
    }
    rows = {r["capability_id"]: r for r in ea.short_of_threshold(ledger, now=NOW)}
    assert rows["range-lane-rollout"]["bucket"] == "held_by_switch"
    assert rows["range-lane-rollout"]["switch_flags"] == ["ORCH_RANGE_LANE_ROLLOUT"]
    assert rows["synthesis-promotion"]["switch_flags"] == []


# --- flag = 0 does nothing ----------------------------------------------------------------------------


def test_flag_zero_routes_nothing_and_the_consumer_changes_nothing(monkeypatch, tmp_path):
    _plan_router(monkeypatch)
    plan_path, result = _write_plan(tmp_path, env={ea.LIVE_FLAG: "0"})
    assert result["live"] is False and result["routed"] == []
    assert ea.routed_for(plan_path, "range-lane-rollout")["status"] == "plan_shadow"
    backlog = {"source": "test", "items": [dict(i) for i in ITEMS[::-1] if i["lane"] == "opener"]}
    rollout = rlr.build_rollout(
        max_dispatches=1,
        backlog_payload=backlog,
        capacity_payload={},
        dry_run=True,
        evidence_plan=plan_path,
    )
    assert [row["target"] for row in rollout["selected_backlog"]] == ["o/r#2"]  # backlog order
    (assignment,) = rollout["decision"]["assignments"]
    assert ea.CAPABILITY_ID not in (assignment.get("capability_ids") or [])
    assert rollout["evidence_acquisition"]["routed"] == []


def test_consumer_ignores_persisted_live_plan_when_flag_is_zero(monkeypatch, tmp_path):
    """Prove rollback with a pre-existing fresh live plan under ORCH_EVIDENCE_ACQUISITION=0."""
    _plan_router(monkeypatch)
    plan_path, result = _write_plan(tmp_path, env={})
    assert result["live"] is True and result["state"] == "planned"
    assert ea.routed_for(plan_path, "range-lane-rollout")["targets"] == ["o/r#1", "o/r#2"]
    backlog = {"source": "test", "items": [dict(i) for i in ITEMS[::-1] if i["lane"] == "opener"]}
    monkeypatch.setenv(ea.LIVE_FLAG, "0")
    rollout = rlr.build_rollout(
        max_dispatches=1,
        backlog_payload=backlog,
        capacity_payload={},
        dry_run=True,
        evidence_plan=plan_path,
    )
    assert [row["target"] for row in rollout["selected_backlog"]] == ["o/r#2"]  # backlog order
    (assignment,) = rollout["decision"]["assignments"]
    assert ea.CAPABILITY_ID not in (assignment.get("capability_ids") or [])
    assert rollout["evidence_acquisition"]["routed"] == []


def test_a_stale_plan_is_refused_on_the_shared_window(tmp_path):
    plan_path, result = _write_plan(tmp_path, env={})
    at = result["generated_at"]
    fresh = ea.routed_for(plan_path, "range-lane-rollout", now=at + ea.ROUTED_MAX_AGE_S)
    stale = ea.routed_for(plan_path, "range-lane-rollout", now=at + ea.ROUTED_MAX_AGE_S + 1)
    assert fresh["targets"] == ["o/r#1", "o/r#2"]
    assert stale["status"] == "plan_stale" and stale["targets"] == []
    assert ea.routed_for(None, "x")["status"] == "no_plan_path"
    assert ea.routed_for(tmp_path / "absent.json", "x")["status"].startswith("plan_unreadable")


# --- the opener-core population (#1595) -------------------------------------------------------------


def test_a_routed_opener_core_target_goes_first_across_both_sources(monkeypatch, tmp_path):
    """#1595 made the range lane draw opener-core's startable range records beside the backlog. A
    routed target from opener-core must win the daily slot over a backlog item ahead of it."""
    _plan_router(monkeypatch)
    plan_path, _ = _write_plan(tmp_path, env={})
    now = time.time()
    opener = {
        "source": "fixture",
        "readable": True,
        "round_age_s": 60,
        "records": {
            "o/r#1": {"target": "o/r#1", "task_type": "testgen", "state": "ready", "at": now - 60}
        },
    }
    backlog = {
        "source": "test",
        "items": [{"target": "o/r#9", "task_type": "testgen", "lane": "opener"}],
    }
    rollout = rlr.build_rollout(
        max_dispatches=1,
        backlog_payload=backlog,
        opener_payload=opener,
        issue_state_fn=lambda target: {"state": "OPEN", "labels": []},
        linked_prs_fn=lambda target: [],
        capacity_payload={},
        dry_run=True,
        evidence_plan=plan_path,
    )
    assert [row["target"] for row in rollout["selected_backlog"]] == ["o/r#1"]
    (assignment,) = rollout["decision"]["assignments"]
    assert ea.CAPABILITY_ID in assignment["capability_ids"]


def test_tick_candidates_include_opener_core_ready_records(monkeypatch):
    now = time.time()
    monkeypatch.setattr(
        rlr, "_load_backlog_payload", lambda **_k: {"source": "live", "items": [dict(ITEMS[0])]}
    )
    monkeypatch.setattr(
        rlr,
        "load_opener_payload",
        lambda **_k: {
            "readable": True,
            "records": {
                "o/r#1": {"target": "o/r#1", "task_type": "testgen", "state": "ready", "at": now},
                "o/r#5": {"target": "o/r#5", "task_type": "testgen", "state": "ready", "at": now},
                "o/r#6": {"target": "o/r#6", "task_type": "testgen", "state": "started", "at": now},
            },
        },
    )
    items, source = ea.load_tick_candidates()
    assert [i["target"] for i in items] == ["o/r#1", "o/r#5"]  # deduped; started is opener-owned
    assert source == "backlog live; opener-core 1"
    monkeypatch.setattr(rlr, "load_opener_payload", lambda **_k: {"readable": False, "reason": "x"})
    monkeypatch.setattr(
        rlr, "_load_backlog_payload", lambda **_k: {"source": "cached-missing", "items": []}
    )
    unread, why = ea.load_tick_candidates()
    assert unread is None and why.startswith("unread: backlog unread: cached-missing")


def test_nothing_to_feed_still_credits_last_invocation(monkeypatch, isolated_runtime):
    """When feedable is 0 the plan has no assignments, but the lane ran and the monitor must see it."""
    ledger_path = isolated_runtime / "runtime" / "capabilities.json"
    ea.capabilities.save(
        {ea.CAPABILITY_ID: ea.capabilities._blank_capability(ea.CAPABILITY_ID)},
        ledger_path,
    )
    monkeypatch.setattr(ea.capabilities, "REG", ledger_path)
    monkeypatch.setattr(ea.capabilities, "_now", lambda: NOW)
    monkeypatch.setenv("ORCH_CAPABILITY_HEARTBEATS", "1")
    monkeypatch.setattr(ea.capabilities, "unblock", lambda *_a, **_k: {"feed": False})
    result = ea.run([], now=NOW, candidates_source="test")
    assert result["state"] == "nothing_to_feed" and result["assignments"] == []
    stored = json.loads(ledger_path.read_text(encoding="utf-8"))["capabilities"][ea.CAPABILITY_ID]
    assert stored["last_invocation"] == NOW, stored
    assert stored["last_match"] is None, stored
    assert stored["event_history"][-1]["type"] == "invocation", stored
    assert stored["event_history"][-1]["ref"] == "nothing_to_feed", stored


def test_cadence_step_links_evidence_acquisition_for_step_evidence(isolated_runtime):
    """The daily cadence step names evidence-acquisition so step_evidence can surface its stamp."""
    state_dir = isolated_runtime / "state"
    stamp = state_dir / ".last-evidence-acquisition"
    artifact = state_dir / "evidence-acquisition-plan.json"
    stamp.write_text("", encoding="utf-8")
    artifact.write_text('{"state": "nothing_to_feed"}\n', encoding="utf-8")
    os.utime(stamp, (NOW - 60, NOW - 60))
    os.utime(artifact, (NOW - 60, NOW - 60))
    steps = monitor.step_evidence(ea.CAPABILITY_ID, now=NOW, state_dir=state_dir)
    assert len(steps) == 1, steps
    assert steps[0]["step"] == "evidence-acquisition"
    assert steps[0]["stamp_age_seconds"] == 60
    assert steps[0]["artifact_age_seconds"] == 60


def test_a_short_capability_unblock_reads_by_liveness_stays_named(monkeypatch):
    """range-lane-rollout read `matched_not_invoked` on 2026-12-06 (its own population had nothing
    drainable). unblock() does not feed it, and it must still appear, bucketed by that liveness."""
    ledger = {"capabilities": {"range-lane-rollout": _gated_cap()}}
    monkeypatch.setattr(
        ea.capabilities, "classify_liveness", lambda cap, now=None: "matched_not_invoked"
    )
    (row,) = ea.short_of_threshold(ledger, now=NOW)
    assert row["bucket"] == "matched_not_invoked" and row["capability_id"] == "range-lane-rollout"
    monkeypatch.setattr(ea.capabilities, "classify_liveness", lambda cap, now=None: "observing")
    assert ea.short_of_threshold(ledger, now=NOW) == []
