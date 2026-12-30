"""Direct tests for the real-`gh` guard in tests/conftest.py (#2177)."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _gh_is_installed_outside_the_temporary_folders(monkeypatch):
    """The rejections hold on a machine without gh too: unqualified `gh` resolves to a real place."""
    real_which = shutil.which

    def which(cmd, mode=os.F_OK | os.X_OK, path=None):
        return "/usr/bin/gh" if cmd == "gh" and path is None else real_which(cmd, mode, path)

    monkeypatch.setattr(shutil, "which", which)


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


@pytest.mark.parametrize(
    "command",
    [
        ["sh", "-ec", "gh --version"],
        ["sh", "-ec", "/opt/nonexistent/gh api repos/o/r"],
        ["bash", "-lc", "gh --version"],
        ["bash", "-lc", "/opt/nonexistent/gh api repos/o/r"],
        ["/bin/bash", "-euc", "gh --version"],
        ["dash", "-ce", "gh --version"],
        ["zsh", "-lc", "gh --version"],
        ["sh", "+ec", "gh --version"],
        ["sh", "-c", "--", "gh --version"],
        ["sh", "-ec", "--", "gh --version"],
        ["sh", "-c", "-e", "gh --version"],
        ["sh", "-co", "errexit", "gh --version"],
        ["sh", "-oc", "errexit", "gh --version"],
        ["bash", "-O", "extglob", "-ec", "gh --version"],
        ["bash", "--login", "-ec", "gh --version"],
        ["bash", "--rcfile", "/dev/null", "-lc", "gh --version"],
        ["env", "sh", "-ec", "gh --version"],
    ],
)
def test_unmarked_real_gh_via_shell_combined_or_separated_c_is_rejected(command):
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.run(command, capture_output=True)


def test_unmarked_real_gh_api_via_combined_shell_flags_is_classified_as_real_gh():
    import conftest

    assert conftest._is_real_gh_call(["sh", "-ec", "gh api repos/o/r"])
    assert conftest._is_real_gh_call(["bash", "-lc", "gh api repos/o/r"])


def test_shell_combined_c_without_gh_or_with_fake_gh_is_allowed(fake_gh_dir, tmp_path):
    proc = subprocess.run(["sh", "-ec", "echo ok"], capture_output=True, text=True)
    assert proc.stdout.strip() == "ok"

    env = {**os.environ, "PATH": f"{fake_gh_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    proc = subprocess.run(["sh", "-ec", "gh api x"], env=env, capture_output=True, text=True)
    assert proc.stdout.strip() == "fake-gh"

    proc = subprocess.run(
        ["bash", "--noprofile", "-lc", "gh api x"], env=env, capture_output=True, text=True
    )
    assert proc.stdout.strip() == "fake-gh"

    # `-c` passed as an argument to a script file is not a shell `-c` flag.
    script = tmp_path / "echo_args.sh"
    script.write_text('#!/bin/sh\nprintf "%s\\n" "$*"\n')
    proc = subprocess.run(
        ["sh", str(script), "-c", "gh api repos/o/r"], capture_output=True, text=True
    )
    assert proc.returncode == 0
    assert proc.stdout.strip() == "-c gh api repos/o/r"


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


@pytest.fixture
def fake_gh_dir(tmp_path) -> Path:
    fake_dir = tmp_path / "bin"
    fake_dir.mkdir()
    fake = fake_dir / "gh"
    fake.write_text("#!/bin/sh\necho fake-gh\n")
    fake.chmod(0o755)
    return fake_dir


def test_temporary_fake_gh_is_allowed(fake_gh_dir):
    proc = subprocess.run([str(fake_gh_dir / "gh"), "api", "x"], capture_output=True, text=True)
    assert proc.stdout.strip() == "fake-gh"


def test_a_fake_gh_outside_the_system_temporary_folder_is_allowed_by_os_system(
    fake_gh_dir, tmp_path, monkeypatch
):
    # Some runners keep pytest's folder outside $TMPDIR; both kinds of launch must still know it.
    elsewhere = tmp_path / "system-tmp"
    elsewhere.mkdir()
    monkeypatch.setenv("TMPDIR", str(elsewhere))
    monkeypatch.setattr(tempfile, "tempdir", str(elsewhere))
    fake = fake_gh_dir / "gh"
    assert subprocess.run([str(fake), "api", "x"], capture_output=True).returncode == 0
    assert os.system(f"{shlex.quote(str(fake))} api x > /dev/null") == 0


@pytest.mark.parametrize(
    "command",
    [
        ["env", "gh", "api", "user"],
        ["/usr/bin/env", "-i", "-u", "HOME", "GH_TOKEN=x", "gh", "api", "user"],
        ["env", "-S", "gh api user"],
        ["env", "sh", "-c", "gh api user"],
        ["sh", "-c", "true; exec env A=b gh api user"],
    ],
)
def test_unmarked_real_gh_through_env_is_rejected(command):
    with pytest.raises(AssertionError, match="called the real `gh` program"):
        subprocess.run(command, capture_output=True)


def test_a_fake_gh_on_the_path_that_env_sets_is_allowed(fake_gh_dir):
    command = ["env", f"PATH={fake_gh_dir}{os.pathsep}/usr/bin{os.pathsep}/bin", "gh", "api", "x"]
    proc = subprocess.run(command, capture_output=True, text=True)
    assert proc.stdout.strip() == "fake-gh"


def test_fake_gh_first_on_the_child_path_is_allowed(fake_gh_dir):
    # The child is handed its own PATH; resolving gh through the test
    # process's PATH would mistake this stub for the real program.
    env = {**os.environ, "PATH": f"{fake_gh_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
    proc = subprocess.run(["gh", "api", "x"], env=env, capture_output=True, text=True)
    assert proc.stdout.strip() == "fake-gh"


def test_fake_gh_reached_through_a_shell_segment_is_allowed(fake_gh_dir):
    env = {**os.environ, "PATH": f"{fake_gh_dir}{os.pathsep}{os.environ.get('PATH', '')}"}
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
