"""The shadow path's slots and grades (ORCH-ANCHOR: shadow-execution-slot), 2026-12-15.

Measured before this change, over the Brain's shadow executions (last event per PR head):
- 150 heads whose named checks were SKIPped by the command opt-in all graded FAIL with no test run,
  and the evidence kept no reason for any of their 565 SKIP rows;
- since 2026-12-11, 685 shadow observations were refused for budget while 22 of 73 executions re-ran
  a head already executed and 14 ran specs holding no executable check.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager

import pytest

import capabilities
import feedback
import keepalive_outcomes
import provision
import runtime_ac
import runtime_ac_gate as gate


@pytest.fixture(autouse=True)
def _runtime_ac_restored(monkeypatch):
    """These tests cover the check as it runs when restored; its retirement (2026-12-30) has its own
    file, test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)


MACHINE_NODE = "python3 -m pytest -p no:cov tests/test_example.py::test_one"
UNADMITTED = "python3 tools/check_pins.py"

EXECUTABLE_BODY = """## Tasks
- [ ] Do the thing.
## Acceptance Criteria
- Named test: `tests/test_example.py::test_one`.
"""
MANUAL_BODY = """## Tasks
- [ ] Do the thing.
## Acceptance Criteria
- Verify the dashboard shows the new column.
"""


@pytest.fixture
def private_brain(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(gate, "_worktree_interpreter", lambda _worktree, **_k: sys.executable)
    monkeypatch.delenv("ORCH_RUNTIME_AC_ALLOW_COMMANDS", raising=False)
    monkeypatch.delenv(runtime_ac.PYTEST_NODE_FLAG, raising=False)
    with feedback._conn():
        pass
    return tmp_path


def _git_env():
    env = os.environ.copy()
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"):
        env.pop(key, None)
    return env


def _repo(path):
    path.mkdir()
    for args in (
        ["init", "-q"],
        [
            "-c",
            "user.name=T",
            "-c",
            "user.email=t@example.invalid",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
    ):
        subprocess.run(
            ["git", "-C", str(path), *args], check=True, capture_output=True, env=_git_env()
        )
    return subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"], text=True, env=_git_env()
    ).strip()


def _shadow_spec(spec_dir, target, command, *, check_type="command"):
    spec = gate._command_spec("unused", command)
    spec["verification"]["shadow_only"] = True
    spec["verification"]["target"] = target
    spec["acceptance_criteria"][0]["checks"][0]["type"] = check_type
    path = gate.spec_path(target, spec_dir=spec_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec), encoding="utf-8")
    return spec


# --- a SKIP is unrunnable, never FAIL ------------------------------------------------------------


def test_a_skipped_named_check_grades_needs_review_with_its_reason(private_brain):
    checkout = private_brain / "checkout"
    head = _repo(checkout)
    target = "owner/repo#7"
    _shadow_spec(private_brain / "specs", target, UNADMITTED)

    result = gate.observe_shadow_spec(
        target,
        "fixture",
        spec_dir=private_brain / "specs",
        env={"ORCH_RUN_RUNTIME_AC": "1"},
        worktree=str(checkout),
        head_sha=head,
    )

    assert result["status"] == "executed"
    assert result["verdict"] == "NEEDS_REVIEW"
    event = [r for r in feedback.runtime_ac_gate_events() if r["gate_status"] == "executed"][0]
    assert event["verifier_verdict"] == "NEEDS_REVIEW"
    (row,) = event["audit_evidence"]
    assert row["status"] == "SKIP" and row["returncode"] is None
    assert "allow-command-checks" in row["reason"]
    # Kept out of every false-FAIL and would-fail count.
    assert event["false_fail_audit"] is None
    weekly = gate.shadow_summary(now=int(time.time()))
    assert weekly["would_fail"] == 0 and weekly["false_fail_count"] == 0
    # The pre-merge classification of the same observation is unchanged in STATE (no verdict),
    # and now names the skipped check instead of "verdict FAIL".
    classified = gate.classify_premerge(result)
    assert classified["state"] == "no_verdict"
    assert "AC1-CMD SKIP" in classified["reason"]


