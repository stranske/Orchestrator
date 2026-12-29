"""Tests for stopping out-of-group descendant processes when a local run hits its limit."""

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

import pytest

import claims
import dispatcher


def _wait_json(path: Path, *, timeout: float = 5.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            raw = path.read_text().strip()
            if raw:
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    pass
        time.sleep(0.025)
    pytest.fail(f"{path.name} was not written within {timeout}s")


def _wait_gone(pid: int, *, timeout: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not claims._pid_alive(pid):
            return True
        time.sleep(0.05)
    return not claims._pid_alive(pid)


def _start_supervised_run(
    root: Path,
    workspace: Path,
    command: str,
    *,
    limit_s: float = 1.5,
    sample_s: float = 0.1,
) -> tuple[subprocess.Popen, Path]:
    log_path = root / "supervise.log"
    runner = root / "run_supervise.py"
    runner.write_text(
        "import sys\n"
        f"sys.path.insert(0, {str(dispatcher.ORCH_DIR)!r})\n"
        "import dispatcher, router\n"
        f"router.LOCAL_RUN_LIMIT_S = {limit_s!r}\n"
        f"dispatcher.LOCAL_RUN_SAMPLE_S = {sample_s!r}\n"
        "sys.exit(dispatcher._supervise_local(sys.argv[1], sys.argv[2], int(sys.argv[3]), sys.argv[4]))\n"
    )
    env = {
        **os.environ,
        "HANDOFF_DIR": str(root / "handoff"),
        "ORCH_STATE_DIR": str(root / "state"),
        "ORCH_LOCAL_RUNTIME": str(root / "runtime"),
        "ORCH_FEEDBACK_DB": str(root / "brain.db"),
    }
    with log_path.open("w") as fh:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(runner),
                "o/r#2257",
                "run-limit-test",
                str(int(time.time())),
                command,
            ],
            cwd=str(workspace),
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            env=env,
        )
    return proc, log_path


def _write_setsid_worker(
    root: Path,
    *,
    worker_info: Path,
    child_info: Path,
    ignore_sigterm: bool = False,
    orphan_intermediate: bool = False,
) -> Path:
    child_script = root / "setsid_child.py"
    child_script.write_text(
        "import json, os, pathlib, signal, sys, time\n"
        "os.setsid()\n"
        + ("signal.signal(signal.SIGTERM, signal.SIG_IGN)\n" if ignore_sigterm else "")
        + "info = {'pid': os.getpid(), 'ppid': os.getppid(), 'pgid': os.getpgrp()}\n"
        + f"pathlib.Path({str(child_info)!r}).write_text(json.dumps(info))\n"
        + "time.sleep(60)\n"
    )
    worker_script = root / "worker.py"
    if orphan_intermediate:
        intermediate_script = root / "intermediate.py"
        intermediate_script.write_text(
            "import subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, {str(child_script)!r}])\n"
            "time.sleep(0.4)\n"
        )
        worker_script.write_text(
            "import json, os, pathlib, subprocess, sys, time\n"
            f"helper = subprocess.Popen([sys.executable, {str(intermediate_script)!r}])\n"
            "info = {'pid': os.getpid(), 'pgid': os.getpgrp(), 'helper_pid': helper.pid}\n"
            f"pathlib.Path({str(worker_info)!r}).write_text(json.dumps(info))\n"
            "helper.wait()\n"
            "time.sleep(60)\n"
        )
    else:
        worker_script.write_text(
            "import json, os, pathlib, subprocess, sys, time\n"
            f"subprocess.Popen([sys.executable, {str(child_script)!r}])\n"
            "info = {'pid': os.getpid(), 'pgid': os.getpgrp()}\n"
            f"pathlib.Path({str(worker_info)!r}).write_text(json.dumps(info))\n"
            "time.sleep(60)\n"
        )
    return worker_script


def _cleanup_pids(*pids: int) -> None:
    for pid in pids:
        if pid > 0:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)


def test_a_timed_out_run_stops_commands_in_their_own_process_group(tmp_path):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    worker_info_path = tmp_path / "worker.json"
    child_info_path = tmp_path / "child.json"
    worker = _write_setsid_worker(
        tmp_path, worker_info=worker_info_path, child_info=child_info_path
    )
    run, log_path = _start_supervised_run(
        tmp_path,
        workspace,
        "exec " + shlex.join([sys.executable, str(worker)]),
        limit_s=1.5,
        sample_s=0.1,
    )
    worker_pid = 0
    child_pid = 0
    try:
        worker_info = _wait_json(worker_info_path)
        child_info = _wait_json(child_info_path)
        worker_pid = int(worker_info["pid"])
        child_pid = int(child_info["pid"])
        assert child_info["pgid"] != worker_info["pgid"]
        assert claims._pid_alive(child_pid)

        assert run.wait(timeout=10) == 124
        assert _wait_gone(worker_pid)
        assert _wait_gone(child_pid), f"setsid child {child_pid} still alive after timeout"

        log_text = log_path.read_text()
        assert "[orchestrator] local run timed out after 1.5s" in log_text
        assert "[orchestrator] stopped 1 recorded descendant(s)" in log_text
    finally:
        _cleanup_pids(child_pid, worker_pid)
        if run.poll() is None:
            run.kill()
            run.wait(timeout=5)


