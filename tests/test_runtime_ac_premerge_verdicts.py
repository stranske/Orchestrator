"""The pre-merge check reaches a verdict (2026-12-13, RAC-PM-1 read 0 of 0 merge heads checked).

All 19 detached pre-merge runs before this change ended without one:
- 11 `verdict NEEDS_REVIEW`. In every one, each executable check had PASSED with exit 0. Only the
  issue's manual criteria made the gate say NEEDS_REVIEW. The post-merge recheck has counted that
  case as PASS since 2026-10-16; the pre-merge check demanded a gate PASS that no mixed spec gives.
- 8 `OperationalError: database is locked`. The run's Brain event INSERT waited 5 s for the tick's
  write lock (rollback-journal Brain), and the exception threw away the verdict it had reached.

These tests use the observed shapes: commands PASS rc 0 next to a manual NEEDS_REVIEW, and a real
SQLite write lock held by a second connection."""

from __future__ import annotations

import contextlib
import copy
import json
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing

import pytest

import capabilities
import feedback
import runtime_ac
import runtime_ac_gate as g


@pytest.fixture(autouse=True)
def _runtime_ac_restored(monkeypatch):
    """These tests cover the check as it runs when restored; its retirement (2026-12-30) has its own
    file, test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)


HEAD = "a" * 40
BODY = """## Tasks
- [ ] Show the recorded result.
## Acceptance Criteria
- Named test: `tests/test_example.py::test_one`.
- Inspect the real portal's recorded state.
"""


def _green(cid="AC4-TEST1"):
    return {
        "id": cid,
        "type": "command",
        "command": f"python3 -m pytest tests/test_example.py::{cid}",
        "status": "PASS",
        "returncode": 0,
        "stdout_tail": "1 passed in 0.2s",
    }


MANUAL = {"id": "AC2", "type": "manual", "status": "NEEDS_REVIEW"}
# The 2026-12-13 shape: e.g. Pension-Data#1118 at 0079be09, five commands PASS rc 0 + manual items.
MIXED_RUN = {
    "gate": {"verdict": "NEEDS_REVIEW"},
    "check_results": [_green("AC4-TEST1"), _green("AC5-TEST1"), MANUAL],
}


@pytest.mark.parametrize(
    "run, expected",
    [
        (MIXED_RUN, True),
        ({"gate": {"verdict": "PASS"}, "check_results": [_green()]}, True),
        # a skipped or erroring executable check, a skipped test, manual-only, or a FAIL gate: no PASS
        (
            {
                "gate": {"verdict": "NEEDS_REVIEW"},
                "check_results": [_green(), {"type": "command", "status": "SKIP"}, MANUAL],
            },
            False,
        ),
        (
            {
                "gate": {"verdict": "NEEDS_REVIEW"},
                "check_results": [{**_green(), "stdout_tail": "1 passed, 2 skipped"}, MANUAL],
            },
            False,
        ),
        ({"gate": {"verdict": "NEEDS_REVIEW"}, "check_results": [MANUAL]}, False),
        ({"gate": {"verdict": "FAIL"}, "check_results": [_green()]}, False),
        (None, False),
    ],
)
def test_executable_checks_passed_is_the_recheck_pass_rule(run, expected):
    assert g.executable_checks_passed(run) is expected


MANUAL_ONLY = [{"id": "AC2", "type": "manual", "status": "NEEDS_REVIEW", "reason": None}]


def test_needs_review_with_every_executable_check_passed_is_pass():
    got = g.classify_premerge(
        {
            "status": "executed",
            "verdict": "NEEDS_REVIEW",
            "incomplete": MANUAL_ONLY,
            "executed_passed": 2,
            "executable_passed": True,
        }
    )
    assert got == {"state": "pass", "manual_unjudged": 1}


def test_a_check_that_read_pass_without_its_proof_is_no_verdict():
    """#1789's rule read the gate's per-check statuses only: a pytest reporting '1 passed, 2
    skipped' reads PASS there. The recheck's rule (`executable_checks_passed`) refuses it."""
    got = g.classify_premerge(
        {
            "status": "executed",
            "verdict": "NEEDS_REVIEW",
            "incomplete": MANUAL_ONLY,
            "executed_passed": 2,
            "executable_passed": False,
        }
    )
    assert got["state"] == "no_verdict"
    assert got["reason"].startswith("an executable check passed without its proof")


def test_pass_verdict_with_executable_passed_false_is_no_verdict():
    got = g.classify_premerge({"status": "executed", "verdict": "PASS", "executable_passed": False})
    assert got == {
        "state": "no_verdict",
        "reason": "an executable check passed without its proof (skipped test or hollow break)",
    }


def test_pass_verdict_without_executable_passed_field_is_pass():
    """Legacy/synthetic observed dicts omit executable_passed."""
    assert g.classify_premerge({"status": "executed", "verdict": "PASS"}) == {"state": "pass"}


def test_failed_check_without_head_failure_keeps_verdict_fail():
    got = g.classify_premerge(
        {
            "status": "executed",
            "verdict": "FAIL",
            "head_failure": None,
            "incomplete": [],
            "executed_passed": 0,
            "executable_passed": False,
        }
    )
    assert got == {"state": "no_verdict", "reason": "verdict FAIL"}


def test_manual_only_review_keeps_no_executable_check_passed():
    got = g.classify_premerge(
        {
            "status": "executed",
            "verdict": "NEEDS_REVIEW",
            "incomplete": MANUAL_ONLY,
            "executed_passed": 0,
            "executable_passed": False,
        }
    )
    assert got == {"state": "no_verdict", "reason": "no executable check passed"}


@pytest.fixture
def private_brain(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(g, "_worktree_interpreter", lambda _worktree, **_k: sys.executable)
    with feedback._conn():
        pass
    return tmp_path


def _observable(private_brain, monkeypatch, run=MIXED_RUN):
    g.author_keepalive_spec(
        "owner/repo",
        {"number": 2, "body": "Closes #1", "headRefOid": HEAD},
        "fixture",
        issue_fetch_fn=lambda *_: BODY,
        spec_dir=private_brain,
    )
    monkeypatch.setattr(
        g.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout=HEAD + "\n", stderr=""),
    )
    monkeypatch.setattr(runtime_ac, "run_verification", lambda *_a, **_k: run)


def _observe(private_brain, **kw):
    return g.observe_shadow_spec(
        "owner/repo#2",
        "premerge:aaaaaaaaaaaa",
        spec_dir=private_brain,
        env={"ORCH_RUN_RUNTIME_AC": "1"},
        worktree=private_brain,
        head_sha=HEAD,
        **kw,
    )


def _events():
    with closing(sqlite3.connect(feedback.DB_PATH)) as c:
        return c.execute(
            "SELECT COUNT(*) FROM completion_events WHERE producer='runtime_ac_gate' "
            "AND payload_json LIKE '%\"executed\"%'"
        ).fetchone()[0]


def _gated(run):
    """run_verification's real shape carries per-criterion checks under `gate.criteria`."""
    criteria = [{"checks": [dict(r)]} for r in run["check_results"]]
    return {**run, "gate": {**run["gate"], "criteria": criteria}}


