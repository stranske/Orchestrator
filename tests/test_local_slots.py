"""Exercise slot cleanup through the detached wrapper and the real claims store."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import campaign_trial
import claims
import dispatcher
import local_loop
import router

TARGET = "o/r#1"
RUN_ID = "slot-test"


@pytest.fixture
def slot_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HANDOFF_DIR", str(tmp_path))
    monkeypatch.setenv("ORCH_LOCAL_LOOP_STATE", str(tmp_path / "loop"))
    monkeypatch.setenv("ORCH_LOCAL_AGENT_CAP", "1")
    monkeypatch.setattr(local_loop, "STATE_DIR", tmp_path / "loop")
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", tmp_path / "dispatch-logs")
    return tmp_path


@pytest.fixture
def detached(slot_state, monkeypatch):
    """Use the real wrapper, claim release, Git and worker processes, with a short idle clock."""
    root = slot_state
    shim = root / "python-step"
    requests = root / "tick-requests.jsonl"
    tick = root / "tick.py"
    tick.write_text(
        "import json, sys\n"
        f"sys.path.insert(0, {str(dispatcher.ORCH_DIR)!r})\n"
        "import claims\n"
        f"with open({str(requests)!r}, 'a') as f:\n"
        "    f.write(json.dumps([sys.argv[1:], claims.active_claims()]) + '\\n')\n"
    )
    shim.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"sys.path.insert(0, {str(dispatcher.ORCH_DIR)!r})\n"
        "if sys.argv[2:3] == ['_supervise-local']:\n"
        "    import dispatcher\n"
        "    dispatcher.LOCAL_RUN_IDLE_S = 2\n"
        "    dispatcher.LOCAL_RUN_SAMPLE_S = 0.1\n"
        "    sys.exit(dispatcher.main(sys.argv[2:]))\n"
        "if sys.argv[2:3] == ['_wake-if-waiting']:\n"
        "    import local_loop\n"
        f"    local_loop.__file__ = {str(tick)!r}\n"
        "    sys.exit(local_loop.main(sys.argv[2:]))\n"
        "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])\n"
    )
    shim.chmod(0o700)
    monkeypatch.setattr(dispatcher.adapters, "wrapper_python", lambda: str(shim))
    monkeypatch.setattr(dispatcher.feedback, "record_run", lambda *a, **kw: None)
    monkeypatch.setattr(dispatcher.adapters, "record_ledger", lambda *a, **kw: None)
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(root))
    monkeypatch.setenv("ORCH_STATE_DIR", str(root / "state"))
    monkeypatch.setenv("ORCH_FEEDBACK_DB", str(root / "brain.db"))

    workspace = root / "worktree"
    workspace.mkdir()
    worker_pid = root / "worker.pid"
    server_pid = root / "server.pid"
    worker = root / "agent.py"
    worker.write_text(
        "import os, pathlib, subprocess, sys, time\n"
        "if 'push' in sys.argv:\n"
        "    subprocess.run(['git', '-c', 'user.name=Test', '-c', 'user.email=test@example.com',\n"
        "                    'commit', '--allow-empty', '-qm', 'agent work'], check=True)\n"
        "    subprocess.run(['git', 'push', 'origin', 'HEAD:refs/heads/work'], check=True)\n"
        "    server = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"    pathlib.Path({str(server_pid)!r}).write_text(str(server.pid))\n"
        "if 'stubborn-server' in sys.argv:\n"
        "    server = subprocess.Popen([\n"
        "        sys.executable,\n"
        "        '-c',\n"
        "        'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)',\n"
        "    ])\n"
        f"    pathlib.Path({str(server_pid)!r}).write_text(str(server.pid))\n"
        f"pathlib.Path({str(worker_pid)!r}).write_text(str(os.getpid()))\n"
        "if 'finish' not in sys.argv:\n"
        "    time.sleep(60)\n"
    )
    wrappers = []
    popen = subprocess.Popen

    def capture_wrapper(argv, *args, **kwargs):
        process = popen(argv, *args, **kwargs)
        if argv[:2] == ["bash", "-lc"]:
            wrappers.append(process)
        return process

    monkeypatch.setattr(dispatcher.subprocess, "Popen", capture_wrapper)

    def start(*args):
        assert claims.claim(TARGET, "codex")
        dispatcher._spawn(
            {
                "target": TARGET,
                "agent": "codex",
                "mode": "full",
                "task_type": "implement",
                "cwd": str(workspace),
                "run_id": RUN_ID,
                "wrapped": "exec " + shlex.join([sys.executable, str(worker), *args]),
            }
        )
        return wrappers[-1]

    yield SimpleNamespace(
        start=start,
        workspace=workspace,
        worker_pid=worker_pid,
        server_pid=server_pid,
        requests=requests,
        marker=dispatcher.DISPATCH_LOG_DIR / "done" / f"{RUN_ID}.json",
        log=dispatcher.DISPATCH_LOG_DIR / "o__r_1.codex.log",
    )

    for wrapper in wrappers:
        if wrapper.poll() is None:
            for pid_file in (worker_pid, server_pid):
                if pid_file.exists():
                    with contextlib.suppress(ProcessLookupError):
                        os.kill(int(pid_file.read_text()), signal.SIGKILL)
            wrapper.wait(timeout=5)


def _written(path: Path) -> str:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if path.exists() and (content := path.read_text().strip()):
            return content
        time.sleep(0.025)
    pytest.fail(f"{path.name} was not written")


def test_a_leftover_server_does_not_hold_the_slot(detached, tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-q"], cwd=detached.workspace, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote)], cwd=detached.workspace, check=True
    )

    run = detached.start("push")
    server = int(_written(detached.server_pid))
    assert claims._pid_alive(server)
    assert run.wait(timeout=8) == 0
    assert "stopping idle process group after push" in detached.log.read_text()
    assert not claims._pid_alive(server)
    assert claims.holder(TARGET) is None


def test_a_run_past_the_limit_releases_its_slot(detached):
    run = detached.start()
    worker = int(_written(detached.worker_pid))
    assert claims._pid_alive(worker)
    assert not router.local_capacity(load1=0)["ok"]
    old = time.time() - router.LOCAL_RUN_LIMIT_S - 60
    assert claims.update_metadata(TARGET, "codex", started_ts=old, ts=old)

    assert run.wait(timeout=4) == 124
    assert not claims._pid_alive(worker)
    assert claims.holder(TARGET) is None
    assert router.local_capacity(load1=0)["ok"]
    assert json.loads(detached.marker.read_text())["rc"] == 124
    assert "local run timed out" in detached.log.read_text()


def test_drainable_excludes_runs_past_the_limit(slot_state, monkeypatch):
    monkeypatch.setenv("ORCH_LOCAL_AGENT_CAP", "3")
    for number in range(1, 4):
        target = f"o/r#{number}"
        assert claims.claim(target, "codex", pid=os.getpid())
        assert claims.update_metadata(target, "codex", ts=time.time() - 3 * 3600 - number)

    result = router.local_capacity(load1=0)

    assert (result["running"], result["drainable"], result["ok"]) == (3, 0, False)
    for number in range(1, 4):
        assert f"o/r#{number} (3h " in result["reason"]


def test_a_campaign_trial_reservation_takes_no_agent_slot(slot_state, monkeypatch):
    monkeypatch.setenv("ORCH_LOCAL_AGENT_CAP", "3")
    for number in range(1, 6):
        assert claims.claim(f"o/r#{number}", campaign_trial.TRIAL_AGENT, pid=0)
    assert claims.claim("o/r#6", "codex", pid=os.getpid())

    result = router.local_capacity(load1=0)

    assert (result["running"], result["ok"]) == (1, True)
    # The reservation still keeps every other starter off its target.
    assert claims.holder("o/r#1")["agent"] == campaign_trial.TRIAL_AGENT

    for number in (7, 8):
        assert claims.claim(f"o/r#{number}", "codex", pid=os.getpid())
    full = router.local_capacity(load1=0)
    assert (full["running"], full["drainable"], full["ok"]) == (3, 3, False)


def test_longest_waiting_is_served_first(slot_state):
    prs = [
        {
            "number": number,
            "repository": {"nameWithOwner": "o/r"},
            "state": "OPEN",
            "headRefOid": "head",
            "labels": {"nodes": []},
            "commits": {
                "nodes": [{"commit": {"oid": "head", "statusCheckRollup": {"state": "FAILURE"}}}]
            },
        }
        for number in (1, 2, 3)
    ]
    launches = []

    def launch(_agent, target, *_args):
        launches.append(target)
        return {}

    tick = local_loop.Tick(
        SimpleNamespace(looped_prs=lambda: prs),
        apply=True,
        now=lambda: 1000,
        capacity=lambda: {"ok": not launches, "reason": "test capacity", "drainable": 1},
        running=lambda _targets: False,
        launch=launch,
    )
    for pr, since in zip(prs, (None, 900, 800)):
        state = tick.new_state(pr, f"o/r#{pr['number']}", None, "o/r")
        state["rounds"][0]["closed"] = True
        tick.save(dict(state, waiting_since=since))

    tick.run()

    assert launches == ["o/r#3"]
    assert [item["target"] for item in tick.items] == ["o/r#3", "o/r#2", "o/r#1"]


@pytest.mark.parametrize("waiting", [True, False])
def test_a_finished_run_starts_the_next_waiting_one(detached, waiting):
    for target in ("o/r#2", "o/r#3"):
        path = local_loop.state_path(target)
        path.parent.mkdir(exist_ok=True)
        path.write_text(
            json.dumps(
                {"target": target, "status": "active", "waiting_since": 100 if waiting else None}
            )
        )

    assert detached.start("finish").wait(timeout=5) == 0
    assert claims.holder(TARGET) is None
    if waiting:
        assert json.loads(_written(detached.requests)) == [["tick", "--apply"], {}]
    else:
        assert not detached.requests.exists()


def test_sigterm_ignoring_leftover_server_is_killed_when_agent_exits(detached):
    run = detached.start("stubborn-server", "finish")
    server = int(_written(detached.server_pid))
    assert run.wait(timeout=8) == 0
    assert not claims._pid_alive(server)
    assert claims.holder(TARGET) is None


def test_unpushed_idle_run_is_not_stopped_before_wall_clock_limit(detached):
    run = detached.start()
    worker = int(_written(detached.worker_pid))
    assert claims._pid_alive(worker)
    time.sleep(2.5)
    assert run.poll() is None
    assert claims._pid_alive(worker)
    assert claims.holder(TARGET) is not None


def test_drainable_counts_only_runs_younger_than_the_limit(slot_state, monkeypatch):
    monkeypatch.setenv("ORCH_LOCAL_AGENT_CAP", "3")
    now = time.time()
    for number, age in ((1, 3 * 3600 + 5), (2, 120), (3, 2 * 3600 + 10)):
        target = f"o/r#{number}"
        assert claims.claim(target, "codex", pid=os.getpid())
        assert claims.update_metadata(target, "codex", started_ts=now - age, ts=now - age)

    result = router.local_capacity(load1=0)

    assert (result["running"], result["drainable"], result["ok"]) == (3, 1, False)
    assert "o/r#1 (3h " in result["reason"]
    assert "o/r#3 (2h " in result["reason"]
    assert "o/r#2" not in result["reason"]


def test_wake_ignores_inactive_excluded_and_targetless_state(detached):
    local_loop.STATE_DIR.mkdir(parents=True, exist_ok=True)
    cases = {
        "done.json": {"target": "o/r#2", "status": "done", "waiting_since": 100},
        "handed.json": {"target": "o/r#3", "status": "handed-off", "waiting_since": 100},
        "bool.json": {"target": "o/r#4", "status": "active", "waiting_since": True},
        "excluded.json": {
            "target": "stranske/collab-admin#9",
            "status": "active",
            "waiting_since": 100,
        },
        "missing-target.json": {"status": "active", "waiting_since": 100},
    }
    for name, payload in cases.items():
        (local_loop.STATE_DIR / name).write_text(json.dumps(payload))

    assert detached.start("finish").wait(timeout=5) == 0
    assert claims.holder(TARGET) is None
    assert not detached.requests.exists()


def test_wait_is_cleared_when_pr_leaves_queue_or_closes(detached):
    pr = {
        "number": 2,
        "repository": {"nameWithOwner": "o/r"},
        "state": "OPEN",
        "headRefOid": "head",
        "labels": {"nodes": []},
        "commits": {
            "nodes": [{"commit": {"oid": "head", "statusCheckRollup": {"state": "PENDING"}}}]
        },
    }
    tick = local_loop.Tick(
        SimpleNamespace(looped_prs=lambda: [pr]),
        apply=True,
        now=lambda: 1000,
        capacity=lambda: {"ok": False, "reason": "full", "drainable": 1},
        running=lambda _targets: False,
    )
    open_state = tick.new_state(pr, "o/r#2", None, "o/r")
    open_state["rounds"][0]["closed"] = True
    tick.save(dict(open_state, waiting_since=500))
    closed_state = tick.new_state(pr, "o/r#9", None, "o/r")
    tick.save(dict(closed_state, waiting_since=400))

    tick.run()

    assert local_loop.load_state("o/r#2")["waiting_since"] is None
    assert local_loop.load_state("o/r#9")["waiting_since"] is None
    assert detached.start("finish").wait(timeout=5) == 0
    assert not detached.requests.exists()


def test_non_finite_claim_age_does_not_crash_local_capacity(slot_state, monkeypatch):
    monkeypatch.setenv("ORCH_LOCAL_AGENT_CAP", "2")
    monkeypatch.setattr(
        router.claims,
        "active_claims",
        lambda include_meta=False: {
            "o/r#1": {"started_ts": float("nan"), "age_s": float("inf")},
        },
    )

    result = router.local_capacity(load1=0)

    assert (result["running"], result["drainable"], result["ok"]) == (1, 1, True)
