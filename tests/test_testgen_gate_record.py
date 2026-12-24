"""The test-generation gate's saved result, from the agent's worktree to the lane's graded row.

Owner decision 2026-12-23: the gate printed its verdict and kept nothing, so testgen-lane was graded on
dispatch edges. The lane now counts runs whose gate result was saved."""

import json
import sqlite3
import subprocess
import sys
import time

import pytest

import dispatcher
import feedback
import lane_hooks
import ledger_reconcile
import testgen_gate
import testgen_lane
import value_chain_monitor as monitor


def _git(cwd, *args):
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    done = subprocess.run(["git", *identity, *args], cwd=cwd, check=True, capture_output=True)
    return done.stdout.decode().strip()


@pytest.fixture
def worktree(tmp_path):
    repo = tmp_path / "repo"
    (repo / "tests").mkdir(parents=True)
    (repo / "mod.py").write_text("def a():\n    return 1\n\n\ndef b():\n    return 2\n")
    (repo / "tests" / "test_a.py").write_text(
        "import mod\n\n\ndef test_a():\n    assert mod.a() == 1\n"
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "base")
    linked = tmp_path / "linked"
    _git(repo, "worktree", "add", "-q", "-b", "work", str(linked))
    return linked


@pytest.fixture
def brain(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    with feedback._conn():
        pass
    return tmp_path / "brain.db"


def test_the_real_command_saves_its_verdict_where_completion_reads_it(worktree, brain):
    """End to end: the gate as a subprocess in a linked worktree, then the completion step's reader.

    The repo sets its own `--cov` and a minimum it can only reach on a full run, as at least five fleet
    repos do: until 2026-12-23 that took the measurement over and the gate failed whatever the tests.
    """
    pytest.importorskip("pytest_cov")
    (worktree / "pyproject.toml").write_text(
        '[tool.pytest.ini_options]\naddopts = "--cov=mod"\n[tool.coverage.report]\nfail_under = 100\n'
    )
    (worktree / ".gitignore").write_text(".coverage\n__pycache__/\n.pytest_cache/\n")
    _git(worktree, "add", ".")
    _git(worktree, "commit", "-qm", "settings")
    (worktree / "tests" / "test_b.py").write_text(
        "import mod\n\n\ndef test_b():\n    assert mod.b() == 2\n"
    )
    started = time.time() - 1
    done = subprocess.run(
        [sys.executable, str(testgen_lane.TESTGEN_GATE), "--repo", ".", "--source", "mod"]
        + ["--baseline-pytest-args", "tests/test_a.py", "--candidate-pytest-args", "tests"]
        + ["--runs", "1", "--base-ref", "HEAD"],
        cwd=worktree,
        capture_output=True,
        text=True,
        timeout=300,
    )
    printed = json.loads(done.stdout)
    assert printed["saved_to"], (done.stdout, done.stderr)
    failed = {c["name"] for c in printed["checks"] if not c["ok"]}
    assert failed <= {"no_hollow_nodes"}, printed["error"]  # nothing changed but the test itself
    assert printed["coverage_delta"]["covered_lines"] == 1
    # Never part of the delivery: git does not see it.
    assert _git(worktree, "status", "--porcelain") == "?? tests/test_b.py"

    assert testgen_gate.record_at_completion("run-1", worktree, int(started)) == "saved"
    with sqlite3.connect(brain) as con:
        status, raw = con.execute("SELECT status, results_json FROM testgen_gate_runs").fetchone()
    (row,) = json.loads(raw)
    assert status == "saved" and row["ok"] is printed["ok"] and row["sources"] == ["mod"]
    assert row["failed_checks"] == [c["name"] for c in printed["checks"] if not c["ok"]]


def test_a_run_that_never_ran_the_gate_is_a_measured_zero_and_an_unread_one_is_not(
    worktree, brain, tmp_path
):
    now = time.time()
    testgen_gate.save_result(worktree, ["mod"], {"ok": True, "checks": [{"name": "x", "ok": True}]})
    # a result saved before this run started belongs to an earlier run in the same worktree
    assert (
        testgen_gate.record_at_completion("later", worktree, int(now) + 60, now=now + 90) == "none"
    )
    assert testgen_gate.record_at_completion("gone", tmp_path / "missing", int(now)) == "unreadable"
    assert testgen_gate.record_at_completion("nostart", worktree, None) == "unreadable"
    with pytest.raises(ValueError):
        feedback.record_testgen_gate_run("r", status="none", results=[{"ok": True}])


def test_an_unwritable_place_never_changes_the_verdict(tmp_path, capsys):
    assert testgen_gate.save_result(tmp_path, ["m"], {"ok": True}) is None
    assert "gate result not saved" in capsys.readouterr().err


@pytest.mark.parametrize(("task_type", "recorded"), [("testgen", ["r1"]), ("implement", [])])
def test_completion_records_the_gate_for_test_writing_runs_only(
    monkeypatch, tmp_path, brain, task_type, recorded
):
    calls = []
    monkeypatch.setattr(
        testgen_gate, "record_at_completion", lambda run_id, *_a, **_k: calls.append(run_id)
    )
    monkeypatch.setattr(ledger_reconcile.adapters, "record_ledger", lambda *a, **k: None)
    monkeypatch.setattr(
        ledger_reconcile.pushed_branches, "record_at_completion", lambda *a, **k: None
    )
    ledger_reconcile.record_completion(
        run_id="r1",
        agent="codex",
        target="o/r#1",
        mode="local",
        task_type=task_type,
        started_ts=int(time.time()),
        workspace=str(tmp_path),
    )
    assert calls == recorded


NOW = 1_800_000_000
DAY = 86400


def _population(brain, rows):
    """rows: (id, age_days, gate status, last gate verdict, pushed, outcome)"""
    con = sqlite3.connect(brain)
    for rid, age, status, last, pushed, outcome in rows:
        ts = NOW - age * DAY
        con.execute(
            "INSERT INTO runs (run_id, ts, task_type, mode, agent) VALUES (?,?,'testgen','local','codex')",
            (rid, ts),
        )
        if status:
            results = json.dumps([last] if last else [])
            con.execute(
                "INSERT INTO testgen_gate_runs VALUES (?,?,?,?)", (rid, status, results, ts)
            )
        branches = '[{"branch": "b"}]' if pushed else "[]"
        con.execute(
            "INSERT INTO run_pushes VALUES (?,'read',NULL,NULL,?,?,?,?)",
            (rid, ts, ts, branches, ts),
        )
        if outcome:
            con.execute(
                "INSERT INTO outcomes (run_id, adjudicated_verdict, merged, durability) VALUES (?,?,1,?)",
                (rid, *outcome),
            )
    return monitor._testgen_population(con, NOW - 90 * DAY, NOW)


def test_the_lane_is_graded_on_saved_results_from_the_first_recorded_run(brain):
    good = {"ok": True, "measured": True}
    got = _population(
        brain,
        [
            ("before", 40, None, None, True, ("PASS", "durable")),
            ("none", 9, "none", None, True, ("PASS", "durable")),
            ("blind", 8, "saved", {"ok": False, "measured": False}, True, None),
            ("failed", 7, "saved", {"ok": False, "measured": True}, True, None),
            ("unpushed", 6, "saved", good, False, None),
            ("won", 5, "saved", good, True, ("PASS", "durable")),
            ("lost_record", 4, None, None, True, None),
        ],
    )
    chain = got["situation_chain"]
    assert (got["demand"], got["demand_before_surface"], got["usable"]) == (6, 1, 3)
    assert (chain["invocation_count"], chain["acted_on"], chain["outcome_success"]) == (4, 1, 1)
    assert "3 of the first 5 that pushed work (bar 8 of 10" in chain["invocation_scope"]


def test_before_any_record_the_lane_has_no_situation_and_says_what_came_before(brain):
    got = _population(brain, [("before", 40, None, None, True, ("PASS", "durable"))])
    assert (got["demand"], got["demand_before_surface"]) == (0, 1)
    assert got["situation_chain"]["invocation_count"] == 0


@pytest.fixture
def dry(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    return lambda task_type, prompt: " ".join(
        dispatcher.plan_dispatch(
            {
                "target": "o/r#1",
                "agent": "codex",
                "mode": "full",
                "task_type": task_type,
                "prompt": prompt,
            },
            dry_run=True,
        )["argv"]
    )


def test_a_lane_brief_for_test_work_carries_the_exact_command_once(dry):
    """The opener sends its own brief, so the testgen template never reached the agent."""
    gate = str(testgen_lane.TESTGEN_GATE)
    assert dry("testgen", "Implement o/r#1.").count(f"python3 {gate}") == 1
    hooked = "Implement o/r#1.\n\n" + lane_hooks.TESTGEN_BLOCK.format(gate=gate)
    assert dry("testgen", hooked).count(f"python3 {gate}") == 1
    assert gate not in dry("implement", "Implement o/r#1.")
