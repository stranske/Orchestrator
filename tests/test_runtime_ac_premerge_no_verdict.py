"""runtime-ac-checks pre-merge: a judged head is never lost as "no verdict".

2026-12-13: all 19 merge heads the pre-merge check finished with no verdict fell into two classes,
and neither was a head the check could not judge:
- 8 `OperationalError: database is locked`: the run computed its verdict, then the Brain event write
  met a held write lock (5 s busy timeout), raised, and `premerge_run` recorded `no_verdict`;
- 11 `verdict NEEDS_REVIEW`: every executable check PASSED and only criteria with a manual check were
  unjudged, which `classify_premerge` filed as no verdict.
These tests pin both repairs, and that an executable check which could not run still leaves the head
without a verdict, naming that check."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import sys
from contextlib import closing

import pytest

import capabilities
import feedback
import runtime_ac_gate as g


@pytest.fixture(autouse=True)
def _runtime_ac_restored(monkeypatch):
    """These tests cover the check as it runs when restored; its retirement (2026-12-30) has its own
    file, test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)


BODY = """## Tasks
- [ ] Show the recorded result.
## Acceptance Criteria
- Named test: `tests/test_example.py::test_one`.
- Inspect the real portal's recorded state.
## Non-Goals
- No deployment.
"""
HEAD = "a" * 40