def _run(rows, verdict):
    return {"check_results": rows, "gate": {"verdict": verdict}}


def test_shadow_verdict_keeps_real_failures_and_unblocks_only_unrunnable_rows():
    spec = gate._command_spec("unused", UNADMITTED)
    skip = {"id": "AC1-CMD", "type": "command", "status": "SKIP", "reason": "opt-in"}
    assert gate.shadow_verdict(spec, _run([skip], "FAIL")) == "NEEDS_REVIEW"
    # A real failure on the same head still fails it.
    two = json.loads(json.dumps(spec))
    two["acceptance_criteria"][0]["checks"].append(
        {**two["acceptance_criteria"][0]["checks"][0], "id": "AC1-CMD2"}
    )
    two["verdict_policy"]["required_check_ids"] = ["AC1-CMD", "AC1-CMD2"]
    fail = {"id": "AC1-CMD2", "type": "command", "status": "FAIL", "returncode": 1}
    assert gate.shadow_verdict(two, _run([skip, fail], "FAIL")) == "FAIL"
    # A non_regression result row that SKIPped is unrunnable too (evaluate_results blocks any
    # non-PASS row by the row's own type, which is only ever a result-row type).
    nr_skip = {**skip, "type": "non_regression"}
    assert runtime_ac.evaluate_results(spec, {"check_results": [nr_skip]})["verdict"] == "FAIL"
    assert gate.shadow_verdict(spec, _run([nr_skip], "FAIL")) == "NEEDS_REVIEW"
    # A timeout, a runner error and an UNSAFE refusal carry no test result either (the 5
    # Counter_Risk heads after the #1871 deploy: four 120 s timeouts each, graded FAIL).
    for status, reason in (("ERROR", "timed out after 120s"), ("UNSAFE", None)):
        row = {"id": "AC1-CMD", "type": "command", "status": status, "reason": reason}
        assert runtime_ac.evaluate_results(spec, {"check_results": [row]})["verdict"] == "FAIL"
        assert gate.shadow_verdict(spec, _run([row], "FAIL")) == "NEEDS_REVIEW"
        assert gate.shadow_verdict(two, _run([row, fail], "FAIL")) == "FAIL"
    # Nothing else is regraded.
    assert gate.shadow_verdict(spec, _run([fail], "FAIL")) == "FAIL"
    assert gate.shadow_verdict(spec, _run([], "PASS")) == "PASS"


def test_a_deliberate_break_local_verify_could_not_perform_is_an_error_row_not_a_fail():
    check = {"id": "AC1-BREAK", "type": "deliberate_break", "command": "local_verify.py ..."}

    def grade(payload, returncode=1):
        done = subprocess.CompletedProcess([], returncode, json.dumps(payload), "")
        return runtime_ac._completed_result(check, done, 0.1)

    could_not = grade({"verdict": "ERROR", "error": "no test paths supplied or detected"})
    assert could_not["status"] == "ERROR"
    assert could_not["reason"] == "no test paths supplied or detected"
    assert grade({})["status"] == "ERROR"  # output not read: no verdict at all
    # Findings about the tests stay FAIL; ERROR still blocks the enforcing gate.
    assert grade({"verdict": "FAIL_HOLLOW", "reason": "still pass on base"})["status"] == "FAIL"
    assert grade({"verdict": "FAIL_BROKEN", "reason": "candidate fails"})["status"] == "FAIL"
    assert "ERROR" in runtime_ac.BLOCKING_STATUSES


