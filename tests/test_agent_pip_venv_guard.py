"""Agents' pip refuses the base interpreter (adapters.AGENT_PIP_VENV_GUARD).

An agent in a worktree that ran `pip install -e .` with no venv active installed into the base
interpreter, leaving a .pth that names the worktree; the worktree is deleted after the run and every
later start of that interpreter prints a "does not exist" warning on stderr. Both ways an agent
process is started get the guard: the shell prelude (delegate, offload, direct dispatch, replay,
experiments) and the environment mapping handed to subprocess (adapters.dispatch, the experiment
producer).
"""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import adapters  # noqa: E402
import dispatcher  # noqa: E402

KILL = adapters.AGENT_PIP_VENV_GUARD_DISABLED_ENV


@pytest.fixture(autouse=True)
def _no_kill_switch(monkeypatch, tmp_path):
    monkeypatch.delenv(KILL, raising=False)
    monkeypatch.delenv("PIP_REQUIRE_VIRTUALENV", raising=False)
    # No owned-storage context: under one (CI's storage-verify job sets it) the env is copied for
    # its TMPDIR whatever the pip guard says, which the native-storage tests cover.
    for key in ("ORCH_STORAGE_RUN_ROOT", "ORCH_STORAGE_RUN_ID", "ORCH_STORAGE_OWNER_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    # muse's branch writes its runtime and login links; keep them out of the real home.
    monkeypatch.setattr(adapters, "HOME", tmp_path / "home")
    monkeypatch.setattr(adapters, "AGENT_RUNTIME", tmp_path / "runtime")
    login = tmp_path / "home/.config/muse/auth.json"
    login.parent.mkdir(parents=True)
    login.write_text("{}")
    (tmp_path / "home/Library/Keychains").mkdir(parents=True)


@pytest.mark.parametrize("agent", ["codex", "claude", "cursor", "vibe", "gemini", "muse"])
def test_every_agent_env_requires_a_virtualenv(agent):
    given = {"PATH": "/p", "KEEP": "1"}
    env = adapters.agent_subprocess_env(agent, given)
    assert env is not None and env["PIP_REQUIRE_VIRTUALENV"] == "1"
    assert env["PATH"] == "/p" and env["KEEP"] == "1"
    assert "PIP_REQUIRE_VIRTUALENV" not in given  # the caller's mapping is never mutated


def test_inherited_env_gets_the_guard_too():
    env = adapters.agent_subprocess_env("codex", None)
    assert env is not None and env["PIP_REQUIRE_VIRTUALENV"] == "1"
    assert env.get("PATH") == os.environ.get("PATH")


def test_kill_switch_hands_the_env_through_unchanged(monkeypatch):
    monkeypatch.setenv(KILL, "1")
    given = {"PATH": "/p"}
    assert adapters.agent_subprocess_env("codex", given) is given
    assert adapters.agent_subprocess_env("codex", None) is None
    assert "PIP_REQUIRE_VIRTUALENV" not in adapters.agent_subprocess_env("muse", given)


def test_prelude_exports_the_guard_and_the_kill_switch_removes_it(monkeypatch):
    assert "export PIP_REQUIRE_VIRTUALENV=1;" in dispatcher._agent_runtime_prelude("codex")
    monkeypatch.setenv(KILL, "1")
    assert "PIP_REQUIRE_VIRTUALENV" not in dispatcher._agent_runtime_prelude("codex")


def _base_python() -> str | None:
    """An interpreter that is not a virtualenv, with pip, or None."""
    for candidate in (getattr(sys, "_base_executable", None), sys.executable):
        if not candidate:
            continue
        probe = subprocess.run(
            [candidate, "-c", "import sys, pip; print(sys.prefix != sys.base_prefix)"],
            capture_output=True,
            text=True,
        )
        if probe.returncode == 0 and probe.stdout.strip() == "False":
            return candidate
    return None


def test_pip_under_the_prelude_refuses_the_base_interpreter_and_a_venv_still_installs(tmp_path):
    base = _base_python()
    if base is None:
        pytest.skip("no non-venv interpreter with pip on this machine to show the refusal with")
    prelude = dispatcher._agent_runtime_prelude("codex")
    # --no-index and a name that cannot exist: nothing is fetched or installed either way, so the
    # only thing that differs between the two runs is whether pip got as far as resolving.
    install = "-m pip install --no-index --disable-pip-version-check orch-no-such-pkg-zz9"
    refused = subprocess.run(
        ["bash", "-c", f"{prelude} {shlex.quote(base)} {install}"],
        capture_output=True,
        text=True,
    )
    assert refused.returncode != 0
    assert "virtualenv" in (refused.stderr + refused.stdout).lower(), refused.stderr

    # A venv that borrows the base interpreter's pip through system site-packages: it IS a
    # virtualenv (sys.prefix != sys.base_prefix) and needs no ensurepip, which is slow and on this
    # machine's uv-built python aborts.
    env_dir = tmp_path / "venv"
    subprocess.run(
        [base, "-m", "venv", "--without-pip", "--system-site-packages", str(env_dir)], check=True
    )
    py = env_dir / "bin" / "python"
    allowed = subprocess.run(
        ["bash", "-c", f"{prelude} {shlex.quote(str(py))} {install}"],
        capture_output=True,
        text=True,
    )
    out = (allowed.stderr + allowed.stdout).lower()
    assert "virtualenv" not in out, out  # got past the guard, failed only on the missing package
    assert "no matching distribution" in out or "could not find a version" in out, out
