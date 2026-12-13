"""Owner decision 2026-12-13: feature-reflection-cli is retired, folded into feature-scan.

Value chain at the decision: demand 113, invocation 79, usable 0 (by construction: `apply_scan` has
been held since 2026-08-21, so the row could never produce a usable result). The dedup lead it was
meant to carry reaches builders through feature-scan -> `capability_admission --preflight` (#1715).

Retired means the row reads `retired` by decision and nothing credits it any more, so the firing
monitor does not report it as `retired_but_invoked` every day the feature-scan step runs.
"""

from __future__ import annotations

import capabilities
import feature_scan
import features
import value_chain_monitor as monitor

NAME = "feature-reflection-cli"
NOW = 1_800_000_000


def test_the_row_is_retired_by_decision_and_leaves_the_monitor(tmp_path):
    path = tmp_path / "capabilities.json"
    for name in ("feature-scan", NAME):
        capabilities.register(name, {"status": "wired"}, path)
    ledger = capabilities.load(path)
    assert ledger[NAME]["status"] == "retired", ledger[NAME]["status"]
    assert ledger[NAME]["event_history"][-1]["evidence_refs"] == [
        capabilities.DECLARED_RETIREMENTS[NAME]["evidence_ref"]
    ]
    assert ledger["feature-scan"]["status"] != "retired"
    rows = monitor.report(now=NOW, path=path, env={}, inputs={})["rows"]
    named = {row["capability"] for row in rows}
    assert "feature-scan" in named, named
    assert NAME not in named, named


def test_the_feature_scan_step_credits_only_feature_scan(monkeypatch):
    credited = []
    monkeypatch.setattr(
        capabilities,
        "production_heartbeat",
        lambda cid, event_type, ref=None: credited.append(cid),
    )
    feature_scan._capability_heartbeat()
    features._capability_heartbeat()
    assert credited == ["feature-scan"], credited
