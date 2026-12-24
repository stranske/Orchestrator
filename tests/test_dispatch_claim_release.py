"""Hermetic regressions for releasing target claims on dispatch skip and spawn failure."""

from __future__ import annotations

import socket
import subprocess
import sys

import pytest

import claims
import dispatcher

_REAL_POPEN = subprocess.Popen


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Isolate claims, state, logs, and forbid unexpected subprocess or network calls."""
    monkeypatch.setenv("HANDOFF_DIR", str(tmp_path / "handoff"))
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(tmp_path / "runtime"))
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(dispatcher.feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(dispatcher, "write_heartbeat", lambda: None)

    def forbidden(*args, **kwargs):
        pytest.fail("unexpected external process or network call")

    monkeypatch.setattr(dispatcher.subprocess, "run", forbidden)
    monkeypatch.setattr(dispatcher.subprocess, "Popen", forbidden)
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)


def test_run_releases_the_claim_of_a_skipped_assignment(monkeypatch):
    """dispatcher.run releases claims on both skipped paths when dry_run is False."""
    unbuildable_target = "o/r#101"
    error_target = "o/r#102"
    assert claims.claim(unbuildable_target, "codex") is True
    assert claims.claim(error_target, "cursor") is True
    assert claims.holder(unbuildable_target)["agent"] == "codex"
    assert claims.holder(error_target)["agent"] == "cursor"

    def fake_plan(assignment, *, dry_run=False):
        if assignment["target"] == unbuildable_target:
            return None
        return {"error": "provision failed: worktree error", "agent": assignment["agent"]}

    monkeypatch.setattr(dispatcher, "plan_dispatch", fake_plan)

    result = dispatcher.run(
        {
            "assignments": [
                {"target": unbuildable_target, "agent": "codex", "task_type": "implement"},
                {"target": error_target, "agent": "cursor", "task_type": "implement"},
            ]
        },
        dry_run=False,
        heartbeat=False,
    )

    assert result["count"] == 0
    assert result["launched"] == []
    assert [row["reason"] for row in result["skipped"]] == [
        "unknown agent / unbuildable",
        "provision failed: worktree error",
    ]
    assert claims.holder(unbuildable_target) is None
    assert claims.holder(error_target) is None
    assert not (claims._claims_dir() / claims._slug(unbuildable_target)).exists()
    assert not (claims._claims_dir() / claims._slug(error_target)).exists()
    # Both targets can immediately be claimed again by another agent.
    assert claims.claim(unbuildable_target, "gemini") is True
    assert claims.claim(error_target, "gemini") is True


def test_run_dry_run_preserves_existing_claims_when_skipped(monkeypatch):
    """dry_run=True must not release a live claim on either skipped path."""
    unbuildable_target = "o/r#103"
    error_target = "o/r#104"
    assert claims.claim(unbuildable_target, "codex") is True
    assert claims.claim(error_target, "cursor") is True

    def fake_plan(assignment, *, dry_run=False):
        if assignment["target"] == unbuildable_target:
            return None
        return {"error": "storage refused", "agent": assignment["agent"]}

    monkeypatch.setattr(dispatcher, "plan_dispatch", fake_plan)

    result = dispatcher.run(
        {
            "assignments": [
                {"target": unbuildable_target, "agent": "codex", "task_type": "implement"},
                {"target": error_target, "agent": "cursor", "task_type": "implement"},
            ]
        },
        dry_run=True,
        heartbeat=False,
    )

    assert result["count"] == 0
    assert len(result["skipped"]) == 2
    assert claims.holder(unbuildable_target)["agent"] == "codex"
    assert claims.holder(error_target)["agent"] == "cursor"


def test_run_skip_does_not_release_another_agents_claim(monkeypatch):
    """Skipping an assignment for one agent must leave another agent's claim intact."""
    target = "o/r#105"
    assert claims.claim(target, "claude") is True
    monkeypatch.setattr(dispatcher, "plan_dispatch", lambda _a, *, dry_run=False: None)

    result = dispatcher.run(
        {"assignments": [{"target": target, "agent": "codex", "task_type": "implement"}]},
        dry_run=False,
        heartbeat=False,
    )

    assert result["count"] == 0
    assert len(result["skipped"]) == 1
    assert claims.holder(target)["agent"] == "claude"


def test_delegate_releases_the_claim_when_spawn_raises(tmp_path, monkeypatch):
    """dispatcher.delegate releases the claim and re-raises when _spawn fails."""
    target = "o/r#201"
    monkeypatch.setattr(dispatcher, "linked_open_prs", lambda _target: [])
    monkeypatch.setattr(
        dispatcher,
        "plan_dispatch",
        lambda a, *, dry_run=False: {
            **a,
            "cwd": str(tmp_path),
            "wrapped": "true",
            "run_id": "test-spawn-error",
        },
    )

    saw_claim_held = False

    def failing_spawn(d):
        nonlocal saw_claim_held
        holder = claims.holder(d["target"])
        saw_claim_held = holder is not None and holder.get("agent") == "codex"
        raise RuntimeError("spawn failed before start")

    monkeypatch.setattr(dispatcher, "_spawn", failing_spawn)

    with pytest.raises(RuntimeError, match="spawn failed before start"):
        dispatcher.delegate("codex", target, "opener", "Bounded work")

    assert saw_claim_held is True
    assert claims.holder(target) is None
    assert not (claims._claims_dir() / claims._slug(target)).exists()
    assert claims.claim(target, "cursor") is True


