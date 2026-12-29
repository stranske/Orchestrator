#!/usr/bin/env python3
"""Open, update, or close the single main whole-suite alert issue.

Why this exists: `.github/workflows/whole-suite.yml` runs the full suite in one
pytest process per xdist worker on `main` across the configured Python matrix.
A red run previously ended only with a job summary and error annotations, so
nobody was notified and the opener could never pick it up.

This script is the single decision point invoked by the `report` job after all
matrix legs finish:

- On red (any Python leg red, or the matrix job result is not `success`):
  open one issue with a fixed title naming the failing tests, or update it when
  it is already open. The issue carries the four AGENT_ISSUE_FORMAT sections
  (`## Why`, `## Tasks`, `## Acceptance Criteria`, `## Non-Goals`) and the
  `priority:high` label, and never the `automated` label so the opener can pick
  it up.
- On green (all Python legs green and matrix job result is `success`):
  close the open alert issue with a comment naming the commit that turned it
  green, or do nothing when no alert issue is open.
- Out-of-order / stale runs:
  do nothing when a newer run has already reported (whether observed via the
  recorded run marker on matching open/closed issues or via a newer completed
  `whole-suite.yml` run on `main`).

Pure Python stdlib so the workflow `report` job runs without `pip install`.
"""

from __future__ import annotations

import argparse
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

ISSUE_TITLE = "Whole test suite is red on main"
ISSUE_LABELS: tuple[str, ...] = ("priority:high",)
REPORTER_BOT_LOGIN = "github-actions[bot]"
WORKFLOW_FILE = "whole-suite.yml"
MARKER_PREFIX = "<!-- whole-suite-report:"
MARKER_SUFFIX = "-->"
_MARKER_RE = re.compile(r"<!--\s*whole-suite-report:\s*(\{.*?\})\s*-->", re.DOTALL)
_PYTEST_FAILURE_RE = re.compile(r"^\s*(FAILED|ERROR)\s+(.+?)\s*$")
_SELFTEST_FAILURE_RE = re.compile(r"^\s*selftest\s+([^\s:]+)\s*:\s*(.*)$")
_MAX_TESTS_IN_BODY = 30
_MAX_TESTS_IN_CMD = 3


def _strip_pytest_failure_detail(raw: str) -> str:
    """Strip trailing `` - <reason>`` without truncating parametrized ``[...]`` node IDs."""
    text = raw.strip()
    depth = 0
    for idx, ch in enumerate(text):
        if ch == "[":
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
        elif depth == 0 and text.startswith(" - ", idx):
            return text[:idx].strip()
    return text


