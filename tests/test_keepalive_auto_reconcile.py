"""Regression tests for keepalive autoReconcileTasks matching and acceptance-section guards.

Enforces current Orchestrator ``.github/scripts/keepalive_loop.js`` behavior for issue #2163:
line-wise, end-anchored whole-checkbox task matching, regex-literal escaping, echoed task-copy
reconciliation via ``parseKeepaliveChecklistSections``, and skipping Acceptance Criteria /
Definition of Done sections when reconciling completed tasks. Upstream ``stranske/Workflows``
``autoReconcileTasks`` is tracked separately (``stranske/Workflows#6396``, ``#6404``); this suite
stays strict rather than marking regressions as xfail.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

import env_prereq
import paths

KEEPALIVE_LOOP = ".github/scripts/keepalive_loop.js"

_HARNESS = r"""
const fs = require('node:fs');
const path = require('node:path');
const scriptPath = process.argv[1];
const payload = JSON.parse(process.argv[2]);
const outPath = process.argv[3];
const { autoReconcileTasks } = require(path.resolve(scriptPath));

(async () => {
  let body = payload.body;
  const github = {
    rest: {
      pulls: {
        get: async () => ({
          data: { number: 1, body, head: { sha: 'h' }, base: { sha: 'b' } },
        }),
        update: async ({ body: next }) => {
          body = next;
          return { data: {} };
        },
      },
    },
  };
  const result = await autoReconcileTasks({
    github,
    context: { repo: { owner: 'o', repo: 'r' } },
    prNumber: 1,
    llmCompletedTasks: payload.llmCompletedTasks,
    core: { info() { return true; }, warning() { return true; }, debug() { return true; } },
  });
  fs.writeFileSync(outPath, JSON.stringify({ result, body }), 'utf8');
})().catch((err) => {
  console.error(err && err.stack ? err.stack : String(err));
  process.exit(1);
});
"""


def _keepalive_script() -> Path:
    override = os.environ.get("KEEPALIVE_LOOP_JS")
    if override:
        path = Path(override)
        assert path.is_file(), f"KEEPALIVE_LOOP_JS does not exist: {path}"
        return path
    env_prereq.require(
        env_prereq.repo_files_absent(KEEPALIVE_LOOP),
        env_prereq.node_absent(),
    )
    return paths.REPO_ROOT / KEEPALIVE_LOOP


def _run_auto_reconcile(body: str, llm_completed_tasks: list[str]) -> dict[str, Any]:
    script = _keepalive_script()
    payload = json.dumps({"body": body, "llmCompletedTasks": llm_completed_tasks})
    with tempfile.TemporaryDirectory() as tmpdir:
        out_path = Path(tmpdir) / "out.json"
        proc = subprocess.run(
            ["node", "-e", _HARNESS, str(script), payload, str(out_path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        return json.loads(out_path.read_text(encoding="utf-8"))


def test_auto_reconcile_tasks_checks_matching_unchecked_task() -> None:
    """Harness sanity check: an exact unchecked task under Tasks is checked."""
    body = "\n".join(
        [
            "### Tasks",
            "- [ ] Add widget.js",
            "- [ ] Document widget.js",
            "",
            "### Acceptance Criteria",
            "- [ ] All tests pass",
        ]
    )
    outcome = _run_auto_reconcile(body, ["Add widget.js"])
    assert outcome["result"]["updated"] is True
    lines = outcome["body"].splitlines()
    assert lines[1] == "- [x] Add widget.js"
    assert lines[2] == "- [ ] Document widget.js"
    assert lines[5] == "- [ ] All tests pass"


def test_auto_reconcile_tasks_preserves_crlf_line_endings() -> None:
    """CRLF bodies keep CRLF on rewritten lines (no mixed line endings)."""
    body = "\r\n".join(
        [
            "### Tasks",
            "- [ ] Add widget.js",
            "- [ ] Document widget.js",
            "",
            "### Acceptance Criteria",
            "- [ ] All tests pass",
        ]
    )
    outcome = _run_auto_reconcile(body, ["Add widget.js"])
    assert outcome["result"]["updated"] is True, outcome["result"]
    result_body = outcome["body"]
    # Every LF is part of a CRLF pair: no bare LF introduced by the rewrite.
    assert result_body.count("\n") == result_body.count("\r\n"), repr(result_body)
    assert result_body.count("\r") == result_body.count("\r\n"), repr(result_body)
    parts = result_body.split("\r\n")
    assert parts[1] == "- [x] Add widget.js"
    assert parts[2] == "- [ ] Document widget.js"
    assert parts[5] == "- [ ] All tests pass"


def test_auto_reconcile_tasks_escapes_regex_metacharacters() -> None:
    """Regex metacharacters like `.` in task text must be matched literally."""
    body = "\n".join(
        [
            "### Tasks",
            "- [x] Add widget.js",
            "- [ ] Add widgetXjs",
            "",
            "### Acceptance Criteria",
            "- [ ] All tests pass",
        ]
    )
    outcome = _run_auto_reconcile(body, ["Add widget.js"])
    assert outcome["result"]["updated"] is False, outcome["result"]
    assert outcome["body"].splitlines()[2] == "- [ ] Add widgetXjs"


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_auto_reconcile_tasks_does_not_prefix_match_longer_task(newline: str) -> None:
    """Completing an already checked task must not prefix-match a longer unchecked task."""
    task = "Add widget.js"
    body = newline.join(
        [
            "### Tasks",
            f"- [x] {task}",
            f"- [ ] {task} tests",
            "",
            "### Acceptance Criteria",
            "- [ ] All tests pass",
        ]
    )
    outcome = _run_auto_reconcile(body, [task])
    lines = outcome["body"].splitlines()
    assert outcome["result"]["updated"] is False, outcome["result"]
    assert outcome["result"]["tasksChecked"] == 0, outcome["result"]
    assert lines[1] == f"- [x] {task}"
    assert lines[2] == f"- [ ] {task} tests", "a longer task is not a prefix match"


@pytest.mark.parametrize(
    "heading",
    ["### Acceptance Criteria", "#### Acceptance criteria", "### Definition of Done"],
    ids=["h3_ac", "h4_summary_ac", "h3_dod"],
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_auto_reconcile_tasks_never_checks_acceptance_criteria(heading: str, newline: str) -> None:
    """PR #228 invariant: when no unchecked task matches, acceptance lines stay unchecked."""
    task = "Add widget.js"
    body = newline.join(
        [
            "### Tasks",
            f"- [x] {task}",
            "",
            heading,
            f"- [ ] {task} without regressions",
            f"- [ ] {task}",
        ]
    )
    outcome = _run_auto_reconcile(body, [task])
    lines = outcome["body"].splitlines()
    assert outcome["result"]["updated"] is False, outcome["result"]
    assert outcome["result"]["tasksChecked"] == 0, outcome["result"]
    assert lines[4] == f"- [ ] {task} without regressions", "acceptance stays unchecked"
    assert lines[5] == f"- [ ] {task}", "same-text acceptance stays unchecked"