def test_delegate_releases_the_claim_when_popen_raises_inside_spawn(tmp_path, monkeypatch):
    """Real _spawn raising from subprocess.Popen releases delegate's claim and re-raises."""
    target = "o/r#202"
    monkeypatch.setattr(dispatcher, "linked_open_prs", lambda _target: [])
    monkeypatch.setattr(
        dispatcher,
        "plan_dispatch",
        lambda a, *, dry_run=False: {
            **a,
            "cwd": str(tmp_path),
            "wrapped": "true",
            "run_id": "test-popen-error",
        },
    )
    monkeypatch.setattr(dispatcher.feedback, "record_run", lambda *_a, **_kw: None)
    monkeypatch.setattr(dispatcher.adapters, "record_ledger", lambda *_a, **_kw: None)
    monkeypatch.setattr(dispatcher.adapters, "wrapper_python", lambda: sys.executable)
    monkeypatch.setattr(dispatcher.adapters, "done_marker_cmd", lambda *_a, **_kw: "true")

    def failing_popen(*_args, **_kwargs):
        raise OSError("execve refused")

    monkeypatch.setattr(dispatcher.subprocess, "Popen", failing_popen)

    with pytest.raises(OSError, match="execve refused"):
        dispatcher.delegate("codex", target, "opener", "Bounded work")

    assert claims.holder(target) is None
    assert not (claims._claims_dir() / claims._slug(target)).exists()
    assert claims.claim(target, "cursor") is True


def test_run_releases_claim_when_provision_fails_in_plan_dispatch(monkeypatch):
    """Real plan_dispatch returning a provision error causes dispatcher.run to release the claim."""
    target = "o/r#106"
    assert claims.claim(target, "codex") is True
    monkeypatch.setattr(
        dispatcher.provision,
        "provision",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("worktree creation failed")),
    )

    result = dispatcher.run(
        {
            "assignments": [
                {
                    "target": target,
                    "agent": "codex",
                    "mode": "mid",
                    "task_type": "implement",
                    "prompt": "Bounded work",
                }
            ]
        },
        dry_run=False,
        heartbeat=False,
    )

    assert result["count"] == 0
    assert len(result["skipped"]) == 1
    assert "provision failed: worktree creation failed" in result["skipped"][0]["reason"]
    assert claims.holder(target) is None
    assert not (claims._claims_dir() / claims._slug(target)).exists()
    assert claims.claim(target, "cursor") is True


@pytest.mark.parametrize("post_start_mode", ["unstamped", "stamped"])
def test_delegate_preserves_the_claim_when_spawn_raises_after_process_starts(
    tmp_path, monkeypatch, request, post_start_mode
):
    """Once Popen has started a worker, a post-start exception must not release its claim."""
    target = "o/r#203" if post_start_mode == "unstamped" else "o/r#204"
    agent = "muse" if post_start_mode == "unstamped" else "codex"
    monkeypatch.setattr(dispatcher, "linked_open_prs", lambda _target: [])
    monkeypatch.setattr(
        dispatcher,
        "plan_dispatch",
        lambda a, *, dry_run=False: {
            **a,
            "cwd": str(tmp_path),
            "wrapped": "true",
            "run_id": f"test-post-start-{post_start_mode}",
        },
    )
    monkeypatch.setattr(dispatcher.feedback, "record_run", lambda *_a, **_kw: None)
    monkeypatch.setattr(dispatcher.adapters, "record_ledger", lambda *_a, **_kw: None)
    monkeypatch.setattr(dispatcher.adapters, "wrapper_python", lambda: sys.executable)
    monkeypatch.setattr(dispatcher.adapters, "done_marker_cmd", lambda *_a, **_kw: "true")

    real_update_metadata = claims.update_metadata
    worker: subprocess.Popen[bytes] | None = None

    def start_real_worker(_argv, **kwargs):
        nonlocal worker
        kwargs["stdin"] = subprocess.PIPE
        worker = _REAL_POPEN(["bash", "-c", "read -r line"], **kwargs)

        def cleanup():
            if worker is not None and worker.poll() is None:
                worker.communicate(timeout=30)

        request.addfinalizer(cleanup)
        return worker

    monkeypatch.setattr(dispatcher.subprocess, "Popen", start_real_worker)

    if post_start_mode == "unstamped":
        monkeypatch.setattr(
            dispatcher,
            "_record_muse_usage",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("post-start accounting failure")),
        )
        expected_exc = RuntimeError
        expected_match = "post-start accounting failure"
    else:

        def stamp_then_break_log(*args, **kwargs):
            stamped = real_update_metadata(*args, **kwargs)
            assert stamped is True
            log_path = kwargs.get("log")
            assert log_path is not None
            # Replace the log file with a directory so writing the warning raises after stamping.
            log_file = (
                tmp_path / "logs" / f"{target.replace('/', '__').replace('#', '_')}.{agent}.log"
            )
            log_file.unlink()
            log_file.mkdir()
            raise RuntimeError("post-stamp metadata hook failure")

        monkeypatch.setattr(claims, "update_metadata", stamp_then_break_log)
        expected_exc = OSError
        expected_match = None

    with pytest.raises(expected_exc, match=expected_match):
        dispatcher.delegate(agent, target, "opener", "Bounded work")

    assert worker is not None and worker.poll() is None
    holder = claims.holder(target)
    assert holder is not None and holder.get("agent") == agent
    assert (claims._claims_dir() / claims._slug(target)).is_dir()
    assert claims.claim(target, "cursor") is False

    worker.communicate(timeout=30)