def test_a_mixed_spec_observation_classifies_as_pass(private_brain, monkeypatch):
    _observable(private_brain, monkeypatch, run=_gated(MIXED_RUN))
    observed = _observe(private_brain)
    assert observed["verdict"] == "NEEDS_REVIEW" and observed["executable_passed"] is True
    assert observed["head_failure"] is None
    assert g.classify_premerge(observed)["state"] == "pass"


def test_a_skipped_named_test_in_a_mixed_spec_is_not_pass(private_brain, monkeypatch):
    run = {
        "gate": {"verdict": "NEEDS_REVIEW"},
        "check_results": [{**_green(), "stdout_tail": "1 passed, 2 skipped in 0.1s"}, MANUAL],
    }
    _observable(private_brain, monkeypatch, run=_gated(run))
    observed = _observe(private_brain)
    assert observed["executable_passed"] is False
    assert g.classify_premerge(observed)["state"] == "no_verdict"


def test_a_non_mixed_pass_gate_with_skipped_tests_is_no_verdict(private_brain, monkeypatch):
    run = {
        "gate": {"verdict": "PASS"},
        "check_results": [{**_green(), "stdout_tail": "1 passed, 2 skipped in 0.1s"}],
    }
    _observable(private_brain, monkeypatch, run=_gated(run))
    observed = _observe(private_brain)
    assert observed["verdict"] == "PASS" and observed["executable_passed"] is False
    got = g.classify_premerge(observed)
    assert got["state"] == "no_verdict"
    assert (
        got["reason"] == "an executable check passed without its proof: AC4-TEST1 (skipped tests)"
    )
    assert got["unproven"] == [{"id": "AC4-TEST1", "cause": "skipped tests"}]