@dataclass(frozen=True)
class VersionResult:
    """Result captured from one Python version leg of `whole-suite.yml`."""

    python_version: str
    exit_code: int
    failed_tests: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()

    @property
    def is_red(self) -> bool:
        return self.exit_code != 0 or bool(self.failed_tests)

    def to_dict(self) -> dict[str, Any]:
        return {
            "python_version": self.python_version,
            "exit_code": self.exit_code,
            "failed_tests": list(self.failed_tests),
            "problems": list(self.problems),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> VersionResult:
        return cls(
            python_version=str(data.get("python_version") or "unknown"),
            exit_code=int(data.get("exit_code", 1)),
            failed_tests=tuple(str(item) for item in (data.get("failed_tests") or ())),
            problems=tuple(str(item) for item in (data.get("problems") or ())),
        )


@dataclass(frozen=True)
class RunContext:
    """Inputs describing one completed `whole-suite.yml` matrix execution on `main`."""

    repo: str
    commit_sha: str
    run_id: int
    run_number: int
    run_attempt: int = 1
    run_url: str = ""
    suite_result: str | None = None
    results: tuple[VersionResult, ...] = ()

    @property
    def order_key(self) -> tuple[int, int]:
        return (self.run_number, self.run_attempt)

    @property
    def is_red(self) -> bool:
        if self.suite_result == "success":
            return False
        if self.suite_result is not None and self.suite_result != "success":
            return True
        if not self.results:
            return self.suite_result != "success"
        return any(result.is_red for result in self.results)


@dataclass(frozen=True)
class IssueRecord:
    """Minimal representation of a GitHub issue."""

    number: int
    title: str
    state: str
    body: str
    labels: tuple[str, ...] = ()
    author_login: str | None = None


@dataclass(frozen=True)
class ReportAction:
    """Outcome of `decide_and_apply`."""

    action: str  # "opened" | "updated" | "closed" | "noop"
    reason: str
    issue_number: int | None = None


class IssueBackend(Protocol):
    """GitHub boundary injected into `decide_and_apply` for testing."""

    def list_matching_issues(self, title: str) -> list[IssueRecord]: ...

    def latest_completed_run_number(self, *, exclude_run_id: int) -> int | None: ...

    def create_issue(self, *, title: str, body: str, labels: Sequence[str]) -> IssueRecord: ...

    def update_issue(self, number: int, *, body: str) -> IssueRecord: ...

    def close_issue(self, number: int, *, comment: str, body: str) -> IssueRecord: ...


def extract_failures_from_log(log_text: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Extract failing test identifiers and summary problem lines from `verify.py` output."""
    failed_tests: list[str] = []
    seen_tests: set[str] = set()
    problems: list[str] = []
    seen_problems: set[str] = set()
    in_problems = False
    in_pytest_failures = False

    for line in log_text.splitlines():
        stripped = line.strip()
        if stripped == "PROBLEMS:":
            in_problems = True
            in_pytest_failures = False
            continue
        if stripped.startswith("pytest failures ("):
            in_pytest_failures = True
            in_problems = False
            continue
        if stripped.startswith(("pytest tail:", "floor gate:")):
            in_problems = False
            in_pytest_failures = False
            continue

        if in_pytest_failures or re.match(r"^    (FAILED|ERROR) ", line):
            match = _PYTEST_FAILURE_RE.match(line)
            if match:
                node_id = _strip_pytest_failure_detail(match.group(2))
                if node_id and node_id not in seen_tests:
                    seen_tests.add(node_id)
                    failed_tests.append(node_id)
                continue

        if in_problems:
            selftest = _SELFTEST_FAILURE_RE.match(line)
            if selftest:
                mod = selftest.group(1).strip()
                name = f"src/{mod}.py --selftest"
                if name not in seen_tests:
                    seen_tests.add(name)
                    failed_tests.append(name)
                detail = f"selftest {mod}: {selftest.group(2).strip()}".rstrip(": ")
                if detail not in seen_problems:
                    seen_problems.add(detail)
                    problems.append(detail)
                continue
            if stripped.startswith("- "):
                item = stripped[2:].strip()
                if item and item not in seen_problems:
                    seen_problems.add(item)
                    problems.append(item)

    return tuple(failed_tests), tuple(problems)


def load_results_dir(results_dir: Path) -> tuple[VersionResult, ...]:
    """Read all per-Python JSON result artifacts from `results_dir`."""
    if not results_dir.exists():
        return ()
    loaded: list[VersionResult] = []
    for path in sorted(results_dir.rglob("*.json")):
        if not path.is_file():
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            loaded.append(VersionResult.from_dict(payload))
    loaded.sort(key=lambda item: item.python_version)
    return tuple(loaded)


def format_marker(ctx: RunContext, *, status: str) -> str:
    payload = {
        "commit_sha": ctx.commit_sha,
        "run_attempt": ctx.run_attempt,
        "run_id": ctx.run_id,
        "run_number": ctx.run_number,
        "status": status,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return f"{MARKER_PREFIX} {encoded} {MARKER_SUFFIX}"


def parse_marker(body: str) -> dict[str, Any] | None:
    match = _MARKER_RE.search(body or "")
    if not match:
        return None
    try:
        parsed = json.loads(match.group(1))
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def parse_marker_order(body: str) -> tuple[int, int]:
    marker = parse_marker(body)
    if not marker:
        return (0, 0)
    try:
        return (int(marker.get("run_number", 0)), int(marker.get("run_attempt", 0)))
    except (TypeError, ValueError):
        return (0, 0)


def is_reporter_trusted_issue(issue: IssueRecord) -> bool:
    """True when an issue was created by the whole-suite report job, not a title mimic."""
    if not all(label in issue.labels for label in ISSUE_LABELS):
        return False
    if parse_marker(issue.body) is None:
        return False
    return issue.author_login == REPORTER_BOT_LOGIN


def _replace_marker(body: str, new_marker: str) -> str:
    if _MARKER_RE.search(body):
        return _MARKER_RE.sub(new_marker, body, count=1)
    return f"{new_marker}\n{body}"


def _collect_failing_tests_by_name(
    results: Sequence[VersionResult],
) -> list[tuple[str, tuple[str, ...]]]:
    by_test: dict[str, list[str]] = {}
    for result in sorted(results, key=lambda item: item.python_version):
        for test_name in result.failed_tests:
            versions = by_test.setdefault(test_name, [])
            if result.python_version not in versions:
                versions.append(result.python_version)
    return [(name, tuple(versions)) for name, versions in by_test.items()]


def render_issue_body(ctx: RunContext) -> str:
    """Render an AGENT_ISSUE_FORMAT body with the four sections required by the opener."""
    short_sha = ctx.commit_sha[:8]
    run_ref = f"run #{ctx.run_number}, attempt {ctx.run_attempt}"
    if ctx.run_url:
        run_ref = f"{run_ref}: {ctx.run_url}"

    matrix_lines: list[str] = []
    for result in sorted(ctx.results, key=lambda item: item.python_version):
        state = "red" if result.is_red else "green"
        matrix_lines.append(
            f"- Python `{result.python_version}`: {state} (exit {result.exit_code})"
        )
    if not matrix_lines:
        matrix_lines.append(
            f"- Matrix verdict: `{ctx.suite_result or 'failure'}` (no per-version result artifact uploaded)."
        )
    elif ctx.is_red and not any(result.is_red for result in ctx.results):
        matrix_lines.append(
            f"- Matrix verdict: `{ctx.suite_result or 'failure'}` "
            "(at least one leg failed before uploading a result artifact)."
        )

    failing_by_name = _collect_failing_tests_by_name(ctx.results)
    pytest_targets = [
        name.removeprefix("collecting ").strip()
        for name, _ in failing_by_name
        if not name.endswith(" --selftest")
    ]
    failing_lines: list[str] = []
    if failing_by_name:
        for name, versions in failing_by_name[:_MAX_TESTS_IN_BODY]:
            py_label = ", ".join(versions)
            failing_lines.append(f"- `{name}` (Python {py_label})")
        if len(failing_by_name) > _MAX_TESTS_IN_BODY:
            remaining = len(failing_by_name) - _MAX_TESTS_IN_BODY
            failing_lines.append(f"- ... and {remaining} more failing test(s) (see workflow run).")
    else:
        problems = [
            f"- Python `{res.python_version}`: {problem}"
            for res in sorted(ctx.results, key=lambda item: item.python_version)
            for problem in res.problems[:10]
        ]
        if problems:
            failing_lines.extend(problems)
        else:
            failing_lines.append(
                "- No pytest `FAILED`/`ERROR` lines were captured in the artifact; inspect the failed job log."
            )

    if pytest_targets:
        named_args = " ".join(shlex.quote(target) for target in pytest_targets[:_MAX_TESTS_IN_CMD])
        repro_cmd = f"`pytest {named_args}`"
        first_target = f"`{pytest_targets[0]}`"
        task_repro = (
            f"- [ ] Reproduce the failure in `.github/workflows/whole-suite.yml` locally using "
            f"`python3 src/verify.py --floor-may-lag` and {repro_cmd}."
        )
        task_fix = (
            f"- [ ] Fix the defect causing {first_target} (and any other test listed in `## Why`) "
            f"to fail under `python3 src/verify.py --floor-may-lag` without skipping or weakening assertions."
        )
        ac_named = (
            f"- [ ] {repro_cmd} passes and `python3 src/verify.py --floor-may-lag` exits 0 "
            "on the failing Python version(s)."
        )
        ac_break = (
            f"- [ ] Deliberate break, then revert: revert the fix locally, confirm {first_target} "
            "fails, restore the fix, and confirm it passes."
        )
    else:
        task_repro = (
            "- [ ] Inspect the failed `.github/workflows/whole-suite.yml` job log and reproduce "
            "the failure locally with `python3 src/verify.py --floor-may-lag`."
        )
        task_fix = (
            "- [ ] Fix the defect causing `src/verify.py` to exit non-zero in "
            "`.github/workflows/whole-suite.yml` without skipping or weakening assertions."
        )
        ac_named = "- [ ] `python3 src/verify.py --floor-may-lag` exits 0 on the failing Python version(s)."
        ac_break = (
            "- [ ] Deliberate break, then revert: revert the fix locally, confirm "
            "`python3 src/verify.py --floor-may-lag` fails on the same defect, restore the fix, "
            "and confirm it passes."
        )

    sections = [
        format_marker(ctx, status="red"),
        "## Why",
        "",
        f"`.github/workflows/whole-suite.yml` is red on `main` at commit `{short_sha}` ({run_ref}).",
        "When PR shards in `.github/workflows/ci.yml` pass while `src/verify.py --floor-may-lag` "
        "fails here, the cause is usually a whole-suite test-isolation defect or a Python version "
        "compatibility failure.",
        "",
        "Python matrix results:",
        *matrix_lines,
        "",
        "Failing tests:",
        *failing_lines,
        "",
        "## Tasks",
        "",
        task_repro,
        task_fix,
        "",
        "## Acceptance Criteria",
        "",
        ac_named,
        ac_break,
        "- [ ] After merge to `main`, `.github/workflows/whole-suite.yml` finishes green and closes this issue.",
        "",
        "## Non-Goals",
        "",
        "- Do not make `.github/workflows/whole-suite.yml` a merge gate or a condition for the mirror copy.",
        "- Do not weaken `.verify-floor.json`, add test skips, or silence failing assertions.",
        "- No scaffolding or TODO-only changes: every failing test named above must pass.",
        "",
    ]
    return "\n".join(sections)


def render_green_comment(ctx: RunContext) -> str:
    run_ref = f"run #{ctx.run_number}, attempt {ctx.run_attempt}"
    if ctx.run_url:
        run_ref = f"{run_ref}: {ctx.run_url}"
    return (
        f"Whole test suite is green on `main` at commit `{ctx.commit_sha}` ({run_ref}). "
        "Closing this issue."
    )


def decide_and_apply(ctx: RunContext, backend: IssueBackend) -> ReportAction:
    """Decide whether to open, update, close, or skip the whole-suite alert issue."""
    matching = [
        issue
        for issue in backend.list_matching_issues(ISSUE_TITLE)
        if is_reporter_trusted_issue(issue)
    ]
    latest_completed = backend.latest_completed_run_number(exclude_run_id=ctx.run_id)
    if latest_completed is not None and latest_completed > ctx.run_number:
        return ReportAction(
            action="noop",
            reason=(f"newer completed run #{latest_completed} supersedes run #{ctx.run_number}"),
        )

    highest_reported = max((parse_marker_order(issue.body) for issue in matching), default=(0, 0))
    if highest_reported >= ctx.order_key:
        return ReportAction(
            action="noop",
            reason=(
                f"newer or equal run {highest_reported} already reported before {ctx.order_key}"
            ),
        )

    open_issues = sorted(
        (issue for issue in matching if issue.state.lower() == "open"),
        key=lambda item: item.number,
    )

    if ctx.is_red:
        body = render_issue_body(ctx)
        if open_issues:
            target = open_issues[0]
            backend.update_issue(target.number, body=body)
            return ReportAction(
                action="updated",
                issue_number=target.number,
                reason=f"updated open alert issue #{target.number} for run #{ctx.run_number}",
            )
        created = backend.create_issue(title=ISSUE_TITLE, body=body, labels=ISSUE_LABELS)
        return ReportAction(
            action="opened",
            issue_number=created.number,
            reason=f"opened alert issue #{created.number} for run #{ctx.run_number}",
        )

    if not open_issues:
        return ReportAction(
            action="noop",
            reason=f"suite is green at {ctx.commit_sha[:8]} and no alert issue is open",
        )

    comment = render_green_comment(ctx)
    green_marker = format_marker(ctx, status="green")
    for issue in open_issues:
        updated_body = _replace_marker(issue.body, green_marker)
        backend.close_issue(issue.number, comment=comment, body=updated_body)
    return ReportAction(
        action="closed",
        issue_number=open_issues[0].number,
        reason=(
            f"closed alert issue #{open_issues[0].number} on green commit {ctx.commit_sha[:8]}"
        ),
    )


class GhCliBackend:
    """Real GitHub backend implemented over `gh api`."""

    def __init__(self, repo: str, *, workflow_file: str = WORKFLOW_FILE) -> None:
        self.repo = repo
        self.workflow_file = workflow_file

    def _run_gh(self, args: Sequence[str], *, payload: dict[str, Any] | None = None) -> Any:
        cmd = ["gh", *args]
        stdin_text = json.dumps(payload) if payload is not None else None
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"gh command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}"
            )
        text = proc.stdout.strip()
        return json.loads(text) if text else None

    @staticmethod
    def _to_issue_record(item: dict[str, Any]) -> IssueRecord:
        raw_labels = item.get("labels") or []
        labels = tuple(
            str(lbl["name"]) if isinstance(lbl, dict) else str(lbl) for lbl in raw_labels
        )
        user = item.get("user") or {}
        author_login = (
            str(user.get("login")) if isinstance(user, dict) and user.get("login") else None
        )
        return IssueRecord(
            number=int(item["number"]),
            title=str(item.get("title") or ""),
            state=str(item.get("state") or "open").lower(),
            body=str(item.get("body") or ""),
            labels=labels,
            author_login=author_login,
        )

    def list_matching_issues(self, title: str) -> list[IssueRecord]:
        open_pages = self._run_gh(
            [
                "api",
                (f"repos/{self.repo}/issues?state=open&labels=priority%3Ahigh" "&per_page=100"),
                "--paginate",
                "--slurp",
            ]
        )
        closed_items = self._run_gh(
            [
                "api",
                (
                    f"repos/{self.repo}/issues?state=closed&labels=priority%3Ahigh"
                    "&sort=updated&direction=desc&per_page=50"
                ),
            ]
        )
        seen: dict[int, IssueRecord] = {}
        for page in open_pages or []:
            for item in page or []:
                if not isinstance(item, dict) or "pull_request" in item:
                    continue
                if item.get("title") != title:
                    continue
                record = self._to_issue_record(item)
                if is_reporter_trusted_issue(record):
                    seen[record.number] = record
        for item in closed_items or []:
            if not isinstance(item, dict) or "pull_request" in item:
                continue
            if item.get("title") != title:
                continue
            record = self._to_issue_record(item)
            if is_reporter_trusted_issue(record):
                seen.setdefault(record.number, record)
        return sorted(seen.values(), key=lambda item: item.number)

    def latest_completed_run_number(self, *, exclude_run_id: int) -> int | None:
        data = self._run_gh(
            [
                "api",
                (
                    f"repos/{self.repo}/actions/workflows/{self.workflow_file}/runs"
                    "?branch=main&status=completed&per_page=20"
                ),
            ]
        )
        runs = (data or {}).get("workflow_runs") or []
        numbers = [
            int(run["run_number"])
            for run in runs
            if isinstance(run, dict)
            and int(run.get("id", 0)) != exclude_run_id
            and str(run.get("conclusion") or "").lower() in {"success", "failure"}
            and run.get("run_number") is not None
        ]
        return max(numbers) if numbers else None

    def create_issue(self, *, title: str, body: str, labels: Sequence[str]) -> IssueRecord:
        created = self._run_gh(
            ["api", "-X", "POST", f"repos/{self.repo}/issues", "--input", "-"],
            payload={"title": title, "body": body, "labels": list(labels)},
        )
        return self._to_issue_record(created)

    def update_issue(self, number: int, *, body: str) -> IssueRecord:
        updated = self._run_gh(
            ["api", "-X", "PATCH", f"repos/{self.repo}/issues/{number}", "--input", "-"],
            payload={"body": body},
        )
        return self._to_issue_record(updated)

    def close_issue(self, number: int, *, comment: str, body: str) -> IssueRecord:
        self._run_gh(
            [
                "api",
                "-X",
                "POST",
                f"repos/{self.repo}/issues/{number}/comments",
                "--input",
                "-",
            ],
            payload={"body": comment},
        )
        closed = self._run_gh(
            ["api", "-X", "PATCH", f"repos/{self.repo}/issues/{number}", "--input", "-"],
            payload={"state": "closed", "state_reason": "completed", "body": body},
        )
        return self._to_issue_record(closed)


def _cmd_extract(args: argparse.Namespace) -> int:
    log_path = Path(args.log)
    extra_problems: list[str] = []
    log_text = ""
    try:
        if log_path.is_file():
            log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        msg = f"extract failed to read log {log_path}: {exc}"
        extra_problems.append(msg)
        print(f"::warning::whole_suite_report.py {msg}")

    failed_tests, problems = extract_failures_from_log(log_text)
    result = VersionResult(
        python_version=args.python_version,
        exit_code=args.exit_code,
        failed_tests=failed_tests,
        problems=(*problems, *extra_problems),
    )
    out_path = Path(args.output)
    try:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        print(
            f"::warning::whole_suite_report.py extract failed to write {out_path}: {exc}; "
            f"preserving suite exit code {args.exit_code}"
        )
    return 0


def _cmd_report(args: argparse.Namespace) -> int:
    results = load_results_dir(Path(args.results_dir))
    ctx = RunContext(
        repo=args.repo,
        commit_sha=args.sha,
        run_id=args.run_id,
        run_number=args.run_number,
        run_attempt=args.run_attempt,
        run_url=args.run_url or "",
        suite_result=args.suite_result,
        results=results,
    )
    backend = GhCliBackend(args.repo)
    outcome = decide_and_apply(ctx, backend)
    print(f"whole-suite-report: {outcome.action} ({outcome.reason})")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    extract_p = subparsers.add_parser(
        "extract", help="Extract failing test names from a verify.py log into a JSON artifact."
    )
    extract_p.add_argument("--python-version", required=True)
    extract_p.add_argument("--exit-code", required=True, type=int)
    extract_p.add_argument("--log", required=True)
    extract_p.add_argument("--output", required=True)
    extract_p.set_defaults(func=_cmd_extract)

    report_p = subparsers.add_parser(
        "report", help="Open, update, or close the whole-suite alert issue on main."
    )
    report_p.add_argument("--repo", required=True)
    report_p.add_argument("--sha", required=True)
    report_p.add_argument("--run-id", required=True, type=int)
    report_p.add_argument("--run-number", required=True, type=int)
    report_p.add_argument("--run-attempt", type=int, default=1)
    report_p.add_argument("--run-url", default="")
    report_p.add_argument("--suite-result", default=None)
    report_p.add_argument("--results-dir", required=True)
    report_p.set_defaults(func=_cmd_report)

    parsed = parser.parse_args(argv)
    return int(parsed.func(parsed))


if __name__ == "__main__":
    sys.exit(main())