def test_auto_reconcile_tasks_checks_every_task_copy_but_never_an_acceptance_criterion() -> None:
    """autoReconcileTasks checks every task copy but never an acceptance criterion."""
    task = "Add widget.js"

    # 1. Already checked task: must not prefix-match `- [ ] Add widget.js tests` or touch
    #    Acceptance Criteria.
    body_already_checked = "\n".join(
        [
            "### Tasks",
            f"- [x] {task}",
            f"- [ ] {task} tests",
            "",
            "### Acceptance Criteria",
            f"- [ ] {task} without regressions",
            f"- [ ] {task}",
        ]
    )
    res_checked = _run_auto_reconcile(body_already_checked, [task])
    checked_lines = res_checked["body"].splitlines()

    # 2. No unchecked task matches: must not auto-check Acceptance Criteria lines.
    body_no_unchecked_task = "\n".join(
        [
            "### Tasks",
            f"- [x] {task}",
            "",
            "### Acceptance Criteria",
            f"- [ ] {task} without regressions",
            f"- [ ] {task}",
        ]
    )
    res_ac_only = _run_auto_reconcile(body_no_unchecked_task, [task])
    ac_lines = res_ac_only["body"].splitlines()

    # 3. Unchecked task plus echoed copy outside acceptance: checks both task copies, never longer
    #    prefix-sharing tasks or any line inside Acceptance Criteria.
    body_with_echo = "\n".join(
        [
            "### Tasks",
            f"- [ ] {task}",
            f"- [ ] {task} tests",
            "",
            "### Acceptance Criteria",
            f"- [ ] {task} without regressions",
            f"- [ ] {task}",
            "",
            "## Notes",
            f"- [ ] {task}",
        ]
    )
    res_echo = _run_auto_reconcile(body_with_echo, [task])
    echo_lines = res_echo["body"].splitlines()

    assert res_checked["result"]["updated"] is False, res_checked["result"]
    assert checked_lines[2] == f"- [ ] {task} tests", "a longer task is not a prefix match"
    assert checked_lines[5] == f"- [ ] {task} without regressions", "acceptance stays unchecked"
    assert checked_lines[6] == f"- [ ] {task}", "same-text acceptance stays unchecked"

    assert res_ac_only["result"]["updated"] is False, res_ac_only["result"]
    assert ac_lines[4] == f"- [ ] {task} without regressions", "acceptance stays unchecked"
    assert ac_lines[5] == f"- [ ] {task}", "same-text acceptance stays unchecked"

    assert res_echo["result"]["updated"] is True, res_echo["result"]
    assert echo_lines[1] == f"- [x] {task}"
    assert echo_lines[2] == f"- [ ] {task} tests", "a longer task is not a prefix match"
    assert echo_lines[5] == f"- [ ] {task} without regressions", "acceptance stays unchecked"
    assert echo_lines[6] == f"- [ ] {task}", "an acceptance line with the same text stays unchecked"
    assert echo_lines[9] == f"- [x] {task}", "an echoed copy outside acceptance is checked"


