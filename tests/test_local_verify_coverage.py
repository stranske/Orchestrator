from __future__ import annotations

import socket
import subprocess
from pathlib import Path

import pytest

import local_verify


@pytest.fixture(autouse=True)
def isolated_runtime(monkeypatch, tmp_path):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(tmp_path / "runtime"))
    attempted = []

    def forbid_external(*args, **kwargs):
        attempted.append((args, kwargs))
        pytest.fail("coverage test attempted an external process or network connection")

    monkeypatch.setattr(subprocess, "run", forbid_external)
    monkeypatch.setattr(subprocess, "Popen", forbid_external)
    monkeypatch.setattr(socket, "socket", forbid_external)
    monkeypatch.setattr(socket, "create_connection", forbid_external)
    yield
    assert attempted == []


def test_capture_evidence_contract_requires_the_local_hook(monkeypatch):
    captured = {}

    def capture(plan, result):
        captured.update(plan=plan, result=result)
        return {"ok": True}

    monkeypatch.setattr("capability_compiler.capture_named_test_evidence", capture)
    assert local_verify.capture_evidence_contract(
        {"capture_hook": "local_verify.named_test_capture"}, {"status": "PASS"}
    ) == {"ok": True}
    assert captured["result"] == {"status": "PASS"}
    with pytest.raises(ValueError, match="does not target"):
        local_verify.capture_evidence_contract({}, {})


def test_tail_and_console_bound_long_output_and_absent_runs():
    assert local_verify._tail("abcdef", 3) == "def"
    assert local_verify._tail("abc", 3) == "abc"
    assert local_verify._console(None) == "(the run did not happen)"
    assert local_verify._console({"returncode": 0}) == "(no output)"
    assert local_verify._console({"stdout_tail": "out\n", "stderr_tail": "err\n"}) == "out\nerr"
    assert local_verify._rc(None) == "n/a"
    assert local_verify._rc({"returncode": None}) == "killed/timed out"
    assert local_verify._rc({"returncode": 4}) == "4"


def test_run_records_success_and_timeout_without_starting_any_agent(monkeypatch, tmp_path):
    calls = []

    def successful_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0, "good", "")

    monkeypatch.setattr(local_verify.subprocess, "run", successful_run)
    report = local_verify._run("python -m pytest", tmp_path, 9)
    assert report["ok"] is True
    assert report["stdout_tail"] == "good"
    assert calls[0][0] == ["python", "-m", "pytest"]

    def timed_out(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["pytest"], 9, output=b"partial")

    monkeypatch.setattr(local_verify.subprocess, "run", timed_out)
    timeout = local_verify._run("pytest", tmp_path, 9)
    assert timeout["returncode"] is None
    assert timeout["stderr_tail"] == "timed out after 9s"
    assert timeout["stdout_tail"] == ""


@pytest.mark.parametrize(
    ("command", "expected"),
    [("python3.12 -m pytest", "python3.12"), ("pytest tests", local_verify.sys.executable)],
)
def test_analysis_python_only_reuses_python_commands(command, expected):
    assert local_verify._analysis_python(command) == expected
    assert local_verify._analysis_python("'unterminated") == local_verify.sys.executable


def test_parse_node_outcomes_uses_last_verbose_outcome_before_summary():
    text = """tests/a.py::test_one PASSED [ 50%]
tests/a.py::test_two FAILED [100%]
tests/a.py::test_one FAILED [100%]
short test summary info
FAILED tests/a.py::test_two - detail
"""
    assert local_verify._parse_node_outcomes(text) == [
        ("tests/a.py::test_one", "FAILED"),
        ("tests/a.py::test_two", "FAILED"),
    ]


