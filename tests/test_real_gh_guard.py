"""Direct tests for the real-`gh` guard in tests/conftest.py (#2177)."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path

import pytest


def test_unmarked_real_gh_is_rejected():
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.run(["gh", "api", "repos/o/r"], capture_output=True)


def test_unmarked_real_gh_via_check_output_is_rejected():
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.check_output(["gh", "api", "repos/o/r"])


def test_unmarked_real_gh_via_shell_string_is_rejected():
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.run("gh api repos/o/r", shell=True, capture_output=True)


def test_unmarked_real_gh_via_shell_dash_c_is_rejected():
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.run(["sh", "-c", "gh api repos/o/r"], capture_output=True)


def test_unmarked_real_gh_via_os_system_is_rejected():
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        os.system("gh api repos/o/r")


def test_unmarked_real_gh_via_popen_is_rejected():
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.Popen(["gh", "api", "repos/o/r"])


def test_unmarked_real_gh_via_call_and_check_call_are_rejected():
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.call(["gh", "api", "repos/o/r"])
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.check_call(["gh", "api", "repos/o/r"])


def test_unmarked_real_gh_by_absolute_path_is_rejected():
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.run(["/usr/bin/gh", "api", "repos/o/r"], capture_output=True)


def test_non_gh_subprocess_still_runs():
    proc = subprocess.run(["sh", "-c", "echo ok"], capture_output=True, text=True)
    assert proc.stdout.strip() == "ok"


@pytest.mark.allows_real_gh
def test_marked_test_reaches_its_launch(monkeypatch):
    calls = []

    def sentinel(*a, **k):
        calls.append(a)
        return "sentinel-result"

    monkeypatch.setattr(subprocess, "run", sentinel)
    assert subprocess.run(["gh", "api", "repos/o/r"]) == "sentinel-result"
    assert calls == [(["gh", "api", "repos/o/r"],)]


def test_temporary_fake_gh_is_allowed():
    fake_dir = Path(tempfile.mkdtemp(prefix="orch-fake-gh-"))
    fake = fake_dir / "gh"
    fake.write_text("#!/bin/sh\necho fake-gh\n")
    fake.chmod(0o755)
    proc = subprocess.run([str(fake), "api", "x"], capture_output=True, text=True)
    assert proc.stdout.strip() == "fake-gh"


def _fake_gh_dir() -> Path:
    fake_dir = Path(tempfile.mkdtemp(prefix="orch-fake-gh-"))
    fake = fake_dir / "gh"
    fake.write_text("#!/bin/sh\necho fake-gh\n")
    fake.chmod(0o755)
    return fake_dir


def test_fake_gh_first_on_the_child_path_is_allowed():
    # The child is handed its own PATH; resolving gh through the test
    # process's PATH would mistake this stub for the real program.
    env = {**os.environ, "PATH": f"{_fake_gh_dir()}{os.pathsep}{os.environ.get('PATH', '')}"}
    proc = subprocess.run(["gh", "api", "x"], env=env, capture_output=True, text=True)
    assert proc.stdout.strip() == "fake-gh"


def test_fake_gh_reached_through_a_shell_segment_is_allowed():
    env = {**os.environ, "PATH": f"{_fake_gh_dir()}{os.pathsep}{os.environ.get('PATH', '')}"}
    proc = subprocess.run(
        ["sh", "-c", "true; exec gh api x"], env=env, capture_output=True, text=True
    )
    assert proc.stdout.strip() == "fake-gh"


def test_unmarked_real_gh_via_exec_is_rejected():
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.run(["sh", "-c", "exec gh api repos/o/r"], capture_output=True)


def test_missing_gh_on_empty_child_path_is_not_classified_as_real_gh():
    env = {**os.environ, "PATH": ""}
    with pytest.raises(FileNotFoundError):
        subprocess.run(["gh", "api", "x"], env=env, check=True, capture_output=True)
