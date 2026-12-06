"""Gates whose switch defaults ON must not read as "held by a default-off flag".

Every KNOWN_GATES entry without a declared `kill_switch` is seeded with the prose "restore
documented default-off gate", and `capabilities._has_default_off_switch` reads that prose as a
default-off hold. evidence_acquisition then refused to feed synthesis-promotion ("switch with no
mapped flag") although its switch, ORCH_FOLLOWUP_SHIP_GATE, defaults to 1 (2026-12-06). The rows
the owner switched on that day carried the same stale prose.
"""

from __future__ import annotations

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
