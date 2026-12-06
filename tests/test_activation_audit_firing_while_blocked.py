"""A row the audit calls blocked while the ledger shows it firing is NAMED as such.

Full test, 2026-12-06: replaying the 60 stored snapshots against non-trial invocation events gave
82 blocked verdicts on five rows, and every row was running. 34 of the 82 had the row firing in the
ledger that week, and all 34 were the audit's own blind spots (closer-core, local-loop,
review-outcomes); the other 48 (opener-core, sync-core) had no ledger heartbeat, a real missing
part. Runtime evidence split the two exactly. These tests pin:

1. a blocked row with non-trial invocations in the last 7 days carries `firing_while_blocked` and
   is listed in `blocked_but_firing`; it still counts as blocked and keeps its defect;
2. a consult trial is not firing, and a firing older than the window is not either;
3. the scorecard prints the count always (0 reads as measured) and marks the row;
4. the snapshot keeps the blocked rows and the firing ones BY NAME, so precision is scorable.
"""

from __future__ import annotations

import json

import capabilities
import capability_activation_audit as audit

NOW = 1_800_000_000
DAY = 86400


def _report(tmp_path, monkeypatch, events):
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "silent_mod.py").write_text("def run():\n    return 1\n", encoding="utf-8")
    ledger = tmp_path / "capabilities.json"
    row = capabilities._blank_capability("blocked-row")
    row.update(
        status="wired",
        matcher={"kind": "tick_phase", "name": "blocked-row"},
        entrypoint="silent_mod.py:run",
        event_history=events,
    )
    capabilities.save({"blocked-row": row}, ledger)
    monkeypatch.setattr(audit, "HERE", tree)
    monkeypatch.setattr(audit, "sibling_checkouts", lambda: [])
    monkeypatch.setattr(
        audit, "_fleet_label_index", lambda use_cache=True: {"generated_at": 0, "repos": {}}
    )
    monkeypatch.setattr(audit.time, "time", lambda: NOW)
    monkeypatch.delenv("ORCH_CAPABILITY_HEARTBEATS", raising=False)
    return audit.audit(path=ledger, use_cache=True)


def _inv(ts, ref="tick"):
    return {"type": "invocation", "timestamp": ts, "ref": ref}


def test_a_blocked_row_firing_in_the_ledger_is_named_and_still_blocked(tmp_path, monkeypatch):
    rep = _report(tmp_path, monkeypatch, [_inv(NOW - DAY), _inv(NOW - 2 * DAY)])
    assert rep["by_defect"] == {"no_heartbeat": ["blocked-row"]}
    assert rep["blocked"] == 1 and rep["reachable_ids"] == []
    assert rep["blocked_but_firing"] == ["blocked-row"]
    (row,) = [r for r in rep["rows"] if r["capability_id"] == "blocked-row"]
    assert row["firing_while_blocked"] == {
        "non_trial_invocations": 2,
        "window_days": audit.FIRING_WINDOW_DAYS,
        "newest_age_days": 1.0,
    }
    card = audit.format_scorecard(rep)
    assert "of which FIRING in the ledger (last 7d): 1 (blocked-row)" in card, card
    assert "blocked-row  (FIRED 2x in the last 7d" in card, card


def test_trials_and_old_firings_are_not_firing(tmp_path, monkeypatch):
    trial = _inv(NOW - DAY, ref=capabilities.ADVICE_REF_PREFIX + "abc")
    rep = _report(tmp_path, monkeypatch, [trial, _inv(NOW - 30 * DAY)])
    assert rep["blocked"] == 1
    assert rep["blocked_but_firing"] == []
    card = audit.format_scorecard(rep)
    assert "of which FIRING in the ledger (last 7d): 0" in card, card


def test_the_snapshot_keeps_blocked_rows_by_name(tmp_path, monkeypatch):
    rep = _report(tmp_path, monkeypatch, [_inv(NOW - DAY)])
    history = tmp_path / "history.json"
    audit.record_snapshot(rep, path=history)
    (entry,) = json.loads(history.read_text())["snapshots"]
    assert entry["blocked_ids"] == ["blocked-row"]
    assert entry["blocked_but_firing"] == ["blocked-row"]
    assert entry["by_defect"] == {"no_heartbeat": 1}