def _break(cid, verdict, green_rc=0, green_out="3 passed in 0.1s"):
    return {
        "id": cid,
        "type": "deliberate_break",
        "status": "PASS",
        "returncode": 0,
        "deliberate_break_result": {
            "verdict": verdict,
            "error": None,
            "green": {"returncode": green_rc, "stdout_tail": green_out, "stderr_tail": ""},
        },
    }


# 2026-12-13: two no-verdict heads whose fixed reason needed a sandboxed rerun to read.
# Orchestrator#1817@29bdb642: a break whose unchanged run failed (a 5 s timing test);
# Travel-Plan-Permission#1826@5743abb4: four commands "122 passed, 9 skipped".
UNPROVEN_CASES = [
    (_green(), []),
    ({**_green(), "stdout_tail": "122 passed, 9 skipped in 50s"}, ["skipped tests"]),
    ({**_green(), "stdout_tail": "1 passed, 1 xfailed in 0.1s"}, ["skipped tests"]),
    (_break("AC9-BREAK", "PASS"), []),
    (_break("AC9-BREAK", "FAIL_BROKEN", 1, "1 failed, 80 passed"), [g.UNPROVEN_BREAK_GREEN_FAILED]),
    (_break("AC9-BREAK", "PASS", 1, "1 failed"), [g.UNPROVEN_BREAK_GREEN_FAILED]),
    (_break("AC9-BREAK", "FAIL_HOLLOW"), [g.UNPROVEN_BREAK_HOLLOW]),
    (_break("AC9-BREAK", "PASS", 0, "3 passed, 1 skipped"), [g.UNPROVEN_SKIPPED]),
    (
        {"id": "AC9-BREAK", "type": "deliberate_break", "status": "PASS", "stdout_tail": "x"},
        [g.UNPROVEN_BREAK_UNRECORDED],
    ),
    ({**_green(), "status": "ERROR"}, ["status ERROR"]),
    # nothing but a break that had nothing to break: no check proved anything
    (_break("AC9-BREAK", "NOT_APPLICABLE", None, ""), ["deliberate break: verdict NOT_APPLICABLE"]),
]


@pytest.mark.parametrize("row, causes", UNPROVEN_CASES)
def test_unproven_checks_name_each_cause(row, causes):
    got = g.unproven_checks({"gate": {"verdict": "NEEDS_REVIEW"}, "check_results": [row, MANUAL]})
    assert [u["cause"] for u in got] == ["; ".join(causes)] if causes else got == []
    if causes:
        assert got[0]["id"] == row["id"]


@pytest.mark.parametrize("row, causes", UNPROVEN_CASES)
def test_unproven_agrees_with_the_pass_rule(row, causes):
    """One rule, two readers: a run with an executable check and a passing gate verdict is PASS by
    `executable_checks_passed` exactly when `unproven_checks` names nothing."""
    run = {"gate": {"verdict": "NEEDS_REVIEW"}, "check_results": [row, MANUAL]}
    assert g.executable_checks_passed(run) is (not g.unproven_checks(run))