def test_evidence_keeps_a_bounded_reason_for_every_row_that_did_not_pass():
    rows = [
        {
            "id": "a",
            "type": "command",
            "status": "SKIP",
            "command": UNADMITTED,
            "reason": "x" * 500,
        },
        {
            "id": "b",
            "type": "command",
            "status": "PASS",
            "command": MACHINE_NODE,
            "returncode": 0,
            "reason": "ignored",
        },
        {"id": "c", "type": "command", "status": "ERROR", "command": UNADMITTED, "error": "boom"},
    ]
    evidence = gate._check_evidence(rows, "/w")
    assert evidence[0]["reason"] == "x" * gate.EVIDENCE_REASON_CHARS
    assert evidence[1]["reason"] is None
    assert evidence[2]["reason"] == "boom"


# --- which heads deserve a slot ------------------------------------------------------------------


def test_shadow_execution_skip_reasons(private_brain):
    specs = private_brain / "specs"
    gate.author_keepalive_spec(
        "owner/repo",
        {"number": 1, "body": "Closes #1", "headRefOid": "a" * 40},
        "f",
        issue_fetch_fn=lambda *_: MANUAL_BODY,
        spec_dir=specs,
    )
    gate.author_keepalive_spec(
        "owner/repo",
        {"number": 2, "body": "Closes #2", "headRefOid": "a" * 40},
        "f",
        issue_fetch_fn=lambda *_: EXECUTABLE_BODY,
        spec_dir=specs,
    )
    _shadow_spec(specs, "owner/repo#3", UNADMITTED)
    # A mixed-case target needs its own spec file: a case-sensitive filesystem (CI's) would not
    # find owner/repo#2's spec under Owner/Repo#2, which macOS's case-insensitive one hides.
    gate.author_keepalive_spec(
        "Owner/Repo",
        {"number": 2, "body": "Closes #2", "headRefOid": "a" * 40},
        "f",
        issue_fetch_fn=lambda *_: EXECUTABLE_BODY,
        spec_dir=specs,
    )
    head = "b" * 40
    ran = {"status": "PASS", "type": "command", "command": MACHINE_NODE, "returncode": 0}
    skipped_now_admitted = {"status": "SKIP", "type": None, "command": MACHINE_NODE}
    skipped_still_gated = {"status": "SKIP", "type": "command", "command": UNADMITTED}

    def skip(target, index):
        return gate.shadow_execution_skip(
            target, head, spec_dir=specs, env={}, executed_heads=index
        )

    assert skip("owner/repo#1", {}) == gate.SHADOW_NO_EXECUTABLE_CHECK
    assert skip("owner/repo#2", {}) is None
    assert (
        skip("owner/repo#2", {("owner/repo#2", head): [ran]}) == gate.SHADOW_HEAD_ALREADY_EXECUTED
    )
    # Target case never splits one PR into two.
    assert (
        skip("Owner/Repo#2", {("owner/repo#2", head): [ran]}) == gate.SHADOW_HEAD_ALREADY_EXECUTED
    )
    # A prior run whose SKIP the current admission would execute is run again (the #1677 heads).
    assert skip("owner/repo#2", {("owner/repo#2", head): [skipped_now_admitted]}) is None
    # ... and one whose SKIP is still gated is not (it would only SKIP again).
    assert skip("owner/repo#2", {("owner/repo#2", head): [skipped_still_gated]}) == (
        gate.SHADOW_HEAD_ALREADY_EXECUTED
    )
    # An all-gated command spec has no executable check while the opt-in is off ...
    assert skip("owner/repo#3", {}) == gate.SHADOW_NO_EXECUTABLE_CHECK
    # ... and has one with it on.
    assert (
        gate.shadow_execution_skip(
            "owner/repo#3",
            head,
            spec_dir=specs,
            env={"ORCH_RUNTIME_AC_ALLOW_COMMANDS": "1"},
            executed_heads={},
        )
        is None
    )
    # An unread index refuses nothing (fail toward motion); a missing spec keeps its old path.
    assert skip("owner/repo#2", None) is None
    assert skip("owner/repo#99", {}) is None


