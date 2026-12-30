"""A sweep run without the post-merge recheck must not stand in for one that ran it.

2026-12-13: nine hourly hand runs of durability_sweep.py without ORCH_RUN_RUNTIME_AC=1 exited 0 and
stamped `.last-durability-sweep`, so the tick skipped the sweep and no merge was rechecked on 12-12
or 12-13. The sweep now writes its own `.last-durability-recheck` only when the recheck was allowed
to run, and orchestrate.sh treats the sweep as due while that stamp is stale.
"""

from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

import capabilities
import durability_sweep
import feedback
import paths


@pytest.fixture(autouse=True)
def _runtime_ac_restored(monkeypatch):
    """These tests cover the check as it runs when restored; its retirement (2026-12-30) has its own
    file, test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)


STAMP = durability_sweep.RECHECK_STAMP


@pytest.fixture
def state(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    spec_root = tmp_path / "specs"
    spec_root.mkdir()
    monkeypatch.setenv("ORCH_RUNTIME_AC_SPEC_DIR", str(spec_root))
    return tmp_path


def _canned(post_merge):
    def sweep(**_kw):
        return {"line": "durability_sweep: canned", "runtime_ac_post_merge": post_merge}

    return sweep


RAN = {"rechecked": 1, "errors": [], "error_classes": {}, "attempted": 1, "off": None}


def test_a_run_with_the_recheck_writes_the_stamp(state, monkeypatch):
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setattr(durability_sweep, "sweep_durability", _canned(RAN))
    assert durability_sweep.main([]) == 0
    assert (state / STAMP).is_file()


@pytest.mark.parametrize("why", ["switch off", "dry run", "alarm"])
def test_a_run_without_a_completed_recheck_writes_no_stamp(state, monkeypatch, why):
    argv = []
    post = RAN
    if why == "switch off":
        monkeypatch.delenv("ORCH_RUN_RUNTIME_AC", raising=False)
        post = {"rechecked": 0, "errors": [], "off": "ORCH_RUN_RUNTIME_AC is not 1"}
    else:
        monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    if why == "dry run":
        argv = ["--dry-run"]
        post = {"rechecked": 0, "errors": [], "off": "dry run"}
    if why == "alarm":
        post = dict(RAN, error_classes={"OSError/EMFILE": 5}, attempted=5)
    monkeypatch.setattr(durability_sweep, "sweep_durability", _canned(post))
    expected = 1 if why == "alarm" else 0
    assert durability_sweep.main(argv) == expected
    assert not (state / STAMP).exists()


def test_an_unwritable_stamp_fails_the_run_so_the_tick_backs_off(state, monkeypatch):
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setenv("ORCH_STATE_DIR", str(state / "missing" / "dir"))
    monkeypatch.setattr(durability_sweep, "sweep_durability", _canned(RAN))
    assert durability_sweep.main([]) == 1


@pytest.fixture
def live_sweep(state, monkeypatch):
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setattr(feedback, "DB_PATH", state / "brain.db")
    return state / "specs"


def test_a_missing_spec_root_exits_one_without_advancing_the_stamp(state, live_sweep, capsys):
    live_sweep.rmdir()
    stamp = state / STAMP
    stamp.touch()
    os.utime(stamp, (1_700_000_000, 1_700_000_000))
    before = stamp.stat().st_mtime_ns

    assert durability_sweep.main([]) == 1
    assert f"no spec dir {live_sweep}" in capsys.readouterr().err
    assert stamp.stat().st_mtime_ns == before


def test_an_empty_spec_root_with_zero_candidates_writes_the_stamp(state, live_sweep, capsys):
    assert list(live_sweep.iterdir()) == []
    assert durability_sweep.main([]) == 0
    post_merge = json.loads(capsys.readouterr().out)["runtime_ac_post_merge"]
    assert post_merge["attempted"] == 0
    assert post_merge["off"] is None
    assert (state / STAMP).is_file()


def _shell_block() -> str:
    source = (paths.REPO_ROOT / "orchestrate.sh").read_text()
    due = source[source.index("_due() {") : source.index("\n}\n", source.index("_due() {")) + 3]
    start = source.index("_durability_recheck_owed() {")
    end = source.index("if _durability_sweep_due && _attempt_ok durability-sweep; then")
    return due + source[start:end]


def _due(state, *, switch="1", sweep_due=False, disabled=False, recheck_age_h=None):
    if recheck_age_h is not None:
        stamp = state / STAMP
        stamp.touch()
        then = time.time() - recheck_age_h * 3600
        os.utime(stamp, (then, then))
    stubs = (
        f"_cadence_due() {{ return {0 if sweep_due else 1}; }}\n"
        f"_step_disabled() {{ return {0 if disabled else 1}; }}\n"
        "_step_retired() { return 1; }\n"
        "cadence_days() { echo 0; }\n"
    )
    script = (
        stubs + _shell_block() + "if _durability_sweep_due; then echo DUE; else echo IDLE; fi\n"
    )
    env = {"STAMP_DIR": str(state), "PATH": os.environ["PATH"]}
    if switch is not None:
        env["ORCH_RUN_RUNTIME_AC"] = switch
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=env)
    assert out.returncode == 0, out.stderr
    return out.stdout


def test_a_fresh_sweep_stamp_with_no_recheck_record_is_still_due(state):
    out = _due(state)
    assert out.splitlines()[-1] == "DUE"
    assert "post-merge recheck has not run since any record" in out


def test_a_stale_recheck_stamp_makes_the_sweep_due(state):
    out = _due(state, recheck_age_h=30)
    assert out.splitlines()[-1] == "DUE"
    assert "post-merge recheck has not run since 20" in out


def test_a_recent_recheck_leaves_the_sweep_to_its_own_cadence(state):
    assert _due(state, recheck_age_h=2).splitlines() == ["IDLE"]


@pytest.mark.parametrize("switch", ["0", None])
def test_a_paused_recheck_is_never_owed(state, switch):
    """With ORCH_RUN_RUNTIME_AC paused the stamp never moves; owing it would re-run hourly."""
    assert _due(state, switch=switch).splitlines() == ["IDLE"]


def test_a_disabled_sweep_is_never_due(state):
    assert _due(state, disabled=True).splitlines() == ["IDLE"]


def test_the_sweeps_own_cadence_still_decides_alone(state):
    assert _due(state, sweep_due=True, recheck_age_h=1).splitlines() == ["DUE"]
