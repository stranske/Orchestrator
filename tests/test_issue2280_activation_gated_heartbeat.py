"""Gated capabilities still get a heartbeat reach check (#2280)."""

from __future__ import annotations

import capability_activation_audit as audit


def test_a_gated_row_off_the_path_is_named(monkeypatch):
    cap = {
        "status": "wired",
        "matcher": {"kind": "env", "name": "ORCH_STRATEGY_EXPERIMENT", "equals": "1"},
        "entrypoint": "strategy_experiment.py",
    }
    monkeypatch.setattr(
        audit,
        "heartbeat_reachable",
        lambda _cap: {"status": "off_path", "detail": "heartbeat only in main()"},
    )
    row = audit.audit_capability(
        "strategy-experiments",
        cap,
        emittable=set(),
        templates=set(),
        label_index={"repos": {}},
    )
    assert row["entry_class"] == audit.ENTRY_GATED
    assert row["reachable"] is False
    assert "gated, off the path" in row["notes"]