def test_executed_heads_index_reads_the_latest_execution_and_none_when_unread(monkeypatch, capsys):
    rows = [
        {
            "shadow_only": True,
            "gate_status": "executed",
            "target": "O/R#1",
            "observed_head_sha": "h",
            "created_ts": 1,
            "audit_evidence": [{"status": "SKIP"}],
        },
        {
            "shadow_only": True,
            "gate_status": "executed",
            "target": "o/r#1",
            "observed_head_sha": "h",
            "created_ts": 2,
            "audit_evidence": [{"status": "PASS"}],
        },
        {
            "shadow_only": True,
            "gate_status": "planned",
            "target": "o/r#2",
            "observed_head_sha": "h",
            "created_ts": 3,
        },
        {
            "shadow_only": False,
            "gate_status": "executed",
            "target": "o/r#3",
            "observed_head_sha": "h",
            "created_ts": 3,
        },
    ]
    assert gate.shadow_executed_heads(events=rows) == {("o/r#1", "h"): [{"status": "PASS"}]}
    assert gate.shadow_executed_heads(events=[]) == {}

    # A FAIL graded only from a SKIP (before shadow_verdict) is left out so the head runs once more;
    # its regraded NEEDS_REVIEW row, written later, closes it again. A real FAIL is kept.
    stale = {
        "shadow_only": True,
        "gate_status": "executed",
        "target": "o/r#4",
        "observed_head_sha": "h",
        "created_ts": 5,
        "verifier_verdict": "FAIL",
        "audit_evidence": [{"status": "PASS"}, {"status": "SKIP"}],
    }
    real = dict(stale, target="o/r#5", audit_evidence=[{"status": "FAIL"}, {"status": "SKIP"}])
    timed_out = dict(stale, target="o/r#6", audit_evidence=[{"status": "ERROR"}])
    assert gate.shadow_stale_skip_fail(timed_out)
    assert not gate.shadow_stale_skip_fail(dict(stale, audit_evidence=[{"status": "PASS"}]))
    regraded = dict(stale, created_ts=6, verifier_verdict="NEEDS_REVIEW")
    assert gate.shadow_stale_skip_fail(stale) and not gate.shadow_stale_skip_fail(real)
    assert ("o/r#4", "h") not in gate.shadow_executed_heads(events=[stale])
    assert ("o/r#5", "h") in gate.shadow_executed_heads(events=[real])
    assert ("o/r#4", "h") in gate.shadow_executed_heads(events=[stale, regraded])
    # Only the LATEST row decides: an older clean row does not hide a later stale FAIL.
    older = dict(regraded, created_ts=1)
    assert ("o/r#4", "h") not in gate.shadow_executed_heads(events=[older, stale])

    def unread(**_k):
        raise RuntimeError("brain unreadable")

    monkeypatch.setattr(feedback, "runtime_ac_gate_events", unread)
    assert gate.shadow_executed_heads() is None
    assert "brain unreadable" in capsys.readouterr().err


def _pr(number, head):
    return {
        "number": number,
        "state": "OPEN",
        "title": "Delivery",
        "body": f"Closes #{number}",
        "headRefName": f"codex/issue-{number}",
        "headRefOid": head,
        "labels": [{"name": "agent:codex"}],
        "author": {"login": "stranske"},
        "createdAt": "2026-12-15T10:00:00Z",
        "updatedAt": "2026-12-15T10:00:00Z",
    }