def test_auto_reconcile_tasks_keeps_acceptance_protection_across_nested_subheadings() -> None:
    """Nested non-acceptance subheadings under Acceptance Criteria still skip task reconciliation."""
    task = "Add widget.js"
    body = "\n".join(
        [
            "### Acceptance Criteria",
            "#### Functional checks",
            f"- [ ] {task}",
            "",
            "### Tasks",
            f"- [ ] {task}",
            "",
            "## Notes",
            f"- [ ] {task}",
        ]
    )
    outcome = _run_auto_reconcile(body, [task])
    lines = outcome["body"].splitlines()
    assert outcome["result"]["updated"] is True, outcome["result"]
    assert lines[2] == f"- [ ] {task}", "acceptance nested subheading stays unchecked"
    assert lines[5] == f"- [x] {task}", "Tasks copy is checked"
    assert lines[8] == f"- [x] {task}", "Notes copy outside acceptance is checked"


def test_auto_reconcile_tasks_longer_code_fence_does_not_close_on_shorter_fence() -> None:
    """A 4-backtick fence stays open until a matching close; inner 3-backtick lines are not boundaries."""
    task = "Add widget.js"
    body = "\n".join(
        [
            "### Tasks",
            f"- [ ] {task}",
            "",
            "````",
            "```",
            f"- [ ] {task}",
            "```",
            "~~~example",
            f"- [ ] {task}",
            "````",
        ]
    )
    outcome = _run_auto_reconcile(body, [task])
    lines = outcome["body"].splitlines()
    assert outcome["result"]["updated"] is True, outcome["result"]
    assert lines[1] == f"- [x] {task}", "Tasks copy is checked"
    assert lines[5] == f"- [ ] {task}", "checkbox inside 4-backtick block stays unchecked"
    assert lines[8] == f"- [ ] {task}", "second checkbox inside block stays unchecked"