def _with_a_break_that_does_not_apply(*others):
    row = _break("AC5-BREAK", "NOT_APPLICABLE", None, "")
    return {"gate": {"verdict": "NEEDS_REVIEW"}, "check_results": [row, *others, MANUAL]}


def test_a_break_that_does_not_apply_neither_blocks_nor_proves():
    """Orchestrator#2225 (2026-12-29) only adds tests: its named tests passed, and the merge gate
    refused it because `local_verify` answers NOT_APPLICABLE when no source file changed."""
    passed = _with_a_break_that_does_not_apply(_green())
    assert g.executable_checks_passed(passed) is True
    assert g.unproven_checks(passed) == []

    alone = _with_a_break_that_does_not_apply()
    assert g.executable_checks_passed(alone) is False
    assert [u["id"] for u in g.unproven_checks(alone)] == ["AC5-BREAK"]


@pytest.mark.parametrize(
    "bad",
    [
        {**_green(), "status": "FAIL"},
        _break("AC6-BREAK", "FAIL_HOLLOW"),
        {**_green(), "stdout_tail": "1 skipped"},
    ],
)
def test_a_break_that_does_not_apply_hides_no_other_fault(bad):
    run = _with_a_break_that_does_not_apply(_green(), bad)
    assert g.executable_checks_passed(run) is False
    assert [u["id"] for u in g.unproven_checks(run)] == [bad["id"]]


def test_a_failed_break_is_not_excused_as_not_applicable():
    row = {**_break("AC5-BREAK", "NOT_APPLICABLE", 1, "1 failed"), "status": "FAIL"}
    run = {"gate": {"verdict": "NEEDS_REVIEW"}, "check_results": [row, _green(), MANUAL]}
    assert g.executable_checks_passed(run) is False
    assert g.unproven_checks(run)[0]["id"] == "AC5-BREAK"


def test_the_no_verdict_reason_names_every_unproven_check():
    observed = {
        "status": "executed",
        "verdict": "NEEDS_REVIEW",
        "incomplete": MANUAL_ONLY,
        "executed_passed": 3,
        "executable_passed": False,
        "unproven": [
            {"id": "AC9-BREAK", "cause": g.UNPROVEN_BREAK_GREEN_FAILED},
            {"id": "AC13-BREAK", "cause": g.UNPROVEN_BREAK_HOLLOW},
        ],
    }
    got = g.classify_premerge(observed)
    assert got["state"] == "no_verdict"
    assert got["reason"] == (
        "an executable check passed without its proof: AC9-BREAK (deliberate break: its unchanged "
        "run failed); AC13-BREAK (deliberate break: the break changed nothing)"
    )
    assert got["unproven"] == observed["unproven"]


def test_a_failed_gate_verdict_names_its_unproven_checks_too():
    got = g.classify_premerge(
        {
            "status": "executed",
            "verdict": "FAIL",
            "unproven": [
                {"id": "AC9-BREAK", "cause": "status FAIL; " + g.UNPROVEN_BREAK_GREEN_FAILED}
            ],
        }
    )
    assert got["reason"] == (
        "verdict FAIL: AC9-BREAK (status FAIL; deliberate break: its unchanged run failed)"
    )


def test_recheck_merged_unrunnable_includes_unproven_commands(monkeypatch, tmp_path):
    """Local-loop instructions name checks; recheck_merged must carry command text on each unproven row."""
    skipped = {**_green("ac1"), "stdout_tail": "1 passed, 2 skipped in 0.1s"}
    run = {"gate": {"verdict": "NEEDS_REVIEW"}, "check_results": [skipped, MANUAL]}
    monkeypatch.setattr(runtime_ac, "run_verification", lambda *a, **k: copy.deepcopy(run))
    monkeypatch.setattr(g, "_worktree_interpreter", lambda _wt: sys.executable)
    monkeypatch.setattr(g, "pin_break_base", lambda *a, **k: None)
    spec = {
        "acceptance_criteria": [{"id": "AC1", "checks": [{"id": "ac1", "type": "command"}]}],
        "verification": {},
    }
    got = g.recheck_merged(spec, tmp_path, allow_command_checks=True)
    assert got["result"] == "UNRUNNABLE" and got["reason"] == "tests_skipped"
    assert got["unproven"] == [
        {"id": "ac1", "cause": "skipped tests", "command": skipped["command"]}
    ]