def test_ingest_spends_its_slot_on_a_head_that_has_a_check_to_run(private_brain, monkeypatch):
    checkout = private_brain / "checkout"
    head = _repo(checkout)
    calls = []

    @contextmanager
    def provider(target, requested_head):
        calls.append(target)
        yield str(checkout)

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", provider, raising=False)
    monkeypatch.setattr(keepalive_outcomes, "_gh_throttle", lambda _: None)
    monkeypatch.setattr(
        runtime_ac,
        "run_verification",
        lambda *_a, **_k: {"gate": {"verdict": "PASS"}, "check_results": []},
    )
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setenv(gate.SHADOW_BUDGET_FLAG, "1")
    bodies = {20: MANUAL_BODY, 21: EXECUTABLE_BODY, 22: EXECUTABLE_BODY}
    kwargs = {
        "_pr_fetch_fn": lambda *_: [_pr(n, head) for n in (20, 21, 22)],
        "_issue_fetch_fn": lambda _repo, number: bodies[number],
        "_spec_dir": private_brain / "specs",
    }
    first = keepalive_outcomes.ingest_keepalive_outcomes(["owner/repo"], **kwargs)
    # The manual-only PR does not take the one slot from the executable PR behind it.
    assert calls == ["owner/repo#21"]
    assert first["runtime_ac_shadow_slots"] == {
        "limit": 1,
        "used": 1,
        "refused_for_budget": 1,
        "head_already_executed": 0,
        "no_executable_check": 1,
        # An offline run reads no PR file list, so no break is derived for the manual-only PR.
        "derived": 0,
        "derive_files_unread": 1,
    }
    reasons = {(r["target"], r["terminal_reason"]) for r in feedback.runtime_ac_gate_events()}
    assert ("owner/repo#20", gate.SHADOW_NO_EXECUTABLE_CHECK) in reasons
    assert ("owner/repo#22", "shadow_execution_budget") in reasons

    # Next ingest, same heads: the executed head steps aside and the refused one gets the slot.
    second = keepalive_outcomes.ingest_keepalive_outcomes(["owner/repo"], **kwargs)
    assert calls == ["owner/repo#21", "owner/repo#22"]
    # Fully drained: every count is a real zero, never an absent key.
    assert second["runtime_ac_shadow_slots"] == {
        "limit": 1,
        "used": 1,
        "refused_for_budget": 0,
        "head_already_executed": 1,
        "no_executable_check": 1,
        "derived": 0,
        "derive_files_unread": 1,
    }
    third = keepalive_outcomes.ingest_keepalive_outcomes(["owner/repo"], **kwargs)
    assert calls == ["owner/repo#21", "owner/repo#22"]
    assert third["runtime_ac_shadow_slots"]["used"] == 0
    assert third["runtime_ac_shadow_slots"]["refused_for_budget"] == 0
    assert third["runtime_ac_shadow_slots"]["head_already_executed"] == 2


def test_ingest_with_an_unread_index_executes_as_before(private_brain, monkeypatch):
    checkout = private_brain / "checkout"
    head = _repo(checkout)
    calls = []

    @contextmanager
    def provider(target, requested_head):
        calls.append(target)
        yield str(checkout)

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", provider, raising=False)
    monkeypatch.setattr(keepalive_outcomes, "_gh_throttle", lambda _: None)
    monkeypatch.setattr(
        runtime_ac,
        "run_verification",
        lambda *_a, **_k: {"gate": {"verdict": "PASS"}, "check_results": []},
    )
    monkeypatch.setattr(gate, "shadow_executed_heads", lambda **_k: None)
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    kwargs = {
        "_pr_fetch_fn": lambda *_: [_pr(21, head)],
        "_issue_fetch_fn": lambda *_: EXECUTABLE_BODY,
        "_spec_dir": private_brain / "specs",
    }
    keepalive_outcomes.ingest_keepalive_outcomes(["owner/repo"], **kwargs)
    keepalive_outcomes.ingest_keepalive_outcomes(["owner/repo"], **kwargs)
    assert calls == ["owner/repo#21", "owner/repo#21"]


# --- a deliberate break's passing output is its finding, never a false FAIL ----------------------

HOLLOW = {
    "id": "AC1-BREAK",
    "type": "deliberate_break",
    "status": "FAIL",
    "command": "python3 -B /m/local_verify.py --worktree /w --test-cmd 'python3 -m pytest t.py'",
    "returncode": 1,
    "stdout_tail": '{"verdict": "FAIL_HOLLOW", "green": "3 passed", "red": "3 passed"}',
    "reason": "candidate tests still pass against the base implementation",
}
FALSE_CMD = {
    "id": "AC2-CMD",
    "type": "command",
    "status": "FAIL",
    "command": "python3 -m pytest -p no:cov t.py::test_a",
    "returncode": 1,
    "stdout_tail": "1 passed",
}