@pytest.mark.parametrize(
    ("report", "python", "expected"),
    [
        ({"returncode": None}, "python", "timed out after 7s"),
        ({"returncode": 5}, "python", "collected no tests"),
        ({"returncode": 2}, "python", "collection error"),
        ({"returncode": 4, "stderr_tail": "bad option"}, "python", "rejected"),
        (
            {"returncode": 1, "stderr_tail": "No module named pytest"},
            "chosen-python",
            "not importable",
        ),
        ({"returncode": 1}, "python", "no parseable"),
    ],
)
def test_node_probe_reason_names_each_unavailable_attribution(report, python, expected):
    assert expected in local_verify._node_probe_reason(report, python, 7)


def test_analyse_nodes_marks_hollow_and_inconclusive_nodes(monkeypatch, tmp_path):
    report = {"returncode": 1, "ok": False, "stdout_tail": "", "stderr_tail": ""}
    monkeypatch.setattr(
        local_verify,
        "_run_argv",
        lambda *_args, **_kwargs: (
            report,
            (
                "tests/a.py::test_real FAILED\ntests/a.py::test_old PASSED\n"
                "tests/a.py::test_skip SKIPPED\n"
            ),
        ),
    )
    result = local_verify._analyse_nodes(tmp_path, "python -m pytest", ["tests/a.py"], 12)
    assert result["verdict"] == "FAIL_HOLLOW_NODES"
    assert result["counts"] == {"nodes": 3, "discriminates": 1, "hollow": 1, "inconclusive": 1}
    assert result["hollow_nodes"] == ["tests/a.py::test_old"]