@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_auto_reconcile_tasks_commented_heading_keeps_acceptance_protection(newline: str) -> None:
    """A peer heading inside an HTML comment does not end the Acceptance Criteria section."""
    task = "Add widget.js"
    body = newline.join(
        [
            "### Tasks",
            f"- [ ] {task}",
            "",
            "### Acceptance Criteria",
            "<!--",
            "### Notes",
            "-->",
            f"- [ ] {task}",
            f"<!-- - [ ] {task} -->",
            "<!-- ## Notes --> trailing",
            f"- [ ] {task}",
        ]
    )
    outcome = _run_auto_reconcile(body, [task])
    lines = outcome["body"].split(newline)
    assert outcome["result"]["updated"] is True, outcome["result"]
    assert lines[1] == f"- [x] {task}", "Tasks copy is checked"
    assert lines[7] == f"- [ ] {task}", "commented heading does not clear acceptance protection"
    assert lines[10] == f"- [ ] {task}", "inline-commented heading does not clear protection"


def test_auto_reconcile_tasks_never_checks_a_commented_checkbox() -> None:
    """A checkbox inside an HTML comment outside acceptance stays untouched; trailing notes survive."""
    task = "Add widget.js"
    body = "\n".join(
        [
            "### Tasks",
            f"- [ ] {task} <!-- note -->",
            "<!--",
            f"- [ ] {task}",
            "-->",
            f"<!-- - [ ] {task} -->",
        ]
    )
    outcome = _run_auto_reconcile(body, [task])
    lines = outcome["body"].splitlines()
    assert outcome["result"]["updated"] is True, outcome["result"]
    assert lines[1] == f"- [x] {task} <!-- note -->", "visible checkbox is checked, comment kept"
    assert lines[3] == f"- [ ] {task}", "multi-line commented checkbox stays unchecked"
    assert lines[5] == f"<!-- - [ ] {task} -->", "inline commented checkbox stays unchecked"


@pytest.mark.parametrize(
    ("acceptance", "peer", "nested"),
    [
        ("### Acceptance", "### Tasks", "#### Functional checks"),
        ("**Acceptance Criteria**", "**Tasks**", "### Subchecks"),
        ("__Acceptance__", "__Tasks__", "**Functional checks**"),
        ("Acceptance Criteria:", "Tasks:", "#### Functional checks"),
        ("Acceptance:", "Tasks:", "**Functional checks**"),
        ("Definition of Done:", "Tasks:", "### Subchecks"),
    ],
    ids=["h3_acceptance", "bold_ac", "underline_acceptance", "colon_ac", "colon_acc", "colon_dod"],
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
def test_auto_reconcile_tasks_recognizes_scope_parser_acceptance_heading_forms(
    acceptance: str, peer: str, nested: str, newline: str
) -> None:
    """Every acceptance heading form issue_scope_parser.js accepts protects its checkboxes."""
    task = "Add widget.js"
    body = newline.join(
        [
            acceptance,
            f"- [ ] {task}",
            nested,
            f"- [ ] {task}",
            "",
            peer,
            f"- [ ] {task}",
        ]
    )
    outcome = _run_auto_reconcile(body, [task])
    lines = outcome["body"].split(newline)
    assert outcome["result"]["updated"] is True, outcome["result"]
    assert lines[1] == f"- [ ] {task}", "acceptance copy stays unchecked"
    assert lines[3] == f"- [ ] {task}", "nested acceptance copy stays unchecked"
    assert lines[6] == f"- [x] {task}", "Tasks copy is checked"


def test_auto_reconcile_tasks_acceptance_notes_heading_is_not_acceptance() -> None:
    """`### Acceptance notes` is not an acceptance heading, so its copies are reconciled."""
    task = "Add widget.js"
    body = "\n".join(["### Acceptance notes", f"- [ ] {task}"])
    outcome = _run_auto_reconcile(body, [task])
    assert outcome["body"].splitlines()[1] == f"- [x] {task}"