def _stored(evidence, audit=True):
    return {
        "shadow_only": True,
        "gate_status": "executed",
        "target": "o/r#1",
        "observed_head_sha": "a" * 40,
        "created_ts": 100,
        "verifier_verdict": "FAIL",
        "false_fail_audit": audit,
        "audit_evidence": evidence,
    }


def test_stored_false_fails_except_deliberate_breaks():
    hollow = {"type": "deliberate_break", "status": "FAIL", "passing_named_test": True}
    # A row stored without its type still names local_verify in its command.
    untyped = {"status": "FAIL", "passing_named_test": True, "command": HOLLOW["command"]}
    real = {"type": "command", "status": "FAIL", "passing_named_test": True}
    assert not gate.shadow_false_fail(_stored([hollow]))
    assert not gate.shadow_false_fail(_stored([untyped]))
    assert gate.shadow_false_fail(_stored([hollow, real]))
    assert gate.shadow_false_fail(_stored([]))  # nothing names the row: the stored flag stands
    assert not gate.shadow_false_fail(_stored([real], audit=False))
    # Both readers apply it: the renewal probe's defect audit and the weekly shadow summary.
    audit = gate.defect_audit(since=0, now=200, events=[_stored([hollow])], post_merge=[])
    assert audit["false"] == 0
    audit = gate.defect_audit(since=0, now=200, events=[_stored([real])], post_merge=[])
    assert audit["false"] == 1
    assert gate.shadow_summary(now=200, events=[_stored([hollow])])["false_fail_count"] == 0
    assert gate.shadow_summary(now=200, events=[_stored([real])])["false_fail_count"] == 1


@pytest.mark.parametrize("row, expected", [(HOLLOW, False), (FALSE_CMD, True)])
def test_write_time_audit_exempts_a_hollow_deliberate_break(
    private_brain, monkeypatch, row, expected
):
    gate.author_keepalive_spec(
        "owner/repo",
        {"number": 2, "body": "Closes #2", "headRefOid": "a" * 40},
        "f",
        issue_fetch_fn=lambda *_: EXECUTABLE_BODY,
        spec_dir=private_brain,
    )
    monkeypatch.setattr(
        gate.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout="a" * 40 + "\n", stderr=""),
    )
    monkeypatch.setattr(
        runtime_ac,
        "run_verification",
        lambda *_a, **_k: {"gate": {"verdict": "FAIL"}, "check_results": [dict(row)]},
    )
    result = gate.observe_shadow_spec(
        "owner/repo#2",
        "f",
        spec_dir=private_brain,
        env={"ORCH_RUN_RUNTIME_AC": "1"},
        worktree=private_brain,
        head_sha="a" * 40,
    )
    assert result["status"] == "executed"
    assert result["gate_event"]["runtime_ac_gate"]["false_fail_audit"] is expected


# --- a hollow test counts as a real defect once a later head passes that break (owner 2026-12-17) --


def _break_row(verdict=None, status="FAIL", reason=None, rid="AC1-BREAK"):
    return {
        "id": rid,
        "type": "deliberate_break",
        "status": status,
        "break_verdict": verdict,
        "reason": reason,
    }


def _exec(target, head, ts, evidence):
    return {
        "shadow_only": True,
        "gate_status": "executed",
        "target": target,
        "observed_head_sha": head,
        "created_ts": ts,
        "verifier_verdict": "FAIL",
        "false_fail_audit": False,
        "audit_evidence": evidence,
    }


