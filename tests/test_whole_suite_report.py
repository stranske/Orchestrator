"""Tests for scripts/whole_suite_report.py and the whole-suite.yml alert job (#2176)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
import yaml  # type: ignore[import-untyped]

import env_prereq
import issue_readiness
import paths

if TYPE_CHECKING:
    from scripts import whole_suite_report as wsr


def _load_wsr() -> Any:
    """Import scripts.whole_suite_report lazily so base-archive replay fails in test execution."""
    import importlib

    return importlib.import_module("scripts.whole_suite_report")


class FakeBackend:
    """In-memory GitHub backend recording every issue mutation."""

    def __init__(self, *, completed_runs: dict[int, int] | None = None) -> None:
        self.issues: dict[int, wsr.IssueRecord] = {}
        self.comments: dict[int, list[str]] = {}
        self.opened: list[int] = []
        self.updated: list[int] = []
        self.closed: list[int] = []
        # Map run_id -> run_number for completed main runs.
        self.completed_runs: dict[int, int] = dict(completed_runs or {})
        self._next_number = 1

    def list_matching_issues(self, title: str) -> list[wsr.IssueRecord]:
        return [issue for _, issue in sorted(self.issues.items()) if issue.title == title]

    def latest_completed_run_number(self, *, exclude_run_id: int) -> int | None:
        numbers = [num for run_id, num in self.completed_runs.items() if run_id != exclude_run_id]
        return max(numbers) if numbers else None

    def create_issue(self, *, title: str, body: str, labels: Sequence[str]) -> wsr.IssueRecord:
        wsr = _load_wsr()
        number = self._next_number
        self._next_number += 1
        record = wsr.IssueRecord(
            number=number,
            title=title,
            state="open",
            body=body,
            labels=tuple(labels),
            author_login=wsr.REPORTER_BOT_LOGIN,
        )
        self.issues[number] = record
        self.opened.append(number)
        return record

    def update_issue(self, number: int, *, body: str) -> wsr.IssueRecord:
        wsr = _load_wsr()
        existing = self.issues[number]
        updated = wsr.IssueRecord(
            number=existing.number,
            title=existing.title,
            state=existing.state,
            body=body,
            labels=existing.labels,
            author_login=existing.author_login,
        )
        self.issues[number] = updated
        self.updated.append(number)
        return updated

    def close_issue(self, number: int, *, comment: str, body: str) -> wsr.IssueRecord:
        wsr = _load_wsr()
        existing = self.issues[number]
        self.comments.setdefault(number, []).append(comment)
        closed = wsr.IssueRecord(
            number=existing.number,
            title=existing.title,
            state="closed",
            body=body,
            labels=existing.labels,
            author_login=existing.author_login,
        )
        self.issues[number] = closed
        self.closed.append(number)
        return closed


def _load_issue_format_guard() -> Any:
    guard_path = paths.REPO_ROOT / ".github" / "scripts" / "issue_format.py"
    name = "whole_suite_report_test_issue_format"
    spec = importlib.util.spec_from_file_location(name, guard_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _red_ctx(
    *,
    run_number: int,
    run_id: int,
    sha: str,
    failed_314: tuple[str, ...] = (),
    failed_315: tuple[str, ...] = (),
    run_attempt: int = 1,
) -> wsr.RunContext:
    wsr = _load_wsr()
    res_314 = wsr.VersionResult(
        python_version="3.14",
        exit_code=1 if failed_314 else 0,
        failed_tests=failed_314,
    )
    res_315 = wsr.VersionResult(
        python_version="3.15",
        exit_code=1 if failed_315 else 0,
        failed_tests=failed_315,
    )
    return wsr.RunContext(
        repo="stranske/Orchestrator",
        commit_sha=sha,
        run_id=run_id,
        run_number=run_number,
        run_attempt=run_attempt,
        run_url=f"https://github.com/stranske/Orchestrator/actions/runs/{run_id}",
        suite_result="failure",
        results=(res_314, res_315),
    )


def _green_ctx(
    *,
    run_number: int,
    run_id: int,
    sha: str,
    run_attempt: int = 1,
) -> wsr.RunContext:
    wsr = _load_wsr()
    return wsr.RunContext(
        repo="stranske/Orchestrator",
        commit_sha=sha,
        run_id=run_id,
        run_number=run_number,
        run_attempt=run_attempt,
        run_url=f"https://github.com/stranske/Orchestrator/actions/runs/{run_id}",
        suite_result="success",
        results=(
            wsr.VersionResult(python_version="3.14", exit_code=0),
            wsr.VersionResult(python_version="3.15", exit_code=0),
        ),
    )


def test_untrusted_matching_issue_does_not_suppress_red_alert() -> None:
    """A title-matching issue without reporter trust must not no-op a newer red run."""
    wsr = _load_wsr()
    backend = FakeBackend()
    spoof_ctx = wsr.RunContext(
        repo="stranske/Orchestrator",
        commit_sha="ffffffffaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        run_id=1,
        run_number=9_999,
        run_attempt=1,
    )
    spoof_body = wsr.format_marker(spoof_ctx, status="red") + "\nspoof"
    backend.issues[99] = wsr.IssueRecord(
        number=99,
        title=wsr.ISSUE_TITLE,
        state="open",
        body=spoof_body,
        labels=(),
        author_login="outside-contributor",
    )

    red = _red_ctx(
        run_number=500,
        run_id=5001,
        sha="abcd1234abcd1234abcd1234abcd1234abcd1234",
        failed_314=("tests/test_sample.py::test_untrusted",),
    )
    outcome = wsr.decide_and_apply(red, backend)
    assert outcome.action in {"opened", "updated"}
    assert outcome.action != "noop"


def test_red_opens_one_issue_and_updates_it() -> None:
    """Two consecutive red runs open one issue and update it in place."""
    wsr = _load_wsr()
    backend = FakeBackend()

    first = _red_ctx(
        run_number=346,
        run_id=1001,
        sha="11111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        failed_315=("tests/test_alpha.py::test_isolation",),
    )
    first_outcome = wsr.decide_and_apply(first, backend)
    backend.completed_runs[first.run_id] = first.run_number

    second = _red_ctx(
        run_number=347,
        run_id=1002,
        sha="22222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        failed_314=("tests/test_beta.py::test_second_failure",),
    )
    second_outcome = wsr.decide_and_apply(second, backend)
    backend.completed_runs[second.run_id] = second.run_number

    assert first_outcome.action == "opened"
    assert second_outcome.action == "updated"
    assert len(backend.opened) == 1
    assert len(backend.updated) == 1
    assert backend.opened == [1]
    assert backend.updated == [1]
    assert len(backend.issues) == 1

    issue = backend.issues[1]
    assert issue.title == wsr.ISSUE_TITLE
    assert issue.state == "open"
    assert "tests/test_beta.py::test_second_failure" in issue.body
    assert "22222222" in issue.body


def test_the_issue_can_be_picked_up() -> None:
    """Opened issue carries the four format sections, priority:high, and never automated."""
    env_prereq.require(env_prereq.repo_files_absent(".github/scripts"))
    wsr = _load_wsr()
    backend = FakeBackend()

    ctx = _red_ctx(
        run_number=350,
        run_id=2001,
        sha="33333333cccccccccccccccccccccccccccccccc",
        failed_314=("tests/test_whole_suite_report.py::test_red_opens_one_issue_and_updates_it",),
    )
    outcome = wsr.decide_and_apply(ctx, backend)
    assert outcome.action == "opened"
    assert outcome.issue_number == 1

    issue = backend.issues[1]
    assert "priority:high" in issue.labels
    assert "automated" not in issue.labels

    for heading in ("## Why", "## Tasks", "## Acceptance Criteria", "## Non-Goals"):
        assert heading in issue.body, f"missing required opener section {heading}"

    guard = _load_issue_format_guard()
    report = guard.validate(issue.body, repo_root=paths.REPO_ROOT)
    assert report.ok, report.as_markdown()
    assert not report.problems, report.problems

    readiness = issue_readiness.classify_issue(
        {
            "number": issue.number,
            "title": issue.title,
            "body": issue.body,
            "labels": [{"name": lbl} for lbl in issue.labels],
            "state": issue.state,
        }
    )
    assert readiness["verdict"] == "auto_ready", readiness


def test_green_closes_it() -> None:
    """Green closes open issue with commit, no-ops when absent, and blocks older red runs."""
    wsr = _load_wsr()
    backend = FakeBackend()

    red_1 = _red_ctx(
        run_number=400,
        run_id=3001,
        sha="aaaa000011111111111111111111111111111111",
        failed_314=("tests/test_sample.py::test_one",),
    )
    assert wsr.decide_and_apply(red_1, backend).action == "opened"
    backend.completed_runs[red_1.run_id] = red_1.run_number

    green_sha = "bbbb111122222222222222222222222222222222"
    green_1 = _green_ctx(run_number=401, run_id=3002, sha=green_sha)
    close_outcome = wsr.decide_and_apply(green_1, backend)
    backend.completed_runs[green_1.run_id] = green_1.run_number

    assert close_outcome.action == "closed"
    assert backend.closed == [1]
    assert backend.issues[1].state == "closed"
    assert any(green_sha in comment for comment in backend.comments[1])

    # Green with no open issue does nothing.
    green_2 = _green_ctx(
        run_number=402,
        run_id=3003,
        sha="cccc222233333333333333333333333333333333",
    )
    noop_green = wsr.decide_and_apply(green_2, backend)
    backend.completed_runs[green_2.run_id] = green_2.run_number
    assert noop_green.action == "noop"
    assert backend.opened == [1]
    assert backend.closed == [1]

    # An older red run arriving after the newer green one opens nothing.
    older_red = _red_ctx(
        run_number=399,
        run_id=2999,
        sha="99990000aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        failed_315=("tests/test_sample.py::test_stale",),
    )
    stale_outcome = wsr.decide_and_apply(older_red, backend)
    assert stale_outcome.action == "noop"
    assert backend.opened == [1]
    assert len(backend.issues) == 1
    assert backend.issues[1].state == "closed"

    # Even with no prior issues at all, an older red run after a newer completed green run opens nothing.
    clean_backend = FakeBackend(completed_runs={4002: 500})
    stale_without_issue = wsr.decide_and_apply(
        _red_ctx(
            run_number=499,
            run_id=4001,
            sha="88880000bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            failed_314=("tests/test_sample.py::test_old",),
        ),
        clean_backend,
    )
    assert stale_without_issue.action == "noop"
    assert clean_backend.opened == []
    assert clean_backend.issues == {}


def test_extract_failures_and_load_results_dir(tmp_path: Path) -> None:
    """`extract` parses pytest and selftest failures into JSON artifacts loaded by `report`."""
    wsr = _load_wsr()
    log_file = tmp_path / "whole-suite.txt"
    log_file.write_text(
        "\n".join(
            [
                "  PROBLEMS:",
                "    - 3 pytest failure(s)/error(s)",
                "    selftest router: assertion failed",
                "",
                "  pytest failures (3):",
                "    FAILED tests/test_one.py::test_a - assert 1 == 2",
                "    FAILED tests/test_one.py::test_param[left - right] - AssertionError: mismatch",
                "    ERROR tests/test_two.py::test_b - RuntimeError: boom",
                "",
                "  pytest tail:",
                "    2 failed, 1 error, 10 passed in 5.00s",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    artifact_dir = tmp_path / "artifacts"
    out_314 = artifact_dir / "whole-suite-result-3.14.json"
    out_315 = artifact_dir / "whole-suite-result-3.15.json"

    assert (
        wsr.main(
            [
                "extract",
                "--python-version",
                "3.14",
                "--exit-code",
                "1",
                "--log",
                str(log_file),
                "--output",
                str(out_314),
            ]
        )
        == 0
    )
    out_315.write_text(
        json.dumps({"python_version": "3.15", "exit_code": 0, "failed_tests": [], "problems": []}),
        encoding="utf-8",
    )

    loaded = wsr.load_results_dir(artifact_dir)
    assert len(loaded) == 2
    assert loaded[0].python_version == "3.14"
    assert loaded[0].is_red is True
    assert loaded[0].failed_tests == (
        "src/router.py --selftest",
        "tests/test_one.py::test_a",
        "tests/test_one.py::test_param[left - right]",
        "tests/test_two.py::test_b",
    )
    assert loaded[1].python_version == "3.15"
    assert loaded[1].is_red is False

    ctx = wsr.RunContext(
        repo="stranske/Orchestrator",
        commit_sha="abcd1234" * 5,
        run_id=55,
        run_number=55,
        suite_result="failure",
        results=loaded,
    )
    assert ctx.is_red is True


def test_missing_leg_artifact_reports_matrix_failure() -> None:
    """When one leg is green and the other fails before artifact upload, the body explains why."""
    env_prereq.require(env_prereq.repo_files_absent(".github/scripts"))
    wsr = _load_wsr()
    ctx = wsr.RunContext(
        repo="stranske/Orchestrator",
        commit_sha="eeee000011111111111111111111111111111111",
        run_id=56,
        run_number=56,
        suite_result="failure",
        results=(wsr.VersionResult(python_version="3.14", exit_code=0),),
    )
    assert ctx.is_red is True
    body = wsr.render_issue_body(ctx)
    assert "Python `3.14`: green (exit 0)" in body
    assert "at least one leg failed before uploading a result artifact" in body
    guard = _load_issue_format_guard()
    report = guard.validate(body, repo_root=paths.REPO_ROOT)
    assert report.ok, report.as_markdown()


def test_rerun_of_same_run_number_can_close_when_attempt_increases() -> None:
    """A newer attempt on the same run_number closes an issue opened by attempt 1."""
    wsr = _load_wsr()
    backend = FakeBackend()
    first = _red_ctx(
        run_number=410,
        run_id=9001,
        run_attempt=1,
        sha="dddd000011111111111111111111111111111111",
        failed_314=("tests/test_flake.py::test_timing",),
    )
    assert wsr.decide_and_apply(first, backend).action == "opened"

    rerun_green = _green_ctx(
        run_number=410,
        run_id=9001,
        run_attempt=2,
        sha="dddd000011111111111111111111111111111111",
    )
    assert wsr.decide_and_apply(rerun_green, backend).action == "closed"
    assert backend.issues[1].state == "closed"


def test_stale_red_artifacts_do_not_block_close_when_suite_success() -> None:
    """Stale red artifacts from a prior attempt do not block close when the matrix reports success."""
    wsr = _load_wsr()
    backend = FakeBackend()
    first = _red_ctx(
        run_number=420,
        run_id=9201,
        run_attempt=1,
        sha="ffff000011111111111111111111111111111111",
        failed_314=("tests/test_stale.py::test_old_failure",),
    )
    assert wsr.decide_and_apply(first, backend).action == "opened"

    rerun_success_stale = wsr.RunContext(
        repo="stranske/Orchestrator",
        commit_sha="ffff000011111111111111111111111111111111",
        run_id=9201,
        run_number=420,
        run_attempt=2,
        run_url="https://github.com/stranske/Orchestrator/actions/runs/9201",
        suite_result="success",
        results=(
            wsr.VersionResult(
                python_version="3.14",
                exit_code=1,
                failed_tests=("tests/test_stale.py::test_old_failure",),
            ),
            wsr.VersionResult(python_version="3.15", exit_code=0),
        ),
    )
    assert rerun_success_stale.is_red is False
    outcome = wsr.decide_and_apply(rerun_success_stale, backend)
    assert outcome.action == "closed"
    assert backend.issues[1].state == "closed"


def test_whole_suite_workflow_report_job_contract() -> None:
    """whole-suite.yml waits for both Python legs and scopes issues: write to report only."""
    env_prereq.require(env_prereq.repo_files_absent(".github/workflows"))
    workflow = yaml.safe_load(
        (paths.REPO_ROOT / ".github" / "workflows" / "whole-suite.yml").read_text(encoding="utf-8")
    )
    assert workflow["permissions"] == {"contents": "read"}
    suite_job = workflow["jobs"]["whole-suite"]
    assert "permissions" not in suite_job
    assert suite_job["strategy"]["fail-fast"] is False
    assert len(suite_job["strategy"]["matrix"]["python-version"]) >= 2
    assert any(
        str(step.get("uses", "")).startswith("actions/upload-artifact@")
        for step in suite_job["steps"]
    )

    report_job = workflow["jobs"]["report"]
    assert report_job["needs"] == "whole-suite"
    assert "refs/heads/main" in str(report_job["if"])
    assert report_job["permissions"]["issues"] == "write"
    assert report_job["permissions"]["contents"] == "read"
    assert any(
        str(step.get("uses", "")).startswith("actions/download-artifact@")
        for step in report_job["steps"]
    )
    assert any(
        "scripts/whole_suite_report.py" in str(step.get("run", "")) for step in report_job["steps"]
    )


def test_strip_pytest_failure_detail_handles_brackets_in_reason() -> None:
    """Bracket-bearing assertion details do not leak into extracted node IDs or repro commands."""
    wsr = _load_wsr()
    log_text = "\n".join(
        [
            "  PROBLEMS:",
            "    - 3 pytest failure(s)/error(s)",
            "",
            "  pytest failures (3):",
            "    FAILED tests/test_one.py::test_list - AssertionError: assert [1] == [2]",
            "    FAILED tests/test_one.py::test_param[left - right] - AssertionError: assert [1] == [2]",
            "    FAILED tests/test_one.py::test_nested[[a] - [b]] - AssertionError: [c]",
            "",
            "  pytest tail:",
            "    3 failed in 1.00s",
        ]
    )
    failed_tests, _ = wsr.extract_failures_from_log(log_text)
    assert failed_tests == (
        "tests/test_one.py::test_list",
        "tests/test_one.py::test_param[left - right]",
        "tests/test_one.py::test_nested[[a] - [b]]",
    )

    ctx = _red_ctx(
        run_number=412,
        run_id=9102,
        sha="eeee111122223333444455556666777788889999",
        failed_314=(
            "tests/test_one.py::test_list",
            "tests/test_one.py::test_param[left - right]",
        ),
    )
    body = wsr.render_issue_body(ctx)
    assert (
        "`pytest tests/test_one.py::test_list 'tests/test_one.py::test_param[left - right]'`"
        in body
    )


def test_extract_failure_preserves_suite_exit_code_and_summary(tmp_path: Path) -> None:
    """An extract I/O error warns and still writes the summary, annotations, and real rc."""
    env_prereq.require(env_prereq.repo_files_absent(".github/workflows"))
    workflow = yaml.safe_load(
        (paths.REPO_ROOT / ".github" / "workflows" / "whole-suite.yml").read_text(encoding="utf-8")
    )
    suite_steps = workflow["jobs"]["whole-suite"]["steps"]
    run_step = next(
        step
        for step in suite_steps
        if step.get("name") == "Run the whole suite and name any failing test"
    )
    script = str(run_step["run"]).replace("${{ matrix.python-version }}", "3.14")

    workdir = tmp_path / "repo"
    (workdir / "src").mkdir(parents=True)
    (workdir / "scripts").mkdir(parents=True)
    (workdir / "src" / "verify.py").write_text(
        "\n".join(
            [
                "import sys",
                'print("  PROBLEMS:")',
                'print("    - 1 pytest failure(s)/error(s)")',
                'print("")',
                'print("  pytest failures (1):")',
                'print("    FAILED tests/test_alpha.py::test_real - assert 1 == 2")',
                "sys.exit(7)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    real_report_script = (paths.REPO_ROOT / "scripts" / "whole_suite_report.py").read_text(
        encoding="utf-8"
    )
    (workdir / "scripts" / "whole_suite_report.py").write_text(
        real_report_script,
        encoding="utf-8",
    )

    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    # Force an OSError (IsADirectoryError) when extract tries to write the result JSON file.
    (runner_temp / "whole-suite-result-3.14.json").mkdir()
    summary_file = tmp_path / "summary.md"
    summary_file.write_text("", encoding="utf-8")
    env = {
        "PATH": os.pathsep.join(
            [str(Path(sys.executable).parent), os.environ.get("PATH", "/usr/bin:/bin")]
        ),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_SHA": "abcdef1234567890abcdef1234567890abcdef12",
        "GITHUB_STEP_SUMMARY": str(summary_file),
        "ORCH_STATE_DIR": str(tmp_path / "orch-state"),
        "ORCH_LOCAL_RUNTIME": str(tmp_path / "orch-runtime"),
    }
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 7, proc.stdout + proc.stderr
    assert "::warning::whole_suite_report.py extract failed to write" in proc.stdout
    assert (
        "::error title=whole-suite-only failure::FAILED tests/test_alpha.py::test_real - assert 1 == 2"
        in proc.stdout
    )
    summary_text = summary_file.read_text(encoding="utf-8")
    assert "Whole suite on abcdef12, Python 3.14: exit 7" in summary_text
    assert "PROBLEMS:" in summary_text
    assert "FAILED tests/test_alpha.py::test_real" in summary_text


def test_extract_unreadable_log_still_writes_exit_code_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When reading the verify log fails, extract warns and still writes the exit-code artifact."""
    wsr = _load_wsr()
    log_file = tmp_path / "whole-suite.txt"
    log_file.write_text("placeholder", encoding="utf-8")
    out_file = tmp_path / "result-3.15.json"

    real_read_text = Path.read_text

    def failing_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == log_file:
            raise PermissionError("log unreadable")
        return real_read_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", failing_read_text)
    rc = wsr.main(
        [
            "extract",
            "--python-version",
            "3.15",
            "--exit-code",
            "3",
            "--log",
            str(log_file),
            "--output",
            str(out_file),
        ]
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "::warning::whole_suite_report.py extract failed to read log" in captured.out
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["python_version"] == "3.15"
    assert payload["exit_code"] == 3
    assert any("log unreadable" in item for item in payload["problems"])


def test_gh_cli_backend_filters_prs_and_completed_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GhCliBackend ignores PR entries, excludes the current run, and skips cancelled runs."""
    wsr = _load_wsr()
    calls: list[tuple[list[str], str | None]] = []
    trusted_marker = wsr.format_marker(
        wsr.RunContext(
            repo="stranske/Orchestrator",
            commit_sha="a" * 40,
            run_id=1,
            run_number=10,
            run_attempt=1,
        ),
        status="red",
    )
    bot_user = {"login": wsr.REPORTER_BOT_LOGIN}

    def fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        capture_output: bool = True,
        text: bool = True,
        check: bool = False,
        timeout: int = 60,
    ) -> subprocess.CompletedProcess[str]:
        calls.append((cmd, input))
        cmd_text = " ".join(cmd)
        endpoint = cmd[-1] if "--input" not in cmd else cmd[cmd.index("--input") - 1]
        if "state=open" in cmd_text:
            assert "labels=priority%3Ahigh" in cmd_text
            payload: Any = [
                [
                    {
                        "number": 10,
                        "title": wsr.ISSUE_TITLE,
                        "state": "open",
                        "body": f"{trusted_marker}\nopen body",
                        "labels": [{"name": "priority:high"}],
                        "user": bot_user,
                    },
                    {
                        "number": 11,
                        "title": wsr.ISSUE_TITLE,
                        "state": "open",
                        "body": "pr body",
                        "labels": [{"name": "priority:high"}],
                        "user": bot_user,
                        "pull_request": {"url": "https://example.invalid/pr/11"},
                    },
                    {
                        "number": 12,
                        "title": wsr.ISSUE_TITLE,
                        "state": "open",
                        "body": f"{trusted_marker}\nuntitled spoof",
                        "labels": [{"name": "priority:high"}],
                        "user": {"login": "outside-contributor"},
                    },
                ]
            ]
        elif "state=closed" in endpoint:
            payload = [
                {
                    "number": 9,
                    "title": wsr.ISSUE_TITLE,
                    "state": "closed",
                    "body": f"{trusted_marker}\nclosed body",
                    "labels": [{"name": "priority:high"}],
                    "user": bot_user,
                }
            ]
        elif "/actions/workflows/whole-suite.yml/runs" in endpoint:
            payload = {
                "workflow_runs": [
                    {"id": 999, "run_number": 500, "conclusion": "success"},
                    {"id": 998, "run_number": 499, "conclusion": "cancelled"},
                    {"id": 997, "run_number": 498, "conclusion": "failure"},
                ]
            }
        else:
            payload = {
                "number": 10,
                "title": wsr.ISSUE_TITLE,
                "state": "closed",
                "body": "updated",
                "labels": [{"name": "priority:high"}],
            }
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    backend = wsr.GhCliBackend("stranske/Orchestrator")

    issues = backend.list_matching_issues(wsr.ISSUE_TITLE)
    assert [issue.number for issue in issues] == [9, 10]
    assert backend.latest_completed_run_number(exclude_run_id=999) == 498
    assert backend.latest_completed_run_number(exclude_run_id=1) == 500
    assert len(calls) == 4
