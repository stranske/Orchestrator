"""Tests for agent-runtime and replay-trial retention (issue #1979)."""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

import pytest

# Import the retention functions
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import claims
import dispatcher as disp_module
import feedback
import replay_trial
from dispatcher import (
    AGENT_RUNTIME_RETENTION_DAYS_DEFAULT,
    AGENT_RUNTIME_RETENTION_ENV,
    _collect_active_agent_runtime_sessions,
    agent_runtime_retention_days,
    format_agent_runtime_retention,
    prune_agent_runtime,
)


def _set_tree_mtime(path: Path, ts: float) -> None:
    """Set mtime on `path` and every non-symlink descendant (bottom-up so dirs keep `ts`)."""
    if path.is_dir() and not path.is_symlink():
        for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
            for name in files + dirs:
                child = os.path.join(root, name)
                if not os.path.islink(child):
                    os.utime(child, (ts, ts))
    if not path.is_symlink():
        os.utime(path, (ts, ts))


def _make_fake_venv(venvs_dir: Path, repo: str, *, mtime: float, sealed: bool = False) -> Path:
    """Create a realistic minimal replay-trial venv with `.replay-ready` and optional `seal()`."""
    venv_dir = venvs_dir / replay_trial.slug(repo)
    (venv_dir / "bin").mkdir(parents=True, exist_ok=True)
    (venv_dir / "lib" / "python3.13" / "site-packages").mkdir(parents=True, exist_ok=True)
    (venv_dir / "bin" / "python").write_text("#!/bin/sh\n")
    (venv_dir / "lib" / "python3.13" / "site-packages" / "pkg.py").write_text("x = 1\n")
    (venv_dir / ".replay-ready").write_text("pytest\n")
    _set_tree_mtime(venv_dir, mtime)
    if sealed:
        replay_trial.seal(venv_dir)
    return venv_dir


@pytest.fixture
def isolated_runtime_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Isolate AGENT_RUNTIME_DIR, claims HANDOFF_DIR, and Brain feedback.DB_PATH."""
    agent_runtime = tmp_path / "agent-runtime"
    agent_runtime.mkdir(parents=True)
    handoff = tmp_path / "handoff"
    handoff.mkdir(parents=True)
    db_path = tmp_path / "feedback" / "orchestrator.db"

    monkeypatch.setattr(disp_module, "AGENT_RUNTIME_DIR", agent_runtime)
    monkeypatch.setenv("HANDOFF_DIR", str(handoff))
    monkeypatch.setattr(feedback, "DB_PATH", db_path)
    return tmp_path, agent_runtime, handoff, db_path


@pytest.fixture
def isolated_replay_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Isolate replay_trial.DATA and replay_trial.VENVS."""
    data_dir = tmp_path / "replay-trial"
    venvs_dir = data_dir / "venvs"
    venvs_dir.mkdir(parents=True)
    monkeypatch.setattr(replay_trial, "DATA", data_dir)
    monkeypatch.setattr(replay_trial, "VENVS", venvs_dir)
    return tmp_path, data_dir, venvs_dir


def test_old_sessions_go_and_auth_config_and_recent_sessions_stay():
    """Named test: old sessions are removed, auth/config and recent sessions are kept."""
    with tempfile.TemporaryDirectory() as tmpdir_str:
        tmpdir = Path(tmpdir_str)

        # Create agent-runtime structure
        agent_runtime = tmpdir / "agent-runtime"
        agent_runtime.mkdir()

        # Create cursor runtime with old and recent sessions
        cursor_base = agent_runtime / "cursor"
        cursor_base.mkdir()
        cursor_home = cursor_base / ".cursor"
        cursor_home.mkdir()
        chats_dir = cursor_home / "chats"
        chats_dir.mkdir()
        config_dir = cursor_base / "config"
        config_dir.mkdir()

        now = time.time()

        # Old chat (40 days old - should be removed)
        old_chat = chats_dir / "old_chat"
        old_chat.mkdir()
        (old_chat / "data.json").write_text('{"old": true}')
        old_time = now - (40 * 86400)
        _set_tree_mtime(old_chat, old_time)

        # Recent chat (1 day old - should be kept)
        recent_chat = chats_dir / "recent_chat"
        recent_chat.mkdir()
        (recent_chat / "data.json").write_text('{"recent": true}')
        recent_time = now - (1 * 86400)
        _set_tree_mtime(recent_chat, recent_time)

        # Auth config (should be kept regardless of age)
        auth_file = config_dir / "cli-config.json"
        auth_file.write_text('{"token": "secret"}')
        old_auth_time = now - (100 * 86400)
        os.utime(auth_file, (old_auth_time, old_auth_time))

        # Isolate global runtime, claims, and Brain state
        original_dir = disp_module.AGENT_RUNTIME_DIR
        original_db = feedback.DB_PATH
        original_handoff = os.environ.get("HANDOFF_DIR")

        disp_module.AGENT_RUNTIME_DIR = agent_runtime
        feedback.DB_PATH = tmpdir / "feedback" / "orchestrator.db"
        os.environ["HANDOFF_DIR"] = str(tmpdir / "handoff")

        try:
            # Run retention with 30 day threshold
            report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)

            # Check report
            assert report["bytes_found"] > 0
            assert report["bytes_removed"] > 0
            assert report["failed"] == 0

            # Check that old chat was removed
            assert not old_chat.exists(), "Old chat should have been removed"

            # Check that recent chat was kept
            assert recent_chat.exists(), "Recent chat should have been kept"

            # Check that auth config was kept
            assert auth_file.exists(), "Auth config should have been kept"

            # Verify the report structure
            assert "agents" in report
            assert len(report["agents"]) > 0
            cursor_agent = next((a for a in report["agents"] if a["agent"] == "cursor"), None)
            assert cursor_agent is not None
            assert cursor_agent["bytes_removed"] > 0

        finally:
            disp_module.AGENT_RUNTIME_DIR = original_dir
            feedback.DB_PATH = original_db
            if original_handoff is None:
                os.environ.pop("HANDOFF_DIR", None)
            else:
                os.environ["HANDOFF_DIR"] = original_handoff


def test_live_claim_run_id_harvests_chat_id_from_dispatch_log(
    isolated_runtime_state, tmp_path: Path
):
    """Production claims stamp orchestrator run_id, not the agent chat folder — harvest the log."""
    _parent, agent_runtime, _handoff, _db_path = isolated_runtime_state

    chats_dir = agent_runtime / "cursor" / ".cursor" / "chats"
    chats_dir.mkdir(parents=True)
    chat_id = "prod-chat-abc12345"
    session = chats_dir / chat_id
    session.mkdir()
    (session / "data.json").write_text('{"resumed": true}')

    now = time.time()
    old_time = now - (40 * 86400)
    _set_tree_mtime(session, old_time)

    log_dir = tmp_path / "dispatch-logs"
    log_dir.mkdir()
    log_file = log_dir / "stranske__Orchestrator_2273.cursor.log"
    log_file.write_text(
        'agent output: {"chat_id": "' + chat_id + '", "status": "running"}\n',
        encoding="utf-8",
    )

    target = "stranske/Orchestrator#2273"
    assert claims.claim(target, "cursor", pid=os.getpid())
    prod_run_id = "stranske__Orchestrator_2273-cursor-1735512345678901234"
    assert claims.update_metadata(
        target,
        "cursor",
        run_id=prod_run_id,
        log=str(log_file),
    )

    harvested = _collect_active_agent_runtime_sessions(now)
    assert chat_id in harvested, "dispatch log must supply the chat id when meta.run_id does not"
    assert prod_run_id in harvested

    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert report["failed"] == 0
    assert (
        session.exists()
    ), "Resumed old chat tied to a live claim must survive lowered retention age"


