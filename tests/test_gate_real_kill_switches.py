"""Gates whose switch defaults ON must not read as "held by a default-off flag".

Every KNOWN_GATES entry without a declared `kill_switch` is seeded with the prose "restore
documented default-off gate", and `capabilities._has_default_off_switch` reads that prose as a
default-off hold. evidence_acquisition then refused to feed synthesis-promotion ("switch with no
mapped flag") although its switch, ORCH_FOLLOWUP_SHIP_GATE, defaults to 1 (2026-12-06). The rows
the owner switched on that day carried the same stale prose.
"""

from __future__ import annotations

import pytest

import capabilities

DEFAULT_ON = {
    "synthesis-promotion": "ORCH_FOLLOWUP_SHIP_GATE=0",
    "strategy-experiments": "ORCH_STRATEGY_EXPERIMENT=0",
    "range-lane-rollout": "ORCH_RANGE_LANE_ROLLOUT=0",
}


def test_default_on_gates_declare_their_real_kill_switch():
    for cap_id, switch in DEFAULT_ON.items():
        declared = capabilities.KNOWN_GATES[cap_id]
        assert declared["kill_switch"].startswith(switch), cap_id
        assert not capabilities._has_default_off_switch(declared), cap_id


def test_a_fresh_ledger_carries_the_real_switch_not_the_seed_prose(tmp_path, monkeypatch):
    path = tmp_path / "capabilities.json"
    monkeypatch.setenv("ORCH_CAPABILITIES_PATH", str(path))
    ledger = capabilities.load(path)
    for cap_id, switch in DEFAULT_ON.items():
        row = ledger[cap_id]
        assert row["kill_switch"].startswith(switch), (cap_id, row["kill_switch"])
        assert not capabilities._has_default_off_switch(row), cap_id


def test_a_gate_without_a_declared_switch_still_reads_as_default_off():
    # The seed prose keeps its meaning for gates that declare nothing: only a declared switch
    # changes the verdict, so this change cannot open a gate that is genuinely held.
    undeclared = [k for k, v in capabilities.KNOWN_GATES.items() if "kill_switch" not in v]
    assert undeclared
    row = {"kill_switch": "restore documented default-off gate"}
    assert capabilities._has_default_off_switch(row)


def test_an_existing_ledger_with_the_seed_prose_is_reconciled_to_the_real_switch(tmp_path):
    # The live ledger already holds these rows with the seed prose; reconciliation must replace it.
    path = tmp_path / "capabilities.json"
    ledger = capabilities.load(path)
    for cap_id in DEFAULT_ON:
        ledger[cap_id]["kill_switch"] = "restore documented default-off gate"
    capabilities.save(ledger, path)
    reloaded = capabilities.load(path)
    for cap_id, switch in DEFAULT_ON.items():
        assert reloaded[cap_id]["kill_switch"].startswith(switch), cap_id


NOW = 1_700_000_000


def _starved(kill_switch: str) -> dict:
    """An evidence-starved gate that reaches unblock()'s switch decision (no failures, short)."""
    row = {
        **capabilities._blank_capability("c"),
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
        "matcher": {"field": "task_type", "operator": "in", "value": ["implement"]},
        "rollback": "revert",
        "outcome_links": [],
        "event_history": [],
    }
    row["kill_switch"] = kill_switch
    return row


def test_reconciled_synthesis_promotion_is_feedable_with_its_switch_on_or_unset(
    tmp_path, monkeypatch
):
    path = tmp_path / "capabilities.json"
    switch = capabilities.load(path)["synthesis-promotion"]["kill_switch"]
    monkeypatch.delenv("ORCH_FOLLOWUP_SHIP_GATE", raising=False)
    assert capabilities.unblock(_starved(switch), now=NOW)["feed"] is True
    monkeypatch.setenv("ORCH_FOLLOWUP_SHIP_GATE", "1")
    assert capabilities.unblock(_starved(switch), now=NOW)["feed"] is True


def test_a_declared_switch_set_off_keeps_the_gate_unfeedable(monkeypatch):
    for cap_id, switch in DEFAULT_ON.items():
        name = switch.split("=")[0]
        monkeypatch.setenv(name, "0")
        verdict = capabilities.unblock(
            _starved(capabilities.KNOWN_GATES[cap_id]["kill_switch"]), now=NOW
        )
        assert verdict["feed"] is False, cap_id
        assert f"{name}=0" in verdict["blocker"], verdict
        monkeypatch.setenv(name, "1")
        verdict = capabilities.unblock(
            _starved(capabilities.KNOWN_GATES[cap_id]["kill_switch"]), now=NOW
        )
        assert verdict["feed"] is True, (cap_id, verdict)


@pytest.mark.parametrize("setting", [" 0 ", "false", "off", "  FaLsE  ", "\tOfF\t"])
def test_synthesis_promotion_respects_normalized_disabled_settings(monkeypatch, setting):
    switch = capabilities.KNOWN_GATES["synthesis-promotion"]["kill_switch"]
    monkeypatch.setenv("ORCH_FOLLOWUP_SHIP_GATE", setting)
    verdict = capabilities.unblock(_starved(switch), now=NOW)
    assert verdict["feed"] is False
    assert "ORCH_FOLLOWUP_SHIP_GATE=0" in verdict["blocker"]


def test_a_list_valued_switch_counts_when_its_value_is_listed(monkeypatch):
    row = _starved("ORCH_DISABLE_STEPS=route-weights-export")
    monkeypatch.setenv("ORCH_DISABLE_STEPS", "other,route-weights-export")
    assert capabilities.unblock(row, now=NOW)["feed"] is False
    monkeypatch.setenv("ORCH_DISABLE_STEPS", "other")
    assert capabilities.unblock(row, now=NOW)["feed"] is True
