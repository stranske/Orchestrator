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


def _install_argv(tmp_path, monkeypatch):
    monkeypatch.setattr(gate, "_uv", lambda: "/opt/uv")
    commands = []
    monkeypatch.setattr(
        gate.subprocess,
        "run",
        lambda command, **_k: commands.append(command) or subprocess.CompletedProcess(command, 0),
    )
    gate._worktree_interpreter(tmp_path)
    return commands[1]


def test_with_a_lock_the_install_is_cis_set_and_never_requirements_txt(tmp_path, monkeypatch):
    """Counter_Risk (2026-12-13): requirements.txt pinned pytest==9.0.3, the dev extra 9.2.0; CI never
    installs requirements.txt, so its green run and our unsatisfiable resolve disagreed."""
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "x"\n[project.optional-dependencies]\napp = []\ndev = []\n'
    )
    for name in ("requirements.lock", "requirements.txt", "requirements-dev.txt"):
        (tmp_path / name).write_text("pytest==9.0.3\n" if name == "requirements.txt" else "")
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "autofix-versions.env").write_text(
        "# pins\nBLACK_VERSION=26.12.0\nPYTEST_VERSION=9.2.0\nPYTEST_XDIST_VERSION=3.8.0\n"
    )
    argv = _install_argv(tmp_path, monkeypatch)
    assert argv[5:] == [
        "pytest==9.2.0",
        "pytest-xdist==3.8.0",
        "-r",
        str(tmp_path.resolve() / "requirements.lock"),
        ".[app,dev]",
    ]
    assert not any("requirements.txt" in a or "requirements-dev.txt" in a for a in argv)


def test_ci_pins_follow_reusable_10s_source_order(tmp_path):
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci-python-versions.env").write_text(
        'export PYTEST_VERSION="9.1.0"\nPYTEST_XDIST_VERSION=3.7.0  # old\n'
    )
    (workflows / "autofix-versions.env").write_text("PYTEST_VERSION='9.2.0'\n")
    assert gate._ci_test_tool_pins(tmp_path) == ["pytest==9.2.0", "pytest-xdist==3.7.0"]


def test_without_env_files_a_lock_install_keeps_an_unpinned_pytest(tmp_path, monkeypatch):
    (tmp_path / "requirements.lock").write_text("")
    (tmp_path / "requirements-test.txt").write_text("")
    argv = _install_argv(tmp_path, monkeypatch)
    assert argv[5:] == ["pytest", "-r", str(tmp_path.resolve() / "requirements.lock")]


def test_an_unreadable_pin_file_fails_setup_named_never_a_silent_fallback(tmp_path, monkeypatch):
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "autofix-versions.env").write_text("PYTEST_VERSION=9.2.0\n")
    real = type(workflows).read_text

    def read_text(self, *a, **k):
        if self.name == "autofix-versions.env":
            raise PermissionError("denied")
        return real(self, *a, **k)

    monkeypatch.setattr(type(workflows), "read_text", read_text)
    with pytest.raises(RuntimeError, match=r"autofix-versions\.env is unreadable: PermissionError"):
        gate._ci_test_tool_pins(tmp_path)
