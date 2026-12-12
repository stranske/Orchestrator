"""The repository venv is built with the Python the repository requires (2026-12-10, trip-planner).

trip-planner pins `requires-python = ">=3.15,<3.16"`; the venv was built with the scheduler's 3.14, uv
refused the install, and every shadow and post-merge check on it was unrunnable by construction.
"""

import subprocess
import sys

import pytest

import runtime_ac_gate as gate

HERE = f"{sys.version_info[0]}.{sys.version_info[1]}"
NEXT = f"{sys.version_info[0]}.{sys.version_info[1] + 1}"


def _project(spec):
    return {"project": {"name": "x", "requires-python": spec}}


@pytest.mark.parametrize("spec", ["", f">={HERE}", f">=3.8,<{NEXT}", "~=3.8"])
def test_a_repository_this_python_satisfies_keeps_the_schedulers_python(tmp_path, spec):
    assert gate._bootstrap_python(tmp_path, _project(spec)) == sys.executable


def test_a_pinned_newer_python_is_used_when_installed(tmp_path, monkeypatch):
    (tmp_path / ".python-version").write_text(f"{NEXT}\n")
    seen = []
    monkeypatch.setattr(
        gate.shutil, "which", lambda name, path=None: seen.append(name) or f"/opt/{name}"
    )
    assert gate._bootstrap_python(tmp_path, _project(f">={NEXT}")) == f"/opt/python{NEXT}"
    assert seen == [f"python{NEXT}"]


def test_the_lower_bound_names_the_version_without_a_pin_file(tmp_path, monkeypatch):
    monkeypatch.setattr(gate.shutil, "which", lambda name, path=None: f"/opt/{name}")
    assert gate._bootstrap_python(tmp_path, _project(f">={NEXT},<4")) == f"/opt/python{NEXT}"


def test_a_missing_interpreter_is_named_and_nothing_is_downloaded_or_run(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "x"\nrequires-python = ">=3.99"\n')
    monkeypatch.setattr(gate.shutil, "which", lambda *_a, **_k: None)
    monkeypatch.setattr(
        gate.subprocess, "run", lambda *_a, **_k: pytest.fail("no setup step may run")
    )
    with pytest.raises(RuntimeError, match=r"requires Python 3\.99.*python3\.99 is not installed"):
        gate._worktree_interpreter(tmp_path)
    assert not (tmp_path / ".venv").exists()


def test_the_venv_is_created_by_the_selected_interpreter(tmp_path, monkeypatch):
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "x"\nrequires-python = ">={NEXT}"\n'
    )
    monkeypatch.setattr(gate.shutil, "which", lambda name, path=None: f"/opt/{name}")
    monkeypatch.setattr(gate, "_uv", lambda: None)
    commands = []
    monkeypatch.setattr(
        gate.subprocess,
        "run",
        lambda command, **_k: commands.append(command) or subprocess.CompletedProcess(command, 0),
    )
    gate._worktree_interpreter(tmp_path)
    assert commands[0][:3] == [f"/opt/python{NEXT}", "-m", "venv"]