def test_large_dispatch_log_harvests_startup_chat_id_at_log_head(
    isolated_runtime_state, tmp_path: Path
):
    """>2 MB dispatch logs carry startup chat_id/session lines only in the head slice."""
    _parent, agent_runtime, _handoff, _db_path = isolated_runtime_state

    chats_dir = agent_runtime / "cursor" / ".cursor" / "chats"
    chats_dir.mkdir(parents=True)
    chat_id = "startup-head-chat99"
    session = chats_dir / chat_id
    session.mkdir()
    (session / "data.json").write_text('{"resumed": true}')

    now = time.time()
    old_time = now - (40 * 86400)
    _set_tree_mtime(session, old_time)

    log_dir = tmp_path / "dispatch-logs"
    log_dir.mkdir()
    log_file = log_dir / "stranske__Orchestrator_2273.cursor.log"
    harvest_max_bytes = getattr(disp_module, "_DISPATCH_LOG_HARVEST_MAX_BYTES", 2_000_000)
    startup_line = f'agent output: {{"chat_id": "{chat_id}", "status": "running"}}\n'
    padding_size = harvest_max_bytes - len(startup_line.encode("utf-8")) + 50_000
    log_file.write_bytes(startup_line.encode("utf-8") + (b"x" * padding_size))

    target = "stranske/Orchestrator#2273"
    assert claims.claim(target, "cursor", pid=os.getpid())
    prod_run_id = "stranske__Orchestrator_2273-cursor-1735512345678901234"
    assert claims.update_metadata(
        target,
        "cursor",
        run_id=prod_run_id,
        log=str(log_file),
    )

    harvested = _collect_active_agent_runtime_sessions(now)
    assert chat_id in harvested, "dispatch log must supply the chat id when meta.run_id does not"
    assert prod_run_id in harvested

    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert report["failed"] == 0
    assert (
        session.exists()
    ), "Startup chat id in a >2 MB dispatch log head must survive retention prune"


def test_dispatch_log_head_tail_slice_keeps_line_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Head/tail harvest must not glue partial lines across the slice seam."""
    harvest_max = 140
    monkeypatch.setattr(disp_module, "_DISPATCH_LOG_HARVEST_MAX_BYTES", harvest_max)

    valid_chat_id = "valid-head-chat01"
    fabricated_id = "12345678abcd"
    line1 = (f'agent output: {{"chat_id": "{valid_chat_id}", "status": "running"}}\n').encode(
        "utf-8"
    )
    partial_at_head_end = b'noise {"chat_id": "12345678'
    tail_prefix = b'abcd"}\n'
    pad_len = harvest_max - len(line1) - len(partial_at_head_end)
    assert pad_len > 0
    head_region = line1 + (b"x" * pad_len) + partial_at_head_end
    assert len(head_region) == harvest_max

    middle_gap = b"y" * (harvest_max + 200)
    tail_region = tail_prefix + (b"z" * (harvest_max - len(tail_prefix)))
    log_file = tmp_path / "seam.log"
    log_file.write_bytes(head_region + middle_gap + tail_region)

    tokens = disp_module._resume_tokens_from_dispatch_log(log_file)
    assert valid_chat_id in tokens
    assert fabricated_id not in tokens


def test_a_resume_mark_protects_its_chat_only_as_long_as_the_retention(isolated_runtime_state):
    """Nothing deletes a mark, so on 2026-12-30 all 514 chats past the limit were kept for good (#2181)."""
    _parent, agent_runtime, _handoff, _db_path = isolated_runtime_state
    chats = agent_runtime / "cursor" / ".cursor" / "chats"
    now = time.time()
    for name, marked_days_ago in (
        ("old-mark-chat-1", 8),
        ("new-mark-chat-1", 1),
        ("no-time-chat-1", None),
    ):
        (chats / name).mkdir(parents=True)
        (chats / name / "data.json").write_text("{}")
        _set_tree_mtime(chats / name, now - 8 * 86400)
        feedback.record_resume_token(
            f"run-{name}", "cursor", "cursor_chat", name, cwd="/tmp/unrelated"
        )
        with feedback._conn() as conn:
            conn.execute(
                "UPDATE resume_tokens SET captured_ts=? WHERE token=?",
                (None if marked_days_ago is None else int(now - marked_days_ago * 86400), name),
            )
    report = prune_agent_runtime(now=now, retention_days=7)
    assert {p.name for p in chats.iterdir()} == {"new-mark-chat-1", "no-time-chat-1"}, report
    assert "2 entries kept" in format_agent_runtime_retention(report)


def test_without_dispatch_log_harvest_pre_fix_prunes_resumed_session(
    isolated_runtime_state, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Simulates origin/main before #2273: only orchestrator run_id is collected, so prune deletes the chat."""
    monkeypatch.setattr(
        disp_module,
        "_resume_tokens_from_dispatch_log",
        lambda _path: set(),
    )
    monkeypatch.setattr(
        disp_module,
        "_cursor_chats_for_live_claims",
        lambda *_args, **_kwargs: set(),
    )
    _parent, agent_runtime, _handoff, _db_path = isolated_runtime_state

    chats_dir = agent_runtime / "cursor" / ".cursor" / "chats"
    chats_dir.mkdir(parents=True)
    chat_id = "prod-chat-abc12345"
    session = chats_dir / chat_id
    session.mkdir()
    (session / "data.json").write_text('{"resumed": true}')

    now = time.time()
    _set_tree_mtime(session, now - (40 * 86400))

    log_dir = tmp_path / "dispatch-logs"
    log_dir.mkdir()
    log_file = log_dir / "stranske__Orchestrator_2273.cursor.log"
    log_file.write_text(
        'agent output: {"chat_id": "' + chat_id + '", "status": "running"}\n',
        encoding="utf-8",
    )

    target = "stranske/Orchestrator#2273"
    assert claims.claim(target, "cursor", pid=os.getpid())
    assert claims.update_metadata(
        target,
        "cursor",
        run_id="stranske__Orchestrator_2273-cursor-1735512345678901234",
        log=str(log_file),
    )

    harvested = _collect_active_agent_runtime_sessions(now)
    assert chat_id not in harvested

    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert report["failed"] == 0
    assert not session.exists(), "pre-fix path must prune the old resumed chat folder"


def test_session_of_a_live_run_is_kept(isolated_runtime_state):
    """Named test: old sessions tied to a live claim or Brain resume hint are kept."""
    _tmp_path, agent_runtime, _handoff, _db_path = isolated_runtime_state

    vibe_sessions = agent_runtime / "vibe" / ".vibe" / "logs" / "session"
    vibe_sessions.mkdir(parents=True)
    cursor_chats = agent_runtime / "cursor" / ".cursor" / "chats"
    cursor_chats.mkdir(parents=True)

    now = time.time()
    old_time = now - (40 * 86400)

    # 1. Old session protected by a live claim (held by current PID)
    claim_protected = vibe_sessions / "live_claim_session_001"
    claim_protected.mkdir()
    (claim_protected / "log.txt").write_text("active claim session")
    _set_tree_mtime(claim_protected, old_time)

    assert claims.claim("stranske/Orchestrator#1979", "vibe", pid=os.getpid())
    assert claims.update_metadata(
        "stranske/Orchestrator#1979",
        "vibe",
        run_id="live_claim_session_001",
    )

    # 2. Old session protected by a Brain resume hint in feedback.resume_tokens
    resume_protected = cursor_chats / "resume_chat_token_xyz"
    resume_protected.mkdir()
    (resume_protected / "messages.json").write_text('{"resumable": true}')
    _set_tree_mtime(resume_protected, old_time)

    feedback.record_resume_token(
        "run-resume-1",
        "cursor",
        "cursor_chat",
        "resume_chat_token_xyz",
        cwd="/tmp/unrelated-worktree",
    )

    # 3. Old session referenced only by a stale (dead-PID) claim must NOT be protected
    stale_claim_session = vibe_sessions / "stale_claim_session_999"
    stale_claim_session.mkdir()
    (stale_claim_session / "log.txt").write_text("stale claim session")
    _set_tree_mtime(stale_claim_session, old_time)

    stale_dir = claims._claims_dir() / claims._slug("stranske/Orchestrator#9999")
    stale_dir.mkdir(parents=True)
    (stale_dir / "meta").write_text(
        json.dumps(
            {
                "target": "stranske/Orchestrator#9999",
                "agent": "vibe",
                "pid": 2147480000,
                "ts": old_time,
                "run_id": "stale_claim_session_999",
            }
        )
    )

    # 4. Completely unprotected old session
    unprotected_old = cursor_chats / "unprotected_old_chat"
    unprotected_old.mkdir()
    (unprotected_old / "messages.json").write_text('{"expired": true}')
    _set_tree_mtime(unprotected_old, old_time)

    # Run retention with default active_sessions collection (None)
    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)

    assert report["failed"] == 0
    assert report["blind"] is None
    assert report["entries_protected"] == 2
    assert claim_protected.exists(), "Session protected by live claim must be kept"
    assert resume_protected.exists(), "Session protected by Brain resume_tokens must be kept"
    assert not stale_claim_session.exists(), "Stale claim must not protect expired session"
    assert not unprotected_old.exists(), "Unprotected expired session must be deleted"


def test_report_prints_zero_when_nothing_is_left_to_remove(isolated_runtime_state):
    """Named test: report prints zero when nothing is left to remove."""
    _tmp_path, agent_runtime, _handoff, _db_path = isolated_runtime_state

    chats_dir = agent_runtime / "cursor" / ".cursor" / "chats"
    chats_dir.mkdir(parents=True)

    now = time.time()
    recent_chat = chats_dir / "recent_chat"
    recent_chat.mkdir()
    (recent_chat / "data.json").write_text('{"recent": true}')
    _set_tree_mtime(recent_chat, now - (1 * 86400))

    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)

    assert report["bytes_removed"] == 0
    assert report["failed"] == 0
    assert report["bytes_found"] > 0
    assert report["bytes_removable"] == 0

    formatted = format_agent_runtime_retention(report)
    assert "0.0B removed" in formatted or "0 removed" in formatted.lower()