def test_a_hollow_test_counts_only_once_a_later_head_passes_the_same_break():
    hollow = _break_row("FAIL_HOLLOW")
    # Evidence stored before break_verdict was recorded: local_verify's own reason tells it.
    legacy_hollow = _break_row(reason=gate.HOLLOW_REASON + "; 3 of 3 candidate nodes ...")
    passed = _break_row("PASS", status="PASS")

    def real(events, post_merge=()):
        audit = gate.defect_audit(since=0, now=1000, events=events, post_merge=list(post_merge))
        return audit["real_hollow_confirmed"], audit["real"]

    a, b = "a" * 40, "b" * 40
    assert real([_exec("o/r#1", a, 10, [hollow])]) == ([], 0)  # one observation never counts
    assert real([_exec("o/r#1", a, 10, [hollow]), _exec("o/r#1", b, 20, [passed])]) == (
        ["o/r#1"],
        1,
    )
    assert real([_exec("o/r#1", a, 10, [legacy_hollow]), _exec("o/r#1", b, 20, [passed])]) == (
        ["o/r#1"],
        1,
    )
    # Not a strengthening: the same head again, an earlier pass, another PR, NOT_APPLICABLE
    # (no source change left to break), a broken candidate, or a different break check.
    not_applicable = _break_row("NOT_APPLICABLE", status="PASS")
    assert real([_exec("o/r#1", a, 10, [hollow]), _exec("o/r#1", a, 20, [passed])])[1] == 0
    assert real([_exec("o/r#1", b, 5, [passed]), _exec("o/r#1", a, 10, [hollow])])[1] == 0
    assert real([_exec("o/r#1", a, 10, [hollow]), _exec("o/r#2", b, 20, [passed])])[1] == 0
    assert real([_exec("o/r#1", a, 10, [hollow]), _exec("o/r#1", b, 20, [not_applicable])])[1] == 0
    assert (
        real([_exec("o/r#1", a, 10, [_break_row("FAIL_BROKEN")]), _exec("o/r#1", b, 20, [passed])])[
            1
        ]
        == 0
    )
    other = _break_row("PASS", status="PASS", rid="AC2-BREAK")
    assert real([_exec("o/r#1", a, 10, [hollow]), _exec("o/r#1", b, 20, [other])])[1] == 0
    # The merge commit's recheck passing the same break check confirms it too.
    recheck = {"pr": "o/r#1", "result": "PASS", "created_ts": 30, "check_evidence": [passed]}
    assert real([_exec("o/r#1", a, 10, [hollow])], [recheck]) == (["o/r#1"], 1)


def test_evidence_records_local_verifys_break_verdict():
    row = {
        "id": "AC1-BREAK",
        "type": "deliberate_break",
        "status": "FAIL",
        "command": "python3 -B local_verify.py",
        "deliberate_break_result": {"verdict": "FAIL_HOLLOW", "error": None, "green": {}},
    }
    command = {"id": "AC2-CMD", "type": "command", "status": "PASS", "command": "true"}
    evidence = gate._check_evidence([row, command], "/w")
    assert evidence[0]["break_verdict"] == "FAIL_HOLLOW"
    assert evidence[1]["break_verdict"] is None
    assert gate.break_verdict(evidence[1]) is None  # not a deliberate break


# --- one execution per distinct command in a run ------------------------------------------------


