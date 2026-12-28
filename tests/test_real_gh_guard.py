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