def test_nested_mtime_keeps_recently_updated_session(isolated_runtime_state):
    """An old session directory with a recently modified nested file must be kept."""
    _tmp_path, agent_runtime, _handoff, _db_path = isolated_runtime_state

    chats_dir = agent_runtime / "cursor" / ".cursor" / "chats"
    chats_dir.mkdir(parents=True)

    now = time.time()
    old_time = now - (45 * 86400)
    recent_time = now - (2 * 86400)

    active_nested = chats_dir / "old_dir_recent_child"
    (active_nested / "nested").mkdir(parents=True)
    nested_file = active_nested / "nested" / "messages.json"
    nested_file.write_text('{"updated": true}')
    _set_tree_mtime(active_nested, old_time)
    # Only the deeply nested file was touched recently; top-level dir stays 45d old
    os.utime(nested_file, (recent_time, recent_time))
    os.utime(active_nested, (old_time, old_time))

    fully_old = chats_dir / "fully_old_session"
    (fully_old / "nested").mkdir(parents=True)
    (fully_old / "nested" / "messages.json").write_text('{"stale": true}')
    _set_tree_mtime(fully_old, old_time)

    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)

    assert report["failed"] == 0
    assert active_nested.exists(), "Session with recent nested file must be kept"
    assert not fully_old.exists(), "Session whose entire tree is expired must be deleted"


def test_regular_file_history_entries_pruned_and_protected(isolated_runtime_state):
    """Top-level regular files in allowlisted history folders are pruned with unlink()."""
    _tmp_path, agent_runtime, _handoff, _db_path = isolated_runtime_state

    conv_dir = agent_runtime / "gemini" / ".gemini" / "antigravity-cli" / "conversations"
    log_dir = agent_runtime / "gemini" / ".gemini" / "antigravity-cli" / "log"
    conv_dir.mkdir(parents=True)
    log_dir.mkdir(parents=True)

    now = time.time()
    old_time = now - (40 * 86400)
    recent_time = now - (1 * 86400)

    old_conv = conv_dir / "old-conv-111.pb"
    old_conv.write_bytes(b"expired conversation payload")
    os.utime(old_conv, (old_time, old_time))

    recent_conv = conv_dir / "recent-conv-222.pb"
    recent_conv.write_bytes(b"recent conversation payload")
    os.utime(recent_conv, (recent_time, recent_time))

    protected_conv = conv_dir / "active-conv-333.pb"
    protected_conv.write_bytes(b"active conversation payload")
    os.utime(protected_conv, (old_time, old_time))

    old_log = log_dir / "old-run.log"
    old_log.write_text("old log content")
    os.utime(old_log, (old_time, old_time))

    report = prune_agent_runtime(
        retention_days=30.0,
        now=now,
        dry_run=False,
        active_sessions={"active-conv-333"},
    )

    assert report["failed"] == 0
    assert not old_conv.exists(), "Expired regular conversation file must be unlinked"
    assert not old_log.exists(), "Expired regular log file must be unlinked"
    assert recent_conv.exists(), "Recent regular file must be kept"
    assert protected_conv.exists(), "Protected regular file must be kept"
    assert report["bytes_removed"] == len(b"expired conversation payload") + len("old log content")


def test_gemini_brain_entries_expire_with_their_conversations(isolated_runtime_state):
    """brain/<conversation-id>/ expires at its conversation's age; a live run's entry is kept."""
    _tmp_path, agent_runtime, _handoff, _db_path = isolated_runtime_state
    base = agent_runtime / "gemini" / ".gemini" / "antigravity-cli"
    now = time.time()
    entries = {}
    for name, age_days in (("old-aaa", 8), ("recent-bbb", 2), ("live-ccc", 8)):
        brain = base / "brain" / name
        brain.mkdir(parents=True)
        (brain / "task.md").write_text(f"plan {name}")
        _set_tree_mtime(brain, now - age_days * 86400)
        entries[name] = brain

    assert AGENT_RUNTIME_RETENTION_DAYS_DEFAULT == 7.0
    report = prune_agent_runtime(now=now, dry_run=False, active_sessions={"live-ccc"})

    assert report["failed"] == 0
    assert not entries["old-aaa"].exists(), "an 8-day-old brain entry goes under the 7-day default"
    assert entries["recent-bbb"].exists(), "a 2-day-old brain entry must stay"
    assert entries["live-ccc"].exists(), "a live run's brain entry must stay at any age"
    assert report["bytes_removed"] == len("plan old-aaa")


def test_a_live_gemini_run_cannot_reach_the_retention_age():
    """Gemini entries carry no claim id, so age is the only guard: a run's lifetime must stay under it."""
    assert disp_module.DEFAULT_GEMINI_OFFLOAD_TIMEOUT < AGENT_RUNTIME_RETENTION_DAYS_DEFAULT * 86400
    assert disp_module.DEFAULT_OFFLOAD_TIMEOUT < AGENT_RUNTIME_RETENTION_DAYS_DEFAULT * 86400


def test_symlinks_outside_agent_runtime_are_rejected(isolated_runtime_state):
    """Symlinks at agent_dir, folder, or entry pointing outside AGENT_RUNTIME_DIR are skipped."""
    tmp_path, agent_runtime, _handoff, _db_path = isolated_runtime_state

    now = time.time()
    old_time = now - (50 * 86400)

    # External targets outside AGENT_RUNTIME_DIR
    outside = tmp_path / "outside"
    outside_entry_dir = outside / "secret_dir"
    outside_entry_dir.mkdir(parents=True)
    (outside_entry_dir / "keep.txt").write_text("do not delete")
    _set_tree_mtime(outside_entry_dir, old_time)

    outside_file = outside / "secret_file.txt"
    outside_file.write_text("do not unlink")
    os.utime(outside_file, (old_time, old_time))

    outside_folder = outside / "external_chats"
    (outside_folder / "ext_chat").mkdir(parents=True)
    (outside_folder / "ext_chat" / "m.json").write_text("{}")
    _set_tree_mtime(outside_folder, old_time)

    outside_agent = outside / "external_vibe"
    (outside_agent / ".vibe" / "logs" / "session" / "ext_session").mkdir(parents=True)
    (outside_agent / ".vibe" / "logs" / "session" / "ext_session" / "log.txt").write_text("keep")
    _set_tree_mtime(outside_agent, old_time)

    # 1. Symlinked agent_dir: vibe -> outside_agent
    (agent_runtime / "vibe").symlink_to(outside_agent)

    # 2. Symlinked folder: cursor/.cursor/projects -> outside_folder
    cursor_home = agent_runtime / "cursor" / ".cursor"
    chats_dir = cursor_home / "chats"
    chats_dir.mkdir(parents=True)
    (cursor_home / "projects").symlink_to(outside_folder)

    # 3. Symlinked entries + broken symlink inside real chats_dir
    link_dir = chats_dir / "link_to_outside_dir"
    link_dir.symlink_to(outside_entry_dir)
    link_file = chats_dir / "link_to_outside_file"
    link_file.symlink_to(outside_file)
    broken_link = chats_dir / "broken_symlink"
    broken_link.symlink_to(outside / "does_not_exist")

    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)

    assert report["failed"] == 0
    assert report["bytes_removed"] == 0
    assert outside_entry_dir.exists() and (outside_entry_dir / "keep.txt").exists()
    assert outside_file.exists()
    assert (outside_folder / "ext_chat").exists()
    assert (outside_agent / ".vibe" / "logs" / "session" / "ext_session").exists()
    assert link_dir.is_symlink()
    assert link_file.is_symlink()
    assert broken_link.is_symlink()