def test_a_command_named_by_several_checks_runs_once_per_execution(tmp_path):
    log = tmp_path / "runs.log"
    # No `;` (the runner refuses shell control markers), and a path relative to the worktree: the
    # pytest tmp dir's name holds "pytest", which would make this a test_output check.
    command = f"{sys.executable} -c \"print(open('runs.log', 'a').write('x') and 'ok')\""
    spec = gate._command_spec(str(tmp_path), command)
    base = spec["acceptance_criteria"][0]["checks"][0]
    # Two more checks with the same command (one under another criterion), and one that greps
    # the same output for something else: same command, different grading, so it runs again.
    spec["acceptance_criteria"][0]["checks"].append({**base, "id": "AC1-CMD2"})
    spec["acceptance_criteria"].append(
        {
            **spec["acceptance_criteria"][0],
            "id": "AC2",
            "checks": [
                {**base, "id": "AC2-CMD"},
                {**base, "id": "AC2-OTHER", "contains": "absent"},
            ],
        }
    )
    ids = ["AC1-CMD", "AC1-CMD2", "AC2-CMD", "AC2-OTHER"]
    spec["verdict_policy"]["required_check_ids"] = ids
    run = runtime_ac.run_verification(spec, confirm_run=True, allow_command_checks=True)
    rows = {row["id"]: row for row in run["check_results"]}
    assert sorted(rows) == sorted(ids)
    assert log.read_text() == "xx"  # AC1-CMD once, AC2-OTHER once
    assert [rows[i]["status"] for i in ids] == ["PASS", "PASS", "PASS", "FAIL"]
    assert rows["AC1-CMD2"]["same_run_as"] == "AC1-CMD"
    assert rows["AC2-CMD"]["same_run_as"] == "AC1-CMD"
    assert "same_run_as" not in rows["AC1-CMD"] and "same_run_as" not in rows["AC2-OTHER"]
    assert run["gate"]["verdict"] == "FAIL"
    evidence = {row["id"]: row for row in gate._check_evidence(run["check_results"], tmp_path)}
    assert evidence["AC2-CMD"]["same_run_as"] == "AC1-CMD"
    assert evidence["AC1-CMD"]["same_run_as"] is None
    # A confirmation rerun is its own call: it executes again.
    runtime_ac.run_verification(
        spec, confirm_run=True, allow_command_checks=True, check_ids=["AC1-CMD2"]
    )
    assert log.read_text() == "xxx"


def test_a_reused_execution_covers_timeouts_and_unhashable_unused_fields(tmp_path):
    # The case that motivated it: one command timing out under several checks runs (and times
    # out) once, each check keeping its own ERROR row.
    command = (
        f"{sys.executable} -c \"print(open('runs.log', 'a').write('x') "
        f"and __import__('time').sleep(10))\""
    )
    spec = gate._command_spec(str(tmp_path), command)
    base = spec["acceptance_criteria"][0]["checks"][0]
    spec["acceptance_criteria"][0]["checks"].append({**base, "id": "AC1-CMD2"})
    spec["verdict_policy"]["required_check_ids"] = ["AC1-CMD", "AC1-CMD2"]
    run = runtime_ac.run_verification(spec, confirm_run=True, allow_command_checks=True, timeout=2)
    rows = {row["id"]: row for row in run["check_results"]}
    assert (tmp_path / "runs.log").read_text() == "x"
    assert [rows[i]["status"] for i in ("AC1-CMD", "AC1-CMD2")] == ["ERROR", "ERROR"]
    assert "timed out" in rows["AC1-CMD2"]["reason"]
    assert rows["AC1-CMD2"]["same_run_as"] == "AC1-CMD"
    # An unused list-valued field does not stop the run, and equal checks still share it.
    ok = gate._command_spec(str(tmp_path), f"{sys.executable} -c \"print('ok')\"")
    first = {**ok["acceptance_criteria"][0]["checks"][0], "pattern": []}
    ok["acceptance_criteria"][0]["checks"] = [first, {**first, "id": "AC1-CMD2"}]
    ok["verdict_policy"]["required_check_ids"] = ["AC1-CMD", "AC1-CMD2"]
    run = runtime_ac.run_verification(ok, confirm_run=True, allow_command_checks=True)
    assert [row["status"] for row in run["check_results"]] == ["PASS", "PASS"]
    assert run["check_results"][1]["same_run_as"] == "AC1-CMD"
    # The same for an exit_0 check carrying an unused `contains: []`.
    exit0 = {**ok["acceptance_criteria"][0]["checks"][0], "expected": "exit_0", "contains": []}
    exit0.pop("pattern", None)
    ok["acceptance_criteria"][0]["checks"] = [exit0, {**exit0, "id": "AC1-CMD2"}]
    run = runtime_ac.run_verification(ok, confirm_run=True, allow_command_checks=True)
    assert [row["status"] for row in run["check_results"]] == ["PASS", "PASS"]
    assert run["check_results"][1]["same_run_as"] == "AC1-CMD"