def test_recheck_merged_tool_error_carries_message_tail(monkeypatch, tmp_path):
    long_msg = "x" * 600 + "tail-marker"
    monkeypatch.setattr(
        runtime_ac,
        "run_verification",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError(long_msg)),
    )
    monkeypatch.setattr(g, "_worktree_interpreter", lambda _wt: sys.executable)
    spec = {"acceptance_criteria": [], "verification": {}}
    got = g.recheck_merged(spec, tmp_path, allow_command_checks=True)
    assert got["result"] == "UNRUNNABLE" and got["reason"] == "tool_error"
    assert got["tool_error_tail"] == long_msg[-500:]
    assert got["unproven"] is None


@contextlib.contextmanager
def _write_lock_held():
    """A second connection holding the Brain's RESERVED lock, as a long tick write does."""
    with closing(sqlite3.connect(feedback.DB_PATH, timeout=0, isolation_level=None)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        try:
            yield writer
        finally:
            writer.execute("ROLLBACK")


def test_a_lock_held_past_the_deadline_keeps_the_verdict(private_brain, monkeypatch):
    _observable(private_brain, monkeypatch, run=_gated(MIXED_RUN))
    with _write_lock_held():
        observed = _observe(private_brain, keep_verdict_on_brain_lock=True)
    assert observed["gate_event"] is None
    assert observed.get("pending_brain_event")
    assert "brain_event_error" not in observed
    got = g.classify_premerge(observed)
    assert got["state"] == "pass"
    assert _events() == 0


def test_without_a_deadline_an_in_tick_caller_still_raises(private_brain, monkeypatch):
    _observable(private_brain, monkeypatch)
    monkeypatch.setattr(
        feedback,
        "_conn",
        lambda **_k: (_ for _ in ()).throw(sqlite3.OperationalError("database is locked")),
    )
    with pytest.raises(sqlite3.OperationalError):
        _observe(private_brain)


def test_a_lock_released_inside_the_deadline_is_waited_for_and_recorded(private_brain, monkeypatch):
    _observable(private_brain, monkeypatch)
    released = threading.Event()
    acquired = threading.Event()
    real_write = feedback.record_runtime_ac_gate_event
    attempts = []

    def counted(**kw):
        attempts.append(1)
        return real_write(**kw)

    monkeypatch.setattr(feedback, "record_runtime_ac_gate_event", counted)

    def hold():
        with _write_lock_held():
            acquired.set()
            time.sleep(1.2)
        released.set()

    holder = threading.Thread(target=hold)
    holder.start()
    assert acquired.wait(5)  # the writer always meets the held lock
    try:
        observed = g.record_gate_event_waiting(
            {
                "target": "owner/repo#2",
                "gate_status": "executed",
                "required": False,
                "dry_run": True,
                "shadow_only": True,
                "verifier_verdict": "NEEDS_REVIEW",
                "closer_run_id": "premerge:aaaaaaaaaaaa",
            },
            deadline_s=20,
            attempt_s=0.3,
        )
    finally:
        holder.join()
    assert released.is_set() and observed["runtime_ac_gate"]["gate_status"] == "executed"
    assert _events() == 1
    assert len(attempts) >= 2  # the retry path ran: the first attempt met the lock


def test_an_unjudged_executable_check_keeps_its_named_diagnostic():
    observed = {
        "status": "executed",
        "verdict": "NEEDS_REVIEW",
        "executable_passed": False,
        "executed_passed": 1,
        "incomplete": [
            {"id": "C1", "type": "command", "status": "SKIP", "reason": "commands_disabled"}
        ],
    }
    out = g.classify_premerge(observed)
    assert out["state"] == "no_verdict"
    assert out["reason"] == "unjudged executable checks: C1 SKIP: commands_disabled"


def test_a_non_lock_error_is_not_retried(monkeypatch):
    calls = []

    def boom(**_kw):
        calls.append(1)
        raise sqlite3.OperationalError("no such table: completion_events")

    monkeypatch.setattr(feedback, "record_runtime_ac_gate_event", boom)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        g.record_gate_event_waiting({}, deadline_s=30, sleep=lambda _s: None)
    assert calls == [1]


def test_premerge_run_waits_on_the_brain_and_records_the_kept_verdict(tmp_path, monkeypatch):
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

    def observe(*_a, **kw):
        seen.update(kw)
        return {
            "status": "executed",
            "verdict": "NEEDS_REVIEW",
            "incomplete": MANUAL_ONLY,
            "executed_passed": 3,
            "executable_passed": True,
            "head_failure": None,
            "gate_event": None,
            "brain_event_error": "OperationalError: database is locked",
        }

    monkeypatch.setattr(g, "observe_shadow_spec", observe)
    rec = g.premerge_run("o/r#5", HEAD, "o/r#1", env=env, provision_mod=Prov)
    assert seen["keep_verdict_on_brain_lock"] is True
    assert rec["state"] == "pass" and rec["brain_event_error"].endswith("database is locked")
    stored = json.loads(g.premerge_path("o/r#5", HEAD, env).read_text())
    assert stored["state"] == "pass"
    rep = g.premerge_report(env=env, arms={})
    assert rep["checked"] == 1 and rep["event_unrecorded"] == 1
    assert "verdict kept without its Brain event 1" in g.format_premerge_report(rep)


def test_the_report_names_no_unrecorded_event_when_there_is_none(tmp_path):
    env = {"ORCH_STATE_DIR": str(tmp_path)}
    path = g.premerge_path("o/r#5", HEAD, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"state": "pass", "target": "o/r#5", "head": HEAD}))
    rep = g.premerge_report(env=env, arms={})
    assert rep["event_unrecorded"] == 0 and rep["checked"] == 1
    assert "Brain event" not in g.format_premerge_report(rep)