def test_stat_oserror_is_guarded(isolated_runtime_state, monkeypatch: pytest.MonkeyPatch):
    """OSError from lstat() on an entry or descendant is guarded without crashing."""
    _tmp_path, agent_runtime, _handoff, _db_path = isolated_runtime_state

    chats_dir = agent_runtime / "cursor" / ".cursor" / "chats"
    chats_dir.mkdir(parents=True)
    now = time.time()
    old_time = now - (40 * 86400)

    flaky_chat = chats_dir / "flaky_chat"
    flaky_chat.mkdir()
    flaky_file = flaky_chat / "data.json"
    flaky_file.write_text('{"x": 1}')
    _set_tree_mtime(flaky_chat, old_time)

    orig_os_lstat = os.lstat

    def flaky_lstat(path, *args, **kwargs):
        if str(path) == str(flaky_file):
            raise PermissionError("simulated lstat failure")
        return orig_os_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", flaky_lstat)

    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=True)
    assert report["failed"] == 0
    assert report["blind"] is None
    assert flaky_chat.exists()


def test_agent_runtime_retention_env_override_and_disable(
    isolated_runtime_state, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """ORCH_AGENT_RUNTIME_RETENTION_DAYS parses overrides, kill-switch values, and wires main()."""
    _tmp_path, agent_runtime, _handoff, _db_path = isolated_runtime_state

    assert agent_runtime_retention_days({}) == AGENT_RUNTIME_RETENTION_DAYS_DEFAULT
    assert agent_runtime_retention_days({AGENT_RUNTIME_RETENTION_ENV: "7"}) == 7.0
    assert agent_runtime_retention_days({AGENT_RUNTIME_RETENTION_ENV: "0"}) is None
    assert agent_runtime_retention_days({AGENT_RUNTIME_RETENTION_ENV: "off"}) is None
    assert agent_runtime_retention_days({AGENT_RUNTIME_RETENTION_ENV: "none"}) is None
    assert agent_runtime_retention_days({AGENT_RUNTIME_RETENTION_ENV: "false"}) is None
    assert agent_runtime_retention_days({AGENT_RUNTIME_RETENTION_ENV: "-5"}) is None
    assert (
        agent_runtime_retention_days({AGENT_RUNTIME_RETENTION_ENV: "nan"})
        == AGENT_RUNTIME_RETENTION_DAYS_DEFAULT
    )
    assert (
        agent_runtime_retention_days({AGENT_RUNTIME_RETENTION_ENV: "inf"})
        == AGENT_RUNTIME_RETENTION_DAYS_DEFAULT
    )
    assert (
        agent_runtime_retention_days({AGENT_RUNTIME_RETENTION_ENV: "bogus"})
        == AGENT_RUNTIME_RETENTION_DAYS_DEFAULT
    )

    # Create a 10-day-old session (removed under the 7d default; the 5d override below removes it too)
    chats_dir = agent_runtime / "cursor" / ".cursor" / "chats"
    chats_dir.mkdir(parents=True)
    ten_day_chat = chats_dir / "ten_day_chat"
    ten_day_chat.mkdir()
    (ten_day_chat / "data.json").write_text('{"age": 10}')
    _set_tree_mtime(ten_day_chat, time.time() - (10 * 86400))

    # Disabled via env -> blind report, nothing deleted
    monkeypatch.setenv(AGENT_RUNTIME_RETENTION_ENV, "off")
    rc = disp_module.main(["prune-agent-runtime", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["blind"] is not None
    assert ten_day_chat.exists()

    # Overridden to 5 days via env -> 10-day-old session is pruned
    monkeypatch.setenv(AGENT_RUNTIME_RETENTION_ENV, "5")
    rc = disp_module.main(["prune-agent-runtime", "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["retention_days"] == 5.0
    assert out["bytes_removed"] > 0
    assert not ten_day_chat.exists()


def test_prune_replay_trial_holds_the_lock_while_deleting(isolated_replay_state, monkeypatch):
    """prune_replay_trial keeps the repo lock exclusive through unseal and delete."""
    _tmp_path, _data_dir, venvs_dir = isolated_replay_state

    now = time.time()
    old_time = now - (45 * 86400)
    expired = _make_fake_venv(venvs_dir, "owner/old", mtime=old_time, sealed=True)
    lock_path = replay_trial.repo_lock_path("owner/old")
    lock_path.write_text("")

    real_unseal = replay_trial.unseal
    real_rmtree = shutil.rmtree

    def expect_env_lock_refused(venv_dir: Path) -> None:
        env_lock = replay_trial._venv_lock_path(venv_dir)
        assert env_lock == lock_path
        with env_lock.open("a") as fh:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def unseal_while_env_lock_must_be_held(path: Path) -> None:
        expect_env_lock_refused(path)
        real_unseal(path)

    def delete_while_env_lock_must_be_held(path, *args, **kwargs):
        expect_env_lock_refused(Path(path))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(replay_trial, "unseal", unseal_while_env_lock_must_be_held)
    monkeypatch.setattr(shutil, "rmtree", delete_while_env_lock_must_be_held)

    report = replay_trial.prune_replay_trial(retention_days=30.0, now=now, dry_run=False)

    assert report["venvs_removed"] == 1
    assert not expired.exists()
    assert lock_path.exists(), "lock file stays on disk after prune releases the flock"


def test_prune_replay_trial_leaves_repo_lock_file_for_fresh_rebuild(
    isolated_replay_state, monkeypatch: pytest.MonkeyPatch
):
    """After prune removes a venv, the repo_lock file stays so a waiter rebuilds under that lock."""
    _tmp_path, _data_dir, venvs_dir = isolated_replay_state

    now = time.time()
    old_time = now - (45 * 86400)
    repo = "owner/rebuilt"
    expired = _make_fake_venv(venvs_dir, repo, mtime=old_time, sealed=True)
    lock_path = replay_trial.repo_lock_path(repo)
    lock_path.write_text("")

    report = replay_trial.prune_replay_trial(retention_days=30.0, now=now, dry_run=False)
    assert report["venvs_removed"] == 1
    assert not expired.exists()
    assert lock_path.exists()

    rebuilt: list[str] = []

    def fake_venv(repo_name: str) -> Path:
        rebuilt.append(repo_name)
        v = venvs_dir / replay_trial.slug(repo_name)
        (v / "bin").mkdir(parents=True, exist_ok=True)
        (v / "bin" / "python").write_text("#!/bin/sh\n")
        (v / ".replay-ready").write_text("pytest\n")
        return v

    monkeypatch.setattr(replay_trial, "_venv", fake_venv)
    with replay_trial.repo_lock(repo):
        replay_trial._venv(repo)
    assert rebuilt == [repo]


def test_prune_replay_trial_dry_run_does_not_unseal_or_delete(
    isolated_replay_state, monkeypatch: pytest.MonkeyPatch
):
    """dry_run reports removable venvs but must not unseal or remove anything on disk."""
    _tmp_path, _data_dir, venvs_dir = isolated_replay_state

    now = time.time()
    old_time = now - (45 * 86400)
    expired = _make_fake_venv(venvs_dir, "owner/dry-run", mtime=old_time, sealed=True)
    lock_path = replay_trial.repo_lock_path("owner/dry-run")
    assert not lock_path.exists()
    unseal_calls: list[Path] = []
    rm_calls: list[Path] = []
    append_lock_opens: list[Path] = []
    real_path_open = Path.open

    def track_path_open(self: Path, mode: str = "r", *args, **kwargs):
        if mode == "a" and self.name.endswith(".lock"):
            append_lock_opens.append(self)
        return real_path_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(replay_trial, "unseal", lambda p: unseal_calls.append(p))
    monkeypatch.setattr(
        shutil,
        "rmtree",
        lambda path, *args, **kwargs: rm_calls.append(Path(path)),
    )
    monkeypatch.setattr(Path, "open", track_path_open)

    report = replay_trial.prune_replay_trial(retention_days=30.0, now=now, dry_run=True)

    assert report["dry_run"] is True
    assert report["venvs_removable"] == 1
    assert report["venvs_removed"] == 0
    assert report["bytes_removable"] > 0
    assert report["bytes_removed"] == 0
    assert expired.exists()
    assert not lock_path.exists(), "dry_run must not create the repo lock file"
    assert unseal_calls == []
    assert rm_calls == []
    assert append_lock_opens == [], "dry_run must not open repo lock for the delete flock path"


def test_prune_replay_trial_unseals_expired_and_protects_active_or_referenced(
    isolated_replay_state,
):
    """prune_replay_trial unseals expired finished venvs and protects locked/referenced/active ones."""
    tmp_path, data_dir, venvs_dir = isolated_replay_state

    now = time.time()
    old_time = now - (45 * 86400)
    recent_time = now - (2 * 86400)

    # 1. Expired, sealed, unreferenced venv -> MUST be unsealed and removed
    expired_sealed = _make_fake_venv(
        venvs_dir, "owner/expired-sealed", mtime=old_time - 100, sealed=True
    )

    # 2. Expired venv protected by active flock via repo_lock
    locked_venv = _make_fake_venv(venvs_dir, "owner/locked", mtime=old_time - 200, sealed=True)

    # 3. Expired venv referenced by usable.json (current candidates)
    cand_venv = _make_fake_venv(venvs_dir, "owner/in-cands", mtime=old_time - 300, sealed=True)
    (data_dir / "usable.json").write_text(
        json.dumps([{"repo": "owner/in-cands", "issue": 1}]), encoding="utf-8"
    )

    # 4. Expired venv referenced by stored evidence row (`venv_id`) in stall-arms.jsonl
    evid_venv = _make_fake_venv(venvs_dir, "owner/evidenced", mtime=old_time - 400, sealed=True)
    evid_vid = replay_trial.venv_id(evid_venv)
    assert evid_vid is not None
    assert evid_vid != replay_trial.venv_id(expired_sealed)
    (data_dir / "stall-arms.jsonl").write_text(
        json.dumps({"key": "owner/evidenced#7", "venv": evid_vid}) + "\n", encoding="utf-8"
    )

    # 5. Expired venv with an unfinished trial checkout in runs/
    unfinished_venv = _make_fake_venv(
        venvs_dir, "owner/unfinished", mtime=old_time - 500, sealed=True
    )
    unfinished_tree = data_dir / "runs" / "owner__unfinished#12" / "control-base"
    unfinished_tree.mkdir(parents=True)
    _set_tree_mtime(data_dir / "runs" / "owner__unfinished#12", old_time - 500)

    # 6. Old venv dir whose nested file was modified recently (nested max mtime)
    recent_nested = _make_fake_venv(
        venvs_dir, "owner/recent-nested", mtime=old_time - 600, sealed=False
    )
    nested_pkg = recent_nested / "lib" / "python3.13" / "site-packages" / "pkg.py"
    os.utime(nested_pkg, (recent_time, recent_time))
    os.utime(recent_nested, (old_time - 600, old_time - 600))

    # 7. Symlinked venv pointing outside VENVS -> must be skipped, target untouched
    outside_venv = _make_fake_venv(tmp_path / "outside-venvs", "owner/ext", mtime=old_time - 700)
    (venvs_dir / "owner__symlinked").symlink_to(outside_venv)

    try:
        with replay_trial.repo_lock("owner/locked"):
            report = replay_trial.prune_replay_trial(retention_days=30.0, now=now, dry_run=False)
    finally:
        # Unseal kept venvs so pytest tmp_path cleanup can remove them cleanly
        for kept in (locked_venv, cand_venv, evid_venv, unfinished_venv):
            if kept.exists():
                replay_trial.unseal(kept)

    assert report["failed"] == 0
    assert report["blind"] is None
    assert report["venvs_removed"] == 1
    assert report["venvs_protected"] == 4
    assert report["bytes_removed"] > 0
    assert not expired_sealed.exists(), "Expired sealed venv must be unsealed and removed"
    assert locked_venv.exists(), "Flocked venv must be kept"
    assert cand_venv.exists(), "Venv referenced by usable.json must be kept"
    assert evid_venv.exists(), "Venv referenced by stored rows venv_id must be kept"
    assert unfinished_venv.exists(), "Venv with unfinished run directory must be kept"
    assert recent_nested.exists(), "Venv with recent nested mtime must be kept"
    assert outside_venv.exists(), "External symlink target must not be removed"


def test_replay_trial_retention_env_override_and_disable(
    isolated_replay_state, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    """ORCH_REPLAY_TRIAL_RETENTION_DAYS parses overrides, kill-switch values, and wires main()."""
    _tmp_path, _data_dir, venvs_dir = isolated_replay_state
    env_key = replay_trial.REPLAY_TRIAL_RETENTION_ENV
    default_days = replay_trial.REPLAY_TRIAL_RETENTION_DAYS_DEFAULT

    assert replay_trial.replay_trial_retention_days({}) == default_days
    assert replay_trial.replay_trial_retention_days({env_key: "14"}) == 14.0
    assert replay_trial.replay_trial_retention_days({env_key: "0"}) is None
    assert replay_trial.replay_trial_retention_days({env_key: "off"}) is None
    assert replay_trial.replay_trial_retention_days({env_key: "none"}) is None
    assert replay_trial.replay_trial_retention_days({env_key: "false"}) is None
    assert replay_trial.replay_trial_retention_days({env_key: "nan"}) == default_days
    assert replay_trial.replay_trial_retention_days({env_key: "inf"}) == default_days
    assert replay_trial.replay_trial_retention_days({env_key: "bad"}) == default_days

    ten_day_venv = _make_fake_venv(
        venvs_dir, "owner/ten-day", mtime=time.time() - (10 * 86400), sealed=True
    )

    try:
        # Disabled -> blind report, venv preserved
        monkeypatch.setenv(env_key, "off")
        rc = replay_trial.main(["prune", "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["blind"] is not None
        assert ten_day_venv.exists()

        # Override to 5 days -> 10-day-old sealed venv removed
        monkeypatch.setenv(env_key, "5")
        rc = replay_trial.main(["prune", "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        assert out["retention_days"] == 5.0
        assert out["venvs_removed"] == 1
        assert not ten_day_venv.exists()
    finally:
        if ten_day_venv.exists():
            replay_trial.unseal(ten_day_venv)


def test_held_claim_unreadable_or_unstamped_meta_fails_closed(isolated_runtime_state):
    """Unstamped or unreadable meta on a held claim must fail closed so prune deletes nothing."""
    _parent, agent_runtime, _handoff, _db_path = isolated_runtime_state

    chats_dir = agent_runtime / "cursor" / ".cursor" / "chats"
    chats_dir.mkdir(parents=True)
    old_chat = chats_dir / "old_unprotected_chat"
    old_chat.mkdir()
    (old_chat / "data.json").write_text('{"old": true}')

    now = time.time()
    _set_tree_mtime(old_chat, now - (40 * 86400))

    claim_dir = claims._claims_dir() / claims._slug("stranske/Orchestrator#2273-unstamped")
    claim_dir.mkdir(parents=True)
    os.utime(claim_dir, (now, now))

    # 1. Unstamped held claim (no meta file yet, dir mtime within TTL)
    with pytest.raises(RuntimeError, match="held claim meta unreadable"):
        _collect_active_agent_runtime_sessions(now)
    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert report["blind"] is not None
    assert "held claim meta unreadable" in report["blind"]
    assert report["bytes_removed"] == 0
    assert old_chat.exists()

    # 2. Corrupt JSON meta on a held claim
    (claim_dir / "meta").write_text("{corrupt json", encoding="utf-8")
    os.utime(claim_dir, (now, now))
    with pytest.raises(RuntimeError, match="held claim meta unreadable"):
        _collect_active_agent_runtime_sessions(now)
    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert report["blind"] is not None
    assert "held claim meta unreadable" in report["blind"]
    assert report["bytes_removed"] == 0
    assert old_chat.exists()

    # 3. Non-dict JSON meta on a held claim
    (claim_dir / "meta").write_text('["not-a-dict"]', encoding="utf-8")
    os.utime(claim_dir, (now, now))
    with pytest.raises(RuntimeError, match="held claim meta unreadable"):
        _collect_active_agent_runtime_sessions(now)
    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert report["blind"] is not None
    assert "held claim meta unreadable" in report["blind"]
    assert report["bytes_removed"] == 0
    assert old_chat.exists()


def test_unreadable_dispatch_log_fails_closed(
    isolated_runtime_state, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """If a live claim's dispatch log raises OSError on stat/read, prune must fail closed."""
    _parent, agent_runtime, _handoff, _db_path = isolated_runtime_state

    chats_dir = agent_runtime / "cursor" / ".cursor" / "chats"
    chats_dir.mkdir(parents=True)
    old_chat = chats_dir / "old_chat_when_log_unreadable"
    old_chat.mkdir()
    (old_chat / "data.json").write_text('{"old": true}')

    now = time.time()
    _set_tree_mtime(old_chat, now - (40 * 86400))

    log_dir = tmp_path / "dispatch-logs"
    log_dir.mkdir()
    missing_log = log_dir / "stranske__Orchestrator_2273.cursor.log"

    target = "stranske/Orchestrator#2273-unreadable-log"
    assert claims.claim(target, "cursor", pid=os.getpid())
    assert claims.update_metadata(
        target,
        "cursor",
        run_id="stranske__Orchestrator_2273-cursor-1735512345678901234",
        log=str(missing_log),
    )

    # 1. stat() OSError (missing dispatch log)
    with pytest.raises(RuntimeError, match="dispatch log unreadable"):
        _collect_active_agent_runtime_sessions(now)
    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert report["blind"] is not None
    assert "dispatch log unreadable" in report["blind"]
    assert report["bytes_removed"] == 0
    assert old_chat.exists()

    # 2. open()/read() OSError (unreadable existing dispatch log)
    missing_log.write_text('{"chat_id": "prod-chat-abc12345"}\n', encoding="utf-8")
    real_path_open = Path.open

    def fail_open(self: Path, *args, **kwargs):
        if self == missing_log:
            raise PermissionError("simulated unreadable dispatch log")
        return real_path_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_open)

    with pytest.raises(RuntimeError, match="dispatch log unreadable"):
        _collect_active_agent_runtime_sessions(now)
    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert report["blind"] is not None
    assert "dispatch log unreadable" in report["blind"]
    assert report["bytes_removed"] == 0
    assert old_chat.exists()


def test_live_vibe_claim_protects_matching_worktree_session(isolated_runtime_state, tmp_path: Path):
    """Live Vibe claims protect sessions whose meta.json working_directory matches claim worktree."""
    _parent, agent_runtime, _handoff, _db_path = isolated_runtime_state

    vibe_sessions = agent_runtime / "vibe" / ".vibe" / "logs" / "session"
    vibe_sessions.mkdir(parents=True)

    live_wt = tmp_path / "worktree-live"
    live_wt.mkdir()
    other_wt = tmp_path / "worktree-other"
    other_wt.mkdir()

    now = time.time()
    old_time = now - (40 * 86400)

    # 1. Old Vibe session matching live claim's worktree -> must be protected
    live_session = vibe_sessions / "session_20261119_100000_live0001"
    live_session.mkdir()
    (live_session / "meta.json").write_text(
        json.dumps({"environment": {"working_directory": str(live_wt.resolve())}}),
        encoding="utf-8",
    )
    _set_tree_mtime(live_session, old_time)

    # 2. Old Vibe session for an unrelated worktree -> must be pruned
    other_session = vibe_sessions / "session_20261119_100000_other002"
    other_session.mkdir()
    (other_session / "meta.json").write_text(
        json.dumps({"environment": {"working_directory": str(other_wt.resolve())}}),
        encoding="utf-8",
    )
    _set_tree_mtime(other_session, old_time)

    # 3. Old Vibe session with malformed meta.json -> ownership cannot be verified, so protect
    # while a live Vibe claim relies on worktree matching
    bad_meta_session = vibe_sessions / "session_20261119_100000_bad00003"
    bad_meta_session.mkdir()
    (bad_meta_session / "meta.json").write_text("{malformed", encoding="utf-8")
    _set_tree_mtime(bad_meta_session, old_time)

    # 4. Symlinked Vibe session pointing outside AGENT_RUNTIME_DIR -> skipped safely
    outside_session = tmp_path / "outside-vibe-session"
    outside_session.mkdir()
    (outside_session / "meta.json").write_text(
        json.dumps({"environment": {"working_directory": str(live_wt.resolve())}}),
        encoding="utf-8",
    )
    _set_tree_mtime(outside_session, old_time)
    symlink_session = vibe_sessions / "session_20261119_100000_link0004"
    symlink_session.symlink_to(outside_session)

    log_dir = tmp_path / "dispatch-logs"
    log_dir.mkdir()
    log_file = log_dir / "stranske__Orchestrator_2273.vibe.log"
    log_file.write_text("vibe running without session id in log\n", encoding="utf-8")

    target = "stranske/Orchestrator#2273-vibe"
    assert claims.claim(target, "vibe", pid=os.getpid())
    assert claims.update_metadata(
        target,
        "vibe",
        run_id="stranske__Orchestrator_2273-vibe-1735512345678901234",
        log=str(log_file),
        worktree=str(live_wt),
    )

    harvested = _collect_active_agent_runtime_sessions(now)
    assert live_session.name in harvested
    assert bad_meta_session.name in harvested
    assert other_session.name not in harvested
    assert symlink_session.name not in harvested

    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert report["failed"] == 0
    assert report["blind"] is None
    assert live_session.exists(), "Live Vibe session matching claim worktree must survive pruning"
    assert not other_session.exists(), "Unrelated expired Vibe session must be pruned"
    assert (
        bad_meta_session.exists()
    ), "Vibe session with unverifiable metadata must survive while a live Vibe claim is held"
    assert outside_session.exists() and symlink_session.is_symlink()

    # Once the live Vibe claim ends, expired sessions with malformed metadata can be pruned.
    claims.release(target, "vibe")
    after_release = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert after_release["failed"] == 0
    assert after_release["blind"] is None
    assert not bad_meta_session.exists(), "Malformed expired Vibe session prunes once claim ends"


def test_live_vibe_claim_protects_missing_unreadable_and_malformed_metadata(
    isolated_runtime_state, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Issue #2399: while a live Vibe claim relies on meta.json, unverifiable sessions survive."""
    _parent, agent_runtime, _handoff, _db_path = isolated_runtime_state

    vibe_sessions = agent_runtime / "vibe" / ".vibe" / "logs" / "session"
    vibe_sessions.mkdir(parents=True)

    live_wt = tmp_path / "worktree-live"
    live_wt.mkdir()
    other_wt = tmp_path / "worktree-other"
    other_wt.mkdir()

    now = time.time()
    old_time = now - (40 * 86400)

    # 1. Missing meta.json
    missing_meta = vibe_sessions / "session_20261119_100000_missing01"
    missing_meta.mkdir()
    (missing_meta / "messages.jsonl").write_text('{"role": "user"}\n', encoding="utf-8")
    _set_tree_mtime(missing_meta, old_time)

    # 2. Unreadable meta.json (OSError on read)
    unreadable_meta = vibe_sessions / "session_20261119_100000_unread02"
    unreadable_meta.mkdir()
    unreadable_meta_file = unreadable_meta / "meta.json"
    unreadable_meta_file.write_text(
        json.dumps({"environment": {"working_directory": str(live_wt.resolve())}}),
        encoding="utf-8",
    )
    _set_tree_mtime(unreadable_meta, old_time)

    # 3. Malformed JSON meta.json
    malformed_meta = vibe_sessions / "session_20261119_100000_badjson03"
    malformed_meta.mkdir()
    (malformed_meta / "meta.json").write_text("{truncated", encoding="utf-8")
    _set_tree_mtime(malformed_meta, old_time)

    # 4. Valid JSON missing working_directory
    no_wd_meta = vibe_sessions / "session_20261119_100000_nowd0004"
    no_wd_meta.mkdir()
    (no_wd_meta / "meta.json").write_text(json.dumps({"environment": {}}), encoding="utf-8")
    _set_tree_mtime(no_wd_meta, old_time)

    # 5. Symlinked meta.json pointing outside AGENT_RUNTIME_DIR
    outside_meta = tmp_path / "outside-vibe-meta.json"
    outside_meta.write_text(
        json.dumps({"environment": {"working_directory": str(other_wt.resolve())}}),
        encoding="utf-8",
    )
    symlink_meta = vibe_sessions / "session_20261119_100000_symmeta05"
    symlink_meta.mkdir()
    (symlink_meta / "meta.json").symlink_to(outside_meta)
    _set_tree_mtime(symlink_meta, old_time)

    # 6. Verified unrelated session -> must still be pruned
    other_session = vibe_sessions / "session_20261119_100000_other006"
    other_session.mkdir()
    (other_session / "meta.json").write_text(
        json.dumps({"environment": {"working_directory": str(other_wt.resolve())}}),
        encoding="utf-8",
    )
    _set_tree_mtime(other_session, old_time)

    log_dir = tmp_path / "dispatch-logs"
    log_dir.mkdir()
    log_file = log_dir / "stranske__Orchestrator_2399.vibe.log"
    log_file.write_text("vibe running\n", encoding="utf-8")

    target = "stranske/Orchestrator#2399-vibe-unverifiable"
    assert claims.claim(target, "vibe", pid=os.getpid())
    assert claims.update_metadata(
        target,
        "vibe",
        run_id="stranske__Orchestrator_2399-vibe-1735512345678901234",
        log=str(log_file),
        worktree=str(live_wt),
    )

    real_read_text = Path.read_text

    def fail_unreadable(self: Path, *args, **kwargs):
        if self == unreadable_meta_file:
            raise PermissionError("simulated unreadable vibe meta.json")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail_unreadable)

    report = prune_agent_runtime(retention_days=30.0, now=now, dry_run=False)
    assert report["failed"] == 0
    assert report["blind"] is None
    assert missing_meta.exists(), "Session missing meta.json must survive live Vibe claim"
    assert (
        unreadable_meta.exists()
    ), "Session with unreadable meta.json must survive live Vibe claim"
    assert malformed_meta.exists(), "Session with malformed meta.json must survive live Vibe claim"
    assert no_wd_meta.exists(), "Session missing working_directory must survive live Vibe claim"
    assert (
        symlink_meta.exists()
    ), "Session with unsafe meta.json symlink must survive live Vibe claim"
    assert not other_session.exists(), "Verified unrelated Vibe session must still be pruned"


def test_live_cursor_claim_protects_open_chat_before_terminal_json(
    isolated_runtime_state, tmp_path: Path
):
    """Issue #2399: local Cursor runs use terminal JSON, so no chat ID is in the log mid-run."""
    import adapters

    _parent, agent_runtime, _handoff, _db_path = isolated_runtime_state

    # Confirm local Cursor dispatch still uses terminal JSON output.
    local_argv = adapters.build_command("cursor", "Implement fix.", transport="local")
    assert local_argv[local_argv.index("--output-format") + 1] == "json"

    live_wt = tmp_path / "worktree-cursor-live"
    live_wt.mkdir()
    other_wt = tmp_path / "worktree-cursor-other"
    other_wt.mkdir()

    now = time.time()
    old_time = now - (40 * 86400)

    # Primary CURSOR_CONFIG_DIR nested layout: config/chats/<workspace>/<chat>/
    cfg_chats = agent_runtime / "cursor" / disp_module.CURSOR_CHAT_HISTORY_REL
    live_chat = cfg_chats / "ws-live" / "chat-live-001"
    live_chat.mkdir(parents=True)
    (live_chat / "meta.json").write_text(
        json.dumps({"cwd": str(live_wt.resolve()), "updatedAtMs": 1_000_000}),
        encoding="utf-8",
    )
    (live_chat / "store.db").write_bytes(b"sqlite")
    _set_tree_mtime(live_chat, old_time)

    # Chat without meta.json (only store.db) -> ownership unverifiable while Cursor claim is live
    no_meta_chat = cfg_chats / "ws-unknown" / "chat-nometa-002"
    no_meta_chat.mkdir(parents=True)
    (no_meta_chat / "store.db").write_bytes(b"sqlite")
    _set_tree_mtime(no_meta_chat, old_time)

    # Chat with malformed meta.json -> ownership unverifiable while Cursor claim is live
    bad_meta_chat = cfg_chats / "ws-bad" / "chat-badmeta-004"
    bad_meta_chat.mkdir(parents=True)
    (bad_meta_chat / "meta.json").write_text("{corrupt", encoding="utf-8")
    _set_tree_mtime(bad_meta_chat, old_time)

    # Unrelated expired chat whose meta.json cleanly proves another worktree -> must be pruned
    other_chat = cfg_chats / "ws-other" / "chat-other-003"
    other_chat.mkdir(parents=True)
    (other_chat / "meta.json").write_text(
        json.dumps({"cwd": str(other_wt.resolve()), "updatedAtMs": 1_000_000}),
        encoding="utf-8",
    )
    (other_chat / "store.db").write_bytes(b"sqlite")
    _set_tree_mtime(other_chat, old_time)

    # Legacy .cursor/chats layouts (flat without meta, flat with other cwd, nested with live/other cwd)
    legacy_chats = agent_runtime / "cursor" / ".cursor" / "chats"
    legacy_no_meta = legacy_chats / "legacy-open-chat"
    legacy_no_meta.mkdir(parents=True)
    (legacy_no_meta / "data.json").write_text('{"open": true}', encoding="utf-8")
    _set_tree_mtime(legacy_no_meta, old_time)

    legacy_other = legacy_chats / "legacy-other-chat"
    legacy_other.mkdir(parents=True)
    (legacy_other / "meta.json").write_text(
        json.dumps({"cwd": str(other_wt.resolve())}), encoding="utf-8"
    )
    _set_tree_mtime(legacy_other, old_time)

    legacy_nested_live = legacy_chats / "ws-hash-live" / "chat-nested-live"
    legacy_nested_live.mkdir(parents=True)
    (legacy_nested_live / "meta.json").write_text(
        json.dumps({"cwd": str(live_wt.resolve())}), encoding="utf-8"
    )
    _set_tree_mtime(legacy_chats / "ws-hash-live", old_time)

    legacy_nested_other = legacy_chats / "ws-hash-other" / "chat-nested-other"
    legacy_nested_other.mkdir(parents=True)
    (legacy_nested_other / "meta.json").write_text(
        json.dumps({"cwd": str(other_wt.resolve())}), encoding="utf-8"
    )
    _set_tree_mtime(legacy_chats / "ws-hash-other", old_time)

    # Mixed nested legacy workspace: live + unrelated chats under one workspace container
    legacy_mixed_live = legacy_chats / "ws-hash-mixed" / "chat-mixed-live"
    legacy_mixed_live.mkdir(parents=True)
    (legacy_mixed_live / "meta.json").write_text(
        json.dumps({"cwd": str(live_wt.resolve())}), encoding="utf-8"
    )
    legacy_mixed_other = legacy_chats / "ws-hash-mixed" / "chat-mixed-other"
    legacy_mixed_other.mkdir(parents=True)
    (legacy_mixed_other / "meta.json").write_text(
        json.dumps({"cwd": str(other_wt.resolve())}), encoding="utf-8"
    )
    _set_tree_mtime(legacy_chats / "ws-hash-mixed", old_time)

    # Cross-folder Cursor history entries (.cursor/projects and .cursor/ai-tracking)
    projects_dir = agent_runtime / "cursor" / ".cursor" / "projects"
    proj_live_by_chat = projects_dir / "ws-proj-live"
    (proj_live_by_chat / "agent-transcripts").mkdir(parents=True)
    (proj_live_by_chat / "agent-transcripts" / "chat-live-001.txt").write_text(
        "live transcript", encoding="utf-8"
    )
    _set_tree_mtime(proj_live_by_chat, old_time)

    proj_nested_live = projects_dir / "ws-proj-nested-live"
    (proj_nested_live / "chat-nested-live").mkdir(parents=True)
    (proj_nested_live / "chat-nested-live" / "transcript.json").write_text("{}", encoding="utf-8")
    _set_tree_mtime(proj_nested_live, old_time)

    proj_mixed_live = projects_dir / "ws-proj-mixed-live"
    proj_mixed_live.mkdir(parents=True)
    (proj_mixed_live / "chat-mixed-live.txt").write_text("mixed live", encoding="utf-8")
    _set_tree_mtime(proj_mixed_live, old_time)

    proj_mixed_other = projects_dir / "ws-proj-mixed-other"
    proj_mixed_other.mkdir(parents=True)
    (proj_mixed_other / "chat-mixed-other.txt").write_text("mixed other", encoding="utf-8")
    _set_tree_mtime(proj_mixed_other, old_time)

    live_slug = str(live_wt.resolve()).lstrip("/").replace("/", "-")
    proj_live_by_slug = projects_dir / live_slug
    (proj_live_by_slug / "terminals").mkdir(parents=True)
    (proj_live_by_slug / "terminals" / "session.log").write_text("term", encoding="utf-8")
    _set_tree_mtime(proj_live_by_slug, old_time)

    proj_other = projects_dir / "ws-proj-other"
    (proj_other / "agent-transcripts").mkdir(parents=True)
    (proj_other / "agent-transcripts" / "chat-other-003.txt").write_text(
        "other transcript", encoding="utf-8"
    )
    _set_tree_mtime(proj_other, old_time)

    ai_tracking_dir = agent_runtime / "cursor" / ".cursor" / "ai-tracking"
    ai_tracking_dir.mkdir(parents=True)
    tracking_live = ai_tracking_dir / "chat-live-001.json"
    tracking_live.write_text('{"live": true}', encoding="utf-8")
    os.utime(tracking_live, (old_time, old_time))

    tracking_other = ai_tracking_dir / "chat-other-003.json"
    tracking_other.write_text('{"other": true}', encoding="utf-8")
    os.utime(tracking_other, (old_time, old_time))

    # Realistic in-progress local dispatch log: only the _spawn header line, no terminal JSON yet.
    log_dir = tmp_path / "dispatch-logs"
    log_dir.mkdir()
    log_file = log_dir / "stranske__Orchestrator_2399.cursor.log"
    run_id = "stranske__Orchestrator_2399-cursor-1735512345678901234"
    log_file.write_text(
        f"=== 2027-01-02T00:00:00Z dispatch cursor/composer -> stranske/Orchestrator#2399 "
        f"[implement] cwd={live_wt} run_id={run_id} ===\n",
        encoding="utf-8",
    )

    target = "stranske/Orchestrator#2399"
    assert claims.claim(target, "cursor", pid=os.getpid())
    assert claims.update_metadata(
        target,
        "cursor",
        run_id=run_id,
        log=str(log_file),
        worktree=str(live_wt),
    )

    report = prune_agent_runtime(retention_days=7.0, now=now, dry_run=False)
    assert report["failed"] == 0
    assert report["blind"] is None
    assert live_chat.exists(), "Live Cursor chat matching claim worktree must survive mid-run prune"
    assert no_meta_chat.exists(), "Cursor chat without verifiable cwd must survive live claim"
    assert bad_meta_chat.exists(), "Cursor chat with malformed meta.json must survive live claim"
    assert (
        legacy_no_meta.exists()
    ), "Legacy Cursor chat without verifiable cwd must survive live claim"
    assert legacy_nested_live.exists(), "Nested legacy Cursor chat for live worktree must survive"
    assert legacy_mixed_live.exists(), "Mixed nested legacy workspace with live chat must survive"
    assert (
        proj_live_by_chat.exists()
    ), ".cursor/projects entry referencing live Cursor chat ID must survive mid-run prune"
    assert (
        proj_nested_live.exists()
    ), ".cursor/projects entry referencing nested legacy live chat ID must survive"
    assert (
        proj_mixed_live.exists()
    ), ".cursor/projects entry referencing live child of mixed workspace must survive"
    assert (
        proj_live_by_slug.exists()
    ), ".cursor/projects entry matching live Cursor worktree slug must survive"
    assert (
        tracking_live.exists()
    ), ".cursor/ai-tracking entry named by live Cursor chat ID must survive mid-run prune"
    assert not other_chat.exists(), "Verified unrelated Cursor chat must be pruned"
    assert not legacy_other.exists(), "Verified unrelated legacy Cursor chat must be pruned"
    assert not (
        legacy_chats / "ws-hash-other"
    ).exists(), "Verified unrelated nested legacy Cursor workspace must be pruned"
    assert not proj_other.exists(), "Unrelated expired .cursor/projects entry must be pruned"
    assert (
        not proj_mixed_other.exists()
    ), "Unrelated sibling chat in mixed workspace must not protect unrelated .cursor/projects entry"
    assert not tracking_other.exists(), "Unrelated expired .cursor/ai-tracking entry must be pruned"

    # Appended multi-run log: an earlier run's terminal JSON in the same log must not unmask Run 2.
    prior_result = json.dumps(
        {"type": "result", "session_id": "11111111-1111-1111-1111-111111111111", "result": "done"}
    )
    log_file.write_text(
        f"=== 2027-01-01T00:00:00Z dispatch cursor/composer -> {target} [implement] "
        f"cwd={live_wt} run_id=prior-run ===\n"
        f"{prior_result}\n"
        f"=== 2027-01-02T00:00:00Z dispatch cursor/composer -> {target} [implement] "
        f"cwd={live_wt} run_id={run_id} ===\n",
        encoding="utf-8",
    )
    report_run2 = prune_agent_runtime(retention_days=7.0, now=now, dry_run=False)
    assert report_run2["failed"] == 0
    assert live_chat.exists(), "Run 2's live Cursor chat must survive even with Run 1's JSON in log"
    assert proj_live_by_chat.exists(), "Run 2's .cursor/projects entry must survive"
    assert tracking_live.exists(), "Run 2's .cursor/ai-tracking entry must survive"

    # Once the Cursor claim releases, expired chats without fresh resume marks are pruned.
    claims.release(target, "cursor")
    after_release = prune_agent_runtime(retention_days=7.0, now=now, dry_run=False)
    assert after_release["failed"] == 0
    assert not live_chat.exists()
    assert not no_meta_chat.exists()
    assert not bad_meta_chat.exists()
    assert not legacy_no_meta.exists()
    assert not legacy_nested_live.exists()
    assert not (legacy_chats / "ws-hash-mixed").exists()
    assert not proj_live_by_chat.exists()
    assert not proj_nested_live.exists()
    assert not proj_mixed_live.exists()
    assert not proj_live_by_slug.exists()
    assert not tracking_live.exists()


def test_unscoped_live_cursor_claim_protects_chats_until_identified_or_released(
    isolated_runtime_state, tmp_path: Path
):
    """A live Cursor claim with neither chat ID nor worktree must fail closed on Cursor history."""
    _parent, agent_runtime, _handoff, _db_path = isolated_runtime_state

    cfg_chats = agent_runtime / "cursor" / disp_module.CURSOR_CHAT_HISTORY_REL
    chat = cfg_chats / "ws-any" / "chat-unscoped-001"
    chat.mkdir(parents=True)
    (chat / "meta.json").write_text(
        json.dumps({"cwd": str((tmp_path / "some-wt").resolve())}), encoding="utf-8"
    )
    now = time.time()
    old_time = now - (40 * 86400)
    _set_tree_mtime(chat, old_time)

    proj = agent_runtime / "cursor" / ".cursor" / "projects" / "ws-unscoped-proj"
    proj.mkdir(parents=True)
    (proj / "state.json").write_text('{"open": true}', encoding="utf-8")
    _set_tree_mtime(proj, old_time)

    ai_tracking = agent_runtime / "cursor" / ".cursor" / "ai-tracking"
    ai_tracking.mkdir(parents=True)
    tracking = ai_tracking / "unscoped-tracking.json"
    tracking.write_text('{"open": true}', encoding="utf-8")
    os.utime(tracking, (old_time, old_time))

    target = "stranske/Orchestrator#2399-unscoped"
    assert claims.claim(target, "cursor", pid=os.getpid())

    report = prune_agent_runtime(retention_days=7.0, now=now, dry_run=False)
    assert report["failed"] == 0
    assert report["blind"] is None
    assert (
        chat.exists()
    ), "Cursor chat must not be deleted while an unscoped live Cursor claim exists"
    assert (
        proj.exists()
    ), "Cursor project entry must not be deleted while an unscoped live Cursor claim exists"
    assert (
        tracking.exists()
    ), "Cursor ai-tracking entry must not be deleted while an unscoped live Cursor claim exists"

    claims.release(target, "cursor")
    after_release = prune_agent_runtime(retention_days=7.0, now=now, dry_run=False)
    assert after_release["failed"] == 0
    assert not chat.exists(), "Expired Cursor chat must prune once the unscoped claim releases"
    assert (
        not proj.exists()
    ), "Expired Cursor project entry must prune once the unscoped claim releases"
    assert (
        not tracking.exists()
    ), "Expired Cursor ai-tracking entry must prune once the unscoped claim releases"
