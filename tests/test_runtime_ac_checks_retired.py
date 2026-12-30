"""runtime-ac-checks is retired (owner decision 2026-12-30): nothing runs or requires it, and the
deliberate-break check, which shares its runner, is untouched."""

from __future__ import annotations

import inspect

import pytest

import break_premerge
import capabilities
import capability_advisor
import durability_sweep
import merge_guard
import runtime_ac_gate

ROW = "runtime-ac-checks"
LABELLED = {
    "target": "o/r#5",
    "lane": "closer",
    "labels": ["acceptance-criteria", "runtime-ac"],
    "title": "t",
}


@pytest.fixture
def restored(monkeypatch):
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, ROW)


def _merge(tmp_path, **kwargs):
    meta = {
        "state": "OPEN",
        "is_draft": False,
        "labels": LABELLED["labels"],
        "closing_issues": ["o/r#1"],
        "title": "t",
    }
    # The environment closer-core passes: it switches the gate ON whatever orchestrate.sh exports.
    env = {"ORCH_RUN_RUNTIME_AC": "1", "ORCH_RUNTIME_AC_ALLOW_COMMANDS": "1"}
    return merge_guard.evaluate_merge_gate(
        "o/r#5",
        dry_run=True,
        env=env,
        spec_dir=tmp_path,
        metadata_fn=lambda _t: meta,
        expected_head="a" * 40,
        **kwargs,
    )


def test_a_labelled_pr_is_not_left_waiting_on_a_proof_nothing_runs(tmp_path):
    result = _merge(tmp_path)
    assert result["blocked"] is False and result["gate"] is None


def test_an_explicit_request_for_the_proof_is_refused_not_dropped(tmp_path):
    result = _merge(tmp_path, require_runtime_ac=True)
    assert result["blocked"] is True and "retired" in result["reason"]


def test_deleting_the_record_brings_the_merge_requirement_back(tmp_path, restored, monkeypatch):
    monkeypatch.setattr(runtime_ac_gate, "_latest_closer_run", lambda *_a: (None, None))
    monkeypatch.setattr(runtime_ac_gate, "_record_gate_event", lambda **_k: None)
    monkeypatch.setattr(capabilities, "production_heartbeat", lambda *_a, **_k: None)
    assert runtime_ac_gate.required(LABELLED, tmp_path / "none.json") is True
    assert _merge(tmp_path)["blocked"] is True


def test_no_premerge_run_is_started(tmp_path):
    def spawn(*_a, **_k):
        raise AssertionError("a retired check started a run")

    status = runtime_ac_gate.premerge_status(
        "o/r#5",
        "a" * 40,
        issue="o/r#1",
        issue_body="## Acceptance Criteria\n- `pytest tests/test_a.py::test_b`",
        env={"ORCH_STATE_DIR": str(tmp_path), "ORCH_RUN_RUNTIME_AC": "1"},
        spawn=spawn,
    )
    assert status == {"state": "off"}


def test_post_merge_recheck_says_why_it_is_off(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")

    def gh(*_a, **_k):
        raise AssertionError("a retired recheck called GitHub")

    summary = durability_sweep._post_merge_rechecks(
        dry_run=False, gh=gh, now=1_798_000_000, spec_dir=tmp_path
    )
    assert summary["off"] == "runtime-ac-checks is retired"
    assert summary["attempted"] == 0


def test_unbound_where_it_was_offered_and_the_break_check_stays_bound():
    for hook in ("closer:repair", "closer:salvage"):
        bound = capability_advisor.SURFACE_BINDINGS[hook]
        assert ROW not in bound
        assert "deliberate-break-verifier" in bound


def test_the_break_check_does_not_read_the_retirement():
    for function in (
        runtime_ac_gate.recheck_merged,
        break_premerge._run_gate,
        break_premerge.spawn,
    ):
        assert "retired()" not in inspect.getsource(function)
