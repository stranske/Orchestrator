"""A machine-shaped pytest-node command runs with ORCH_RUNTIME_AC_ALLOW_COMMANDS off; nothing else does.

`author_issue_spec` builds every keepalive command check as
`python3 -m pytest -p no:cov <shlex-quoted node>`. The agent's only input is the node, so the argv is
the class `deliberate_break` already runs ungated. Free-form argv stays behind the flag.
"""

import shlex
import sys

import pytest

import runtime_ac

PREFIX = "python3 -m pytest -p no:cov "


@pytest.mark.parametrize(
    "node",
    [
        "tests/test_a.py",
        "tests/test_a.py::test_b",
        "tests/sub/test_a.py::TestK::test_b",
        "tests/test_a.py::test_b[case one]",
    ],
)
def test_the_authored_shape_is_admitted(node):
    command = PREFIX + shlex.quote(node)
    assert runtime_ac.machine_shaped_pytest_node(command) == node
    check = {"type": "command", "command": command}
    assert runtime_ac.command_check_admitted(check, allow_command_checks=False)


def test_the_author_and_the_admission_agree_on_a_real_issue_body():
    body = "## Tasks\n- [ ] Add `tests/test_widget.py::test_renders` and make it pass\n"
    spec = runtime_ac.author_issue_spec("stranske/Example#7", body)
    commands = [
        c["command"]
        for ac in spec["acceptance_criteria"]
        for c in ac["checks"]
        if c["type"] == "command"
    ]
    assert commands, spec
    assert all(runtime_ac.machine_shaped_pytest_node(c) for c in commands), commands


@pytest.mark.parametrize(
    "command",
    [
        "bash -c 'pytest tests/test_a.py'",
        "python3 -m pytest tests/test_a.py",  # missing the authored -p no:cov prefix
        "python3 -m pytest -p no:cov -o addopts= tests/test_a.py",  # extra argument
        "python3 -m pytest -p no:cov tests/test_a.py tests/test_b.py",  # two targets
        "python3 -m pytest -p no:cov tests/../../etc/x.py",  # path traversal
        "python3 -m pytest -p no:cov src/test_a.py",  # outside tests/
        "python3 -m pytest -p no:cov tests/test_a.py; rm -rf ~",  # shell marker
        "python3 -m pytest -p no:cov --pyargs tests/test_a.py",  # option injection
        "python3 -m pytest -p no:cov 'tests/test_a.py'x",  # quoting not the author's
        "python -m pytest -p no:cov tests/test_a.py",  # different interpreter name
        "",
        None,
    ],
)
def test_everything_else_stays_gated(command):
    assert runtime_ac.machine_shaped_pytest_node(command) is None
    check = {"type": "command", "command": command}
    assert not runtime_ac.command_check_admitted(check, allow_command_checks=False)
    # The flag still opens it, exactly as before.
    assert runtime_ac.command_check_admitted(check, allow_command_checks=True)


def test_non_regression_is_never_admitted_without_the_flag():
    check = {"type": "non_regression", "command": PREFIX + "tests/test_a.py"}
    assert not runtime_ac.command_check_admitted(check, allow_command_checks=False)


def test_the_kill_switch_regates_the_authored_shape(monkeypatch):
    check = {"type": "command", "command": PREFIX + "tests/test_a.py::test_b"}
    monkeypatch.setenv(runtime_ac.PYTEST_NODE_FLAG, "0")
    assert not runtime_ac.command_check_admitted(check, allow_command_checks=False)
    monkeypatch.delenv(runtime_ac.PYTEST_NODE_FLAG)
    assert runtime_ac.command_check_admitted(check, allow_command_checks=False)


def test_run_verification_executes_an_authored_spec_with_the_flag_off(tmp_path, monkeypatch):
    """End to end through the real author and the real runner: the node RUNS; the kill switch SKIPs it."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_ok.py").write_text("def test_ok():\n    assert True\n")
    body = "## Tasks\n- [ ] Make `tests/test_ok.py::test_ok` pass\n"
    spec = runtime_ac.author_issue_spec("stranske/Example#7", body, worktree=str(tmp_path))
    spec.setdefault("runtime_context", {})["python_interpreter"] = sys.executable
    monkeypatch.delenv(runtime_ac.PYTEST_NODE_FLAG, raising=False)
    run = runtime_ac.run_verification(spec, confirm_run=True, allow_command_checks=False)
    commands = [r for r in run["check_results"] if r.get("type") == "command"]
    assert commands, run["check_results"]
    assert all(r["status"] not in {"SKIP", "UNSAFE"} for r in commands), commands
    assert any(r["status"] == "PASS" for r in commands), commands
    monkeypatch.setenv(runtime_ac.PYTEST_NODE_FLAG, "0")
    gated = runtime_ac.run_verification(spec, confirm_run=True, allow_command_checks=False)
    assert all(
        r["status"] == "SKIP" for r in gated["check_results"] if r.get("type") == "command"
    ), gated["check_results"]