def test_run_argv_preserves_partial_text_after_a_timeout(monkeypatch, tmp_path):
    def timed_out(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(["pytest"], 9, output="partial node output")

    monkeypatch.setattr(local_verify.subprocess, "run", timed_out)
    report, stdout = local_verify._run_argv(["pytest"], tmp_path, 9)
    assert report["returncode"] is None
    assert report["stdout_tail"] == "partial node output"
    assert stdout == "partial node output"


def test_main_renders_json_and_transcript_without_changing_the_verdict(monkeypatch, capsys):
    monkeypatch.setattr(local_verify, "_capability_heartbeat", lambda: None)
    calls = []

    def verify(worktree, **kwargs):
        calls.append((worktree, kwargs))
        return {"ok": True, "verdict": "PASS", "worktree": worktree}

    monkeypatch.setattr(local_verify, "verify", verify)
    monkeypatch.setattr(local_verify, "record_verdict", lambda run_id, result: {"run_id": run_id})
    monkeypatch.setattr(local_verify, "break_transcript", lambda result: "transcript\n")

    assert local_verify.main(["--worktree", "/candidate", "--test-cmd", "pytest"]) == 0
    assert '"verdict": "PASS"' in capsys.readouterr().out
    assert calls == [
        (
            "/candidate",
            {"base_ref": "HEAD", "test_cmd": "pytest", "test_paths": None, "timeout": 120},
        )
    ]

    assert (
        local_verify.main(
            [
                "--worktree",
                "/candidate",
                "--test-cmd",
                "pytest",
                "--record-run-id",
                "run-1",
                "--transcript",
            ]
        )
        == 0
    )
    assert capsys.readouterr().out == "transcript\n"


def test_analyse_nodes_rejects_non_python_candidate_paths(tmp_path):
    result = local_verify._analyse_nodes(tmp_path, "pytest", ["notes.txt"], 12)
    assert result["supported"] is False
    assert "no candidate path" in result["reason"]


def test_overlay_validation_explains_node_ids_and_full_overlay():
    result = {
        "red": {"ok": False},
        "test_paths": ["tests/a.py::test_x"],
        "copied_test_paths": [],
        "changed_paths": ["tests/a.py"],
    }
    reasons = local_verify.invalid_demonstration(result)
    assert len(reasons) == 1 and "not copied" in reasons[0]
    assert local_verify.overlay_covers_every_change(
        {"red": {"ok": False}, "changed_paths": ["tests/a.py"], "copied_test_paths": ["tests"]}
    )
    assert local_verify.name_nodes(["a", "b", "c"], limit=2) == "a, b (+1 more)"


def test_break_transcript_quotes_invalid_demonstration_and_safe_fence():
    result = {
        "verdict": "PASS",
        "base_ref": "main",
        "worktree": "/work",
        "test_paths": ["tests/a.py"],
        "green": {
            "cmd": "pytest tests/a.py",
            "returncode": 0,
            "stdout_tail": "green ```",
            "stderr_tail": "",
        },
        "red": {"returncode": 1, "stdout_tail": "red", "stderr_tail": ""},
        "node_verdict": "PASS",
        "hollow_nodes": [],
        "node_analysis": {"counts": {"nodes": 1}},
        "changed_paths": [],
        "copied_test_paths": [],
    }
    transcript = local_verify.break_transcript(result, worktree_label="candidate")
    assert "RED — the gate" in transcript and "GREEN — the same gate" in transcript
    assert "````" in transcript
    assert "All 1 candidate nodes fail" in transcript


def test_overlay_helpers_cover_absent_and_invalid_proof_shapes(monkeypatch, tmp_path):
    """The reporter must not call a missing red run or empty overlay a valid proof."""
    assert local_verify.uncopied_test_paths({"test_paths": ["tests/a.py"]}) == []
    assert not local_verify._path_covered("tests/a.py", ["", "src"])
    assert not local_verify.overlay_covers_every_change({"red": {}})
    assert not local_verify.overlay_covers_every_change(
        {"red": {"returncode": 1}, "changed_paths": None, "copied_test_paths": []}
    )
    monkeypatch.setattr(
        local_verify,
        "_run_argv",
        lambda *_a, **_k: ({"returncode": 5}, ""),
    )
    empty = local_verify._analyse_nodes(tmp_path, "pytest", ["tests/a.py"], 7)
    assert empty["verdict"] == "INDETERMINATE" and "collected no tests" in empty["reason"]
    transcript = local_verify.break_transcript(
        {
            "error": "archive failed",
            "base_ref": "main",
            "worktree": "/w",
            "green": None,
            "red": None,
        }
    )
    assert "could not complete" in transcript and "(the run did not happen)" in transcript


def test_changed_paths_and_candidate_copy_handle_rename_and_directories(monkeypatch, tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / "tests").mkdir()
    (worktree / "tests" / "new.py").write_text("x = 1\n")
    destination = tmp_path / "destination"
    destination.mkdir()

    def fake_git(_worktree, args):
        if args[:2] == ["diff", "--name-only"]:
            return subprocess.CompletedProcess(args, 0, b"src/a.py\n", b"")
        return subprocess.CompletedProcess(args, 0, b"", b"")

    def fake_status(*_args, **_kwargs):
        return subprocess.CompletedProcess(
            [], 0, " R old.py -> tests/new.py\n?? tests/extra.py\n", ""
        )

    monkeypatch.setattr(local_verify, "_git", fake_git)
    monkeypatch.setattr(local_verify.subprocess, "run", fake_status)
    assert local_verify._changed_paths(worktree, "main") == [
        "src/a.py",
        "tests/extra.py",
        "tests/new.py",
    ]
    assert local_verify._copy_candidate_paths(
        worktree, destination, ["tests/new.py", "missing.py"]
    ) == ["tests/new.py"]
    assert (destination / "tests" / "new.py").read_text() == "x = 1\n"
    (worktree / "tests" / "nested").mkdir()
    (worktree / "tests" / "nested" / "extra.py").write_text("nested = True\n")
    assert local_verify._copy_candidate_paths(worktree, destination, ["tests"]) == ["tests"]
    assert (destination / "tests" / "nested" / "extra.py").read_text() == "nested = True\n"


def test_verify_reports_runner_errors_without_calling_the_overlay(monkeypatch, tmp_path):
    def forbid_overlay(*_args, **_kwargs):
        raise AssertionError("runner errors must not extract the base or copy candidate paths")

    monkeypatch.setattr(local_verify, "_extract_base", forbid_overlay)
    monkeypatch.setattr(local_verify, "_copy_candidate_paths", forbid_overlay)
    monkeypatch.setattr(local_verify, "_changed_paths", lambda *_args: ["tests/test_feature.py"])
    monkeypatch.setattr(
        local_verify,
        "_run",
        lambda *_args: {"ok": False, "returncode": 1, "stdout_tail": "1 passed", "stderr_tail": ""},
    )
    monkeypatch.setattr(
        local_verify,
        "_pytest_failure_cause",
        lambda _run: {"test_failure": False, "cause": "coverage floor", "remedy": "use --no-cov"},
    )
    result = local_verify.verify(tmp_path, test_cmd="pytest tests/test_feature.py")
    assert result["verdict"] == "ERROR"
    assert result["reason"] == "coverage floor"
    assert result["red"] is None


def test_verify_marks_a_red_overlay_invalid_when_candidate_test_was_not_copied(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(local_verify, "_changed_paths", lambda *_args: ["tests/test_feature.py"])
    runs = iter(
        [
            {"ok": True, "returncode": 0, "stdout_tail": "green", "stderr_tail": ""},
            {"ok": False, "returncode": 1, "stdout_tail": "red", "stderr_tail": ""},
        ]
    )
    monkeypatch.setattr(local_verify, "_run", lambda *_args: next(runs))
    monkeypatch.setattr(local_verify, "_extract_base", lambda *_args: None)
    monkeypatch.setattr(local_verify, "_copy_candidate_paths", lambda *_args: [])
    monkeypatch.setattr(
        local_verify,
        "_analyse_nodes",
        lambda *_args: {"verdict": "PASS", "hollow_nodes": [], "counts": {"nodes": 1}},
    )
    result = local_verify.verify(tmp_path, test_cmd="pytest tests/test_feature.py")
    assert result["verdict"] == "PASS"
    assert result["demonstration_valid"] is False
    assert "NOT A VALID DEMONSTRATION" in result["reason"]


_GATED = {
    "ok": False,
    "returncode": 1,
    "stdout_tail": (
        "FAIL Required test coverage of 80% not reached. Total coverage: 12.00%\n"
        "============================== 3 passed in 0.40s ==============================\n"
    ),
    "stderr_tail": "",
}
_GREEN = {"ok": True, "returncode": 0, "stdout_tail": "== 3 passed in 0.1s ==", "stderr_tail": ""}
_RED = {"ok": False, "returncode": 1, "stdout_tail": "== 3 failed in 0.1s ==", "stderr_tail": ""}


def _scripted_runs(monkeypatch, *runs):
    calls = []
    queue = iter(runs)

    def fake_run(cmd, cwd, _timeout):
        calls.append((cmd, Path(cwd)))
        return dict(next(queue))

    monkeypatch.setattr(local_verify, "_run", fake_run)
    # a source change beside the test: a test-only change would be NOT_APPLICABLE (2026-12-12)
    monkeypatch.setattr(
        local_verify, "_changed_paths", lambda *_args: ["feature.py", "tests/test_feature.py"]
    )
    monkeypatch.setattr(local_verify, "_extract_base", lambda *_args: None)
    monkeypatch.setattr(
        local_verify, "_copy_candidate_paths", lambda *_args: ["tests/test_feature.py"]
    )
    seen_probe = []

    def fake_nodes(_root, cmd, *_args):
        seen_probe.append(cmd)
        return {"verdict": "PASS", "hollow_nodes": [], "counts": {"nodes": 3}}

    monkeypatch.setattr(local_verify, "_analyse_nodes", fake_nodes)
    return calls, seen_probe


def test_verify_applies_no_cov_when_only_the_coverage_gate_fails_green(monkeypatch, tmp_path):
    # stranske/Ready#683: every named test passed, `fail_under = 80` fired on the narrowed run,
    # and the remedy was named in the record but never applied, so delivery said no_winner.
    calls, probe = _scripted_runs(monkeypatch, _GATED, _GREEN, _RED)
    result = local_verify.verify(tmp_path, test_cmd="pytest tests/test_feature.py")
    assert [cmd for cmd, _ in calls] == [
        "pytest tests/test_feature.py",
        "pytest tests/test_feature.py --no-cov",
        "pytest tests/test_feature.py --no-cov",
    ]
    assert result["verdict"] == "PASS" and result["ok"] is True
    assert result["coverage_gate"]["green"]["returncode"] == 1
    assert result["coverage_gate"]["red"] is None
    assert "--no-cov" in result["reason"]
    assert probe == ["pytest tests/test_feature.py --no-cov"]


def test_a_gate_firing_only_on_the_base_is_not_a_discriminating_failure(monkeypatch, tmp_path):
    # Green clears the gate, the base run trips it with every test passing. Read as a red, that
    # would be a false PASS for a hollow test; re-run without the gate, it is FAIL_HOLLOW.
    calls, _probe = _scripted_runs(monkeypatch, _GREEN, _GATED, _GREEN)
    result = local_verify.verify(tmp_path, test_cmd="python -m pytest tests/test_feature.py")
    assert [cmd for cmd, _ in calls][1:] == [
        "python -m pytest tests/test_feature.py",
        "python -m pytest tests/test_feature.py --no-cov",
    ]
    assert result["verdict"] == "FAIL_HOLLOW" and result["ok"] is False
    assert result["coverage_gate"]["green"] is None
    assert result["coverage_gate"]["red"]["returncode"] == 1


def test_a_real_failure_beside_the_coverage_marker_is_never_retried(monkeypatch, tmp_path):
    failing = dict(
        _GATED, stdout_tail=_GATED["stdout_tail"].replace("3 passed", "1 failed, 2 passed")
    )
    calls, _probe = _scripted_runs(monkeypatch, failing)
    result = local_verify.verify(tmp_path, test_cmd="pytest tests/test_feature.py")
    assert len(calls) == 1
    assert result["verdict"] == "FAIL_BROKEN"


@pytest.mark.parametrize(
    "command",
    ["npm test -- tests/test_feature.py", "pytest tests/test_feature.py --no-cov"],
)
def test_the_retry_is_only_for_a_pytest_command_not_already_ungated(monkeypatch, tmp_path, command):
    calls, _probe = _scripted_runs(monkeypatch, _GATED)
    result = local_verify.verify(tmp_path, test_cmd=command)
    assert len(calls) == 1
    assert result["verdict"] == "ERROR"
    assert result["coverage_gate"] == {"green": None, "red": None}


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("pytest tests/t.py", True),
        ("/repo/.venv/bin/pytest tests/t.py", True),
        ("python3 -m pytest tests/t.py", True),
        ("/repo/.venv/bin/python -m pytest tests/t.py", True),
        ("uv run pytest tests/t.py", True),
        ("npm test -- tests/t.py", False),
        ("bash -c 'pytest tests/t.py'", False),
        ("pytest 'unterminated", False),
        ("", False),
    ],
)
def test_is_pytest_command(command, expected):
    assert local_verify._is_pytest_command(command) is expected


@pytest.mark.parametrize("returncode", [None, 2, 4])
def test_a_base_retry_that_never_finished_is_not_a_pass(monkeypatch, tmp_path, returncode):
    stopped = {"ok": False, "returncode": returncode, "stdout_tail": "", "stderr_tail": "stopped"}
    _calls, _probe = _scripted_runs(monkeypatch, _GREEN, _GATED, stopped)
    result = local_verify.verify(tmp_path, test_cmd="pytest tests/test_feature.py")
    assert result["verdict"] == "ERROR" and result["ok"] is False
    assert "did not complete" in result["error"]
    assert result["coverage_gate"]["red"]["returncode"] == 1


def test_no_cov_goes_before_a_double_dash_terminator(monkeypatch, tmp_path):
    calls, _probe = _scripted_runs(monkeypatch, _GATED, _GREEN, _RED)
    result = local_verify.verify(tmp_path, test_cmd="pytest -q -- tests/test_feature.py")
    assert calls[1][0] == "pytest -q --no-cov -- tests/test_feature.py"
    assert result["verdict"] == "PASS"