def test_the_report_cli_reads_only_checks_since_a_time(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    for head, started, state in (("b" * 40, 100.0, "no_verdict"), ("c" * 40, 200.0, "pass")):
        path = g.premerge_path("o/r#5", head)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"state": state, "target": "o/r#5", "head": head, "started_at": started})
        )
    assert g.main(["--premerge-report", "--since", "150", "--json"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert rep["checked"] == 1 and rep["counts"]["no_verdict"] == 0
    assert g.main(["--premerge-report", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["no_verdict"] == 1


def test_a_check_that_never_ran_names_why_not_the_bare_status():
    got = g.classify_premerge(
        {
            "status": "planned",
            "reason": "shadow_environment_unavailable",
            "environment_error": "RuntimeError: repository environment setup failed",
        }
    )
    assert got == {
        "state": "no_verdict",
        "reason": "shadow_environment_unavailable: RuntimeError: repository environment setup "
        "failed",
    }
    assert g.classify_premerge({"status": "planned"})["reason"] == "planned"


@pytest.mark.parametrize("bad", ["nan", "inf", "-5"])
def test_the_report_cli_refuses_a_non_finite_since(bad, capsys):
    with pytest.raises(SystemExit):
        g.main(["--premerge-report", "--since", bad])


NODE_ISSUE = (
    "## Acceptance criteria\n- [ ] `pytest tests/test_reader.py::test_empty_input` passes\n"
)


def test_confirmed_failure_survives_brain_lock_at_cutoff(tmp_path, monkeypatch):
    """Issue #1818: a verdict reached 100 s before timeout must survive a 150 s Brain lock."""
    import lane_hooks as lh

    clock = {"t": 0.0}
    mono = {"t": 0.0}
    monkeypatch.setattr(time, "time", lambda: clock["t"])
    monkeypatch.setattr(time, "monotonic", lambda: mono["t"])

    env = {"ORCH_STATE_DIR": str(tmp_path)}
    timeout = g.PREMERGE_RUN_TIMEOUT_S
    confirm_at = timeout - 100
    lock_seconds = 150

    brain_wait_started = threading.Event()
    release_brain = threading.Event()

    def slow_brain_write(fields, *, deadline_s, attempt_s=None, sleep=time.sleep):
        brain_wait_started.set()
        clock["t"] = confirm_at
        mono["t"] = confirm_at
        assert release_brain.wait(5)
        end = confirm_at + lock_seconds
        step = float(attempt_s if attempt_s is not None else g.PREMERGE_BRAIN_ATTEMPT_S)
        while mono["t"] < end:
            advance = min(step, end - mono["t"])
            mono["t"] += advance
            clock["t"] += advance
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(g, "record_gate_event_waiting", slow_brain_write)

    hf = {
        "reproduced": True,
        "ci_collected": False,
        "ci_collection_source": "pr_shards",
        "failing_nodes": ["tests/t.py::test_a"],
        "summary": ["FAILED tests/t.py::test_a - assert 1 == 2"],
    }
    fail_run = {
        "gate": {
            "verdict": "FAIL",
            "criteria": [{"checks": [{"id": "AC1", "type": "command", "status": "FAIL"}]}],
        },
        "check_results": [
            {
                "id": "AC1",
                "type": "command",
                "status": "FAIL",
                "command": "python3 -m pytest tests/t.py::test_a",
                "stdout_tail": "FAILED tests/t.py::test_a\n1 failed",
            }
        ],
    }

    monkeypatch.setattr(runtime_ac, "run_verification", lambda *a, **k: fail_run)
    monkeypatch.setattr(g, "_head_failure", lambda *a, **k: hf)
    monkeypatch.setattr(g, "_worktree_interpreter", lambda _w, **_k: sys.executable)
    monkeypatch.setattr(
        g.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout=HEAD + "\n", stderr=""),
    )

    g.author_keepalive_spec(
        "o/r",
        {"number": 5, "body": "Closes o/r#1", "headRefOid": HEAD},
        "fixture",
        issue_fetch_fn=lambda *_: NODE_ISSUE,
        spec_dir=g.premerge_spec_dir("o/r#5", HEAD, env),
        env=env,
    )

    class Prov:
        @staticmethod
        @contextlib.contextmanager
        def temporary_exact_head_worktree(target, head):
            wt = tmp_path / "wt"
            wt.mkdir(exist_ok=True)
            yield str(wt)

    kw = dict(issue="o/r#1", issue_body=NODE_ISSUE, env=env, spawn=lambda *a: 1)
    g.premerge_status("o/r#5", HEAD, now=0, **kw)

    def run():
        g.premerge_run("o/r#5", HEAD, "o/r#1", env=env, provision_mod=Prov)

    worker = threading.Thread(target=run)
    worker.start()
    assert brain_wait_started.wait(5)
    clock["t"] = timeout
    got = g.premerge_status("o/r#5", HEAD, now=timeout, **kw)
    release_brain.set()
    worker.join(15)

    assert got["state"] == "confirmed"
    stored = json.loads(g.premerge_path("o/r#5", HEAD, env).read_text())
    assert stored["state"] == "confirmed"
    monkeypatch.setattr(lh, "arm", lambda *a, **k: "invoke")
    # closer:pre-merge is unbound since 2026-12-20 (owner decision). This test covers the confirmed
    # record reaching the arm, which a re-binding (a data edit) would use, so the binding is restored.
    monkeypatch.setattr(lh, "unbound_hook", lambda hook: False)
    decision = lh.at_decision(
        lh.CLOSER_PRE_MERGE_HOOK,
        target="o/r#1",
        repository="o/r",
        text="x",
        context={"premerge": got},
        advise=lambda *a, **k: {
            "experiment_id": "advice:t",
            "capabilities": [{"capability_id": "runtime-ac-checks", "bound": True}],
        },
        record=False,
        state={},
    )
    assert decision["invoke"] == ["runtime-ac-checks"]
    assert "FAILED tests/t.py::test_a" in decision["append"]