def test_a_process_the_run_did_not_start_is_left_alone(tmp_path):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    bystander = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=str(workspace),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    worker_info_path = tmp_path / "worker.json"
    child_info_path = tmp_path / "child.json"
    worker = _write_setsid_worker(
        tmp_path, worker_info=worker_info_path, child_info=child_info_path
    )
    run, _log_path = _start_supervised_run(
        tmp_path,
        workspace,
        "exec " + shlex.join([sys.executable, str(worker)]),
        limit_s=1.5,
        sample_s=0.1,
    )
    worker_pid = 0
    child_pid = 0
    try:
        worker_info = _wait_json(worker_info_path)
        child_info = _wait_json(child_info_path)
        worker_pid = int(worker_info["pid"])
        child_pid = int(child_info["pid"])
        assert claims._pid_alive(bystander.pid)
        assert claims._pid_alive(child_pid)

        assert run.wait(timeout=10) == 124
        assert _wait_gone(child_pid)
        assert bystander.poll() is None
        assert claims._pid_alive(bystander.pid)
    finally:
        _cleanup_pids(child_pid, worker_pid)
        if run.poll() is None:
            run.kill()
            run.wait(timeout=5)
        if bystander.poll() is None:
            bystander.terminate()
            try:
                bystander.wait(timeout=5)
            except subprocess.TimeoutExpired:
                bystander.kill()
                bystander.wait(timeout=5)


def test_sigterm_ignoring_descendant_in_own_process_group_is_sigkilled(tmp_path):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    worker_info_path = tmp_path / "worker.json"
    child_info_path = tmp_path / "child.json"
    worker = _write_setsid_worker(
        tmp_path,
        worker_info=worker_info_path,
        child_info=child_info_path,
        ignore_sigterm=True,
    )
    run, log_path = _start_supervised_run(
        tmp_path,
        workspace,
        "exec " + shlex.join([sys.executable, str(worker)]),
        limit_s=1.5,
        sample_s=0.1,
    )
    worker_pid = 0
    child_pid = 0
    try:
        worker_info = _wait_json(worker_info_path)
        child_info = _wait_json(child_info_path)
        worker_pid = int(worker_info["pid"])
        child_pid = int(child_info["pid"])
        assert child_info["pgid"] != worker_info["pgid"]
        assert claims._pid_alive(child_pid)

        assert run.wait(timeout=12) == 124
        assert _wait_gone(child_pid), f"SIGTERM-ignoring child {child_pid} survived SIGKILL"
        assert "[orchestrator] stopped 1 recorded descendant(s)" in log_path.read_text()
    finally:
        _cleanup_pids(child_pid, worker_pid)
        if run.poll() is None:
            run.kill()
            run.wait(timeout=5)


def test_orphaned_descendant_reparented_before_timeout_is_stopped(tmp_path):
    workspace = tmp_path / "worktree"
    workspace.mkdir()
    worker_info_path = tmp_path / "worker.json"
    child_info_path = tmp_path / "child.json"
    worker = _write_setsid_worker(
        tmp_path,
        worker_info=worker_info_path,
        child_info=child_info_path,
        orphan_intermediate=True,
    )
    run, log_path = _start_supervised_run(
        tmp_path,
        workspace,
        "exec " + shlex.join([sys.executable, str(worker)]),
        limit_s=1.5,
        sample_s=0.1,
    )
    worker_pid = 0
    child_pid = 0
    try:
        worker_info = _wait_json(worker_info_path)
        child_info = _wait_json(child_info_path)
        worker_pid = int(worker_info["pid"])
        child_pid = int(child_info["pid"])
        helper_pid = int(worker_info["helper_pid"])
        # Confirm intermediate helper exits before the run times out, reparenting the setsid child.
        assert _wait_gone(helper_pid, timeout=2.0)
        assert claims._pid_alive(child_pid)

        assert run.wait(timeout=10) == 124
        assert _wait_gone(child_pid), f"orphaned setsid child {child_pid} survived timeout"
        assert "[orchestrator] stopped 1 recorded descendant(s)" in log_path.read_text()
    finally:
        _cleanup_pids(child_pid, worker_pid)
        if run.poll() is None:
            run.kill()
            run.wait(timeout=5)


def test_reused_pid_with_different_start_is_never_signalled(tmp_path):
    unrelated = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=str(tmp_path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    dummy = subprocess.Popen(
        [sys.executable, "-c", "pass"],
        cwd=str(tmp_path),
        start_new_session=True,
    )
    try:
        dummy.wait(timeout=5)
        stale_descendants = {
            (unrelated.pid, "ticks:0"),
            (unrelated.pid, "lstart:Thu Jan 1 00:00:00 1970"),
        }
        dispatcher._stop_local_group(dummy, stale_descendants)
        assert unrelated.poll() is None
        assert claims._pid_alive(unrelated.pid)
    finally:
        if unrelated.poll() is None:
            unrelated.terminate()
            try:
                unrelated.wait(timeout=5)
            except subprocess.TimeoutExpired:
                unrelated.kill()
                unrelated.wait(timeout=5)