@pytest.fixture
def private_brain(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(g, "_worktree_interpreter", lambda _worktree, **_k: sys.executable)
    with feedback._conn():
        pass
    g.author_keepalive_spec(
        "owner/repo",
        {"number": 2, "body": "Closes #1", "headRefOid": HEAD},
        "fixture",
        issue_fetch_fn=lambda *_: BODY,
        spec_dir=tmp_path,
    )
    return tmp_path


@contextlib.contextmanager
def _held_write_lock(path):
    with closing(sqlite3.connect(str(path), timeout=1)) as holder:
        holder.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            holder.rollback()


def test_a_held_brain_lock_keeps_the_premerge_observation(private_brain, monkeypatch):
    with _held_write_lock(private_brain / "brain.db"):
        got = g.observe_shadow_spec(
            "owner/repo#2",
            "premerge:x",
            spec_dir=private_brain,
            env={},
            keep_verdict_on_brain_lock=True,
        )
    assert got["gate_event"] is None
    assert got.get("pending_brain_event")
    assert "brain_event_error" not in got
    assert got["status"] == "planned"  # the observation itself is returned, not discarded


def test_other_callers_still_raise_on_a_brain_lock(private_brain, monkeypatch):
    # For the keepalive ingest the event IS the record: a lost write must surface, never pass.
    def locked(**_kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(feedback, "record_runtime_ac_gate_event", locked)
    with pytest.raises(sqlite3.OperationalError):
        g.observe_shadow_spec("owner/repo#2", "ingest:x", spec_dir=private_brain, env={})


def test_the_premerge_write_waits_longer_and_other_errors_still_raise(private_brain, monkeypatch):
    seen = {}

    def broken(**kwargs):
        seen.update(kwargs)
        raise sqlite3.OperationalError("no such table: completion_events")

    monkeypatch.setattr(feedback, "record_runtime_ac_gate_event", broken)
    got = g.observe_shadow_spec(
        "owner/repo#2",
        "premerge:x",
        spec_dir=private_brain,
        env={},
        keep_verdict_on_brain_lock=True,
    )
    assert got.get("pending_brain_event")
    with pytest.raises(sqlite3.OperationalError):
        g.record_gate_event_waiting(
            got["pending_brain_event"],
            deadline_s=g.PREMERGE_BRAIN_BUSY_S,
            attempt_s=g.PREMERGE_BRAIN_ATTEMPT_S,
            sleep=lambda _s: None,
        )
    # Since #1793 the deadline is retried in attempts: the first attempt waits one attempt's
    # length, longer than the default 5 s, and a non-lock error is not retried.
    assert seen["busy_timeout_s"] == g.PREMERGE_BRAIN_ATTEMPT_S > 5
    assert g.PREMERGE_BRAIN_BUSY_S >= g.PREMERGE_BRAIN_ATTEMPT_S


def _gate(*checks):
    return {"criteria": [{"id": "AC", "checks": [dict(c) for c in checks]}]}


def test_incomplete_checks_separate_manual_from_executable():
    incomplete, passed = g._incomplete_checks(
        _gate(
            {"id": "T1", "type": "command", "status": "PASS"},
            {"id": "M1", "type": "manual", "status": "NEEDS_REVIEW", "reason": "manual"},
            {"id": "T2", "type": "command", "status": "MISSING", "reason": "no result supplied"},
        )
    )
    assert passed == 1
    assert [(c["id"], c["type"], c["status"]) for c in incomplete] == [
        ("M1", "manual", "NEEDS_REVIEW"),
        ("T2", "command", "MISSING"),
    ]


def test_needs_review_with_only_manual_gaps_is_a_pass():
    got = g.classify_premerge(
        {
            "status": "executed",
            "verdict": "NEEDS_REVIEW",
            "incomplete": [{"id": "M1", "type": "manual", "status": "NEEDS_REVIEW"}],
            "executed_passed": 3,
        }
    )
    assert got == {"state": "pass", "manual_unjudged": 1}


def test_an_executable_check_that_could_not_run_stays_without_a_verdict_and_is_named():
    got = g.classify_premerge(
        {
            "status": "executed",
            "verdict": "NEEDS_REVIEW",
            "incomplete": [
                {"id": "M1", "type": "manual", "status": "NEEDS_REVIEW"},
                {"id": "T2", "type": "command", "status": "NEEDS_REVIEW", "reason": "collection"},
            ],
            "executed_passed": 2,
        }
    )
    assert got["state"] == "no_verdict"
    assert "T2 NEEDS_REVIEW: collection" in got["reason"] and "M1" not in got["reason"]


def test_nothing_executed_is_never_a_pass():
    got = g.classify_premerge(
        {
            "status": "executed",
            "verdict": "NEEDS_REVIEW",
            "incomplete": [{"id": "M1", "type": "manual", "status": "NEEDS_REVIEW"}],
            "executed_passed": 0,
        }
    )
    assert got == {"state": "no_verdict", "reason": "no executable check passed"}


def test_an_older_observation_without_the_detail_keeps_the_old_reading():
    got = g.classify_premerge({"status": "executed", "verdict": "NEEDS_REVIEW"})
    assert got == {"state": "no_verdict", "reason": "verdict NEEDS_REVIEW"}


def test_a_lock_note_travels_onto_the_record_with_its_verdict():
    got = g.classify_premerge(
        {"status": "executed", "verdict": "PASS", "brain_event_error": "OperationalError: locked"}
    )
    assert got == {"state": "pass", "brain_event_error": "OperationalError: locked"}


def test_premerge_run_records_a_manual_only_head_as_checked(tmp_path, monkeypatch):
    env = {"ORCH_STATE_DIR": str(tmp_path)}
    # The run's own per-head spec (it never reads the shared shadow spec).
    own = g.spec_path("o/r#5", spec_dir=g.premerge_spec_dir("o/r#5", HEAD, env), env=env)
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("{}")

    class Prov:
        @staticmethod
        @contextlib.contextmanager
        def temporary_exact_head_worktree(target, head):
            yield str(tmp_path / "wt")

    seen = {}

    def observe(*_a, **k):
        seen.update(k)
        return {
            "status": "executed",
            "verdict": "NEEDS_REVIEW",
            "head_failure": None,
            "incomplete": [{"id": "M1", "type": "manual", "status": "NEEDS_REVIEW"}],
            "executed_passed": 3,
            "brain_event_error": "OperationalError: database is locked",
        }

    monkeypatch.setattr(g, "observe_shadow_spec", observe)
    rec = g.premerge_run("o/r#5", HEAD, "o/r#1", env=env, provision_mod=Prov)
    assert seen["keep_verdict_on_brain_lock"] is True
    assert rec["state"] == "pass" and rec["manual_unjudged"] == 1
    assert json.loads(g.premerge_path("o/r#5", HEAD, env).read_text())["state"] == "pass"
    rep = g.premerge_report(env=env, post_merge=[], arms={})
    assert rep["checked"] == 1 and rep["manual_only_pass"] == 1
    line = g.format_premerge_report(rep)
    assert "of 1 merge heads checked (pass 1 (1 with only manual criteria unjudged)" in line
