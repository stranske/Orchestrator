"""A named test runs under CI's open-file limit, not under the scheduler's.

THE DEFECT (2026-11-07, 2026-11-21). launchd gives the Orchestrator tick a soft limit of 256 open
files, and every test child inherited it. GitHub's Linux runners give 65536. Orchestrator #1400's
merge held 186 Brain handles in tests/test_triage_shadow.py, so the post-merge recheck's first run
of that file died on `[Errno 24] Too many open files` and was recorded UNRUNNABLE `incomplete`,
which is final, while the same file passed 168 of 168 later in the same recheck. #557 did the same.

The child's soft limit is now raised to CI's, by a trampoline that execs the real command. The
parent's limit is untouched, so a leak in the scheduler itself still fails loudly.
"""

from __future__ import annotations

import resource
import sys
from pathlib import Path

import pytest

import runtime_ac

# A child that holds more files than the scheduler's limit allows, like #1400's test file.
OPEN_300 = (
    "import tempfile\n"
    "held = [tempfile.TemporaryFile() for _ in range(300)]\n"
    "print('held', len(held))\n"
)


@pytest.fixture
def scheduler_limit():
    """The parent runs under launchd's 256, as the tick does."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(256, hard), hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


def _check(tmp_path: Path, monkeypatch, value: str | None) -> dict:
    script = tmp_path / "open_many.py"
    script.write_text(OPEN_300)
    if value is None:
        monkeypatch.delenv(runtime_ac.CHILD_NOFILE_ENV, raising=False)
    else:
        monkeypatch.setenv(runtime_ac.CHILD_NOFILE_ENV, value)
    check = {"id": "AC1", "type": "command", "command": f"{sys.executable} {script}"}
    return runtime_ac._run_command_check(check, cwd=tmp_path, timeout=60)


def test_a_child_gets_ci_s_limit_under_a_256_scheduler(tmp_path, monkeypatch, scheduler_limit):
    result = _check(tmp_path, monkeypatch, None)
    assert result["status"] == "PASS", result
    assert "held 300" in result["stdout_tail"]
    # The parent keeps the scheduler's limit: only the child was raised.
    assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] <= 256


def test_the_kill_switch_inherits_the_scheduler_s_limit(tmp_path, monkeypatch, scheduler_limit):
    result = _check(tmp_path, monkeypatch, "0")
    assert result["status"] == "FAIL", result
    assert "Too many open files" in result["stderr_tail"]


def test_the_recorded_command_is_the_real_one(tmp_path, monkeypatch):
    result = _check(tmp_path, monkeypatch, None)
    assert "open_many.py" in result["command"]
    assert "setrlimit" not in result["command"]


def test_a_missing_command_still_fails_in_the_parent(tmp_path, monkeypatch):
    check = {"id": "AC1", "type": "command", "command": "no-such-command-anywhere --flag"}
    result = runtime_ac._run_command_check(check, cwd=tmp_path, timeout=30)
    assert result["status"] == "ERROR", result
    assert "no-such-command-anywhere" in result["reason"]


def test_the_limit_is_raised_never_lowered():
    argv = runtime_ac._with_child_nofile(["true"], {"PATH": "/usr/bin:/bin"})
    assert argv[:2] == [sys.executable, "-c"] and argv[3:] == ["65536", "true"]
    assert "if value<=soft: break" in argv[2]
    assert runtime_ac._with_child_nofile(
        ["true"], {"PATH": "/usr/bin:/bin", runtime_ac.CHILD_NOFILE_ENV: "0"}
    ) == ["true"]
