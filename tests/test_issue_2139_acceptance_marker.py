"""Issue #2139: deliberate-break marker in agents/cursor-2139.md must stay Gate-parseable."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO / "scripts" / "check_deliberate_break.py"
_AGENTS = _REPO / "agents" / "cursor-2139.md"


def _load_check_deliberate_break():
    spec = importlib.util.spec_from_file_location("check_deliberate_break", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    "markdown_path",
    [_AGENTS],
)
def test_issue_2139_deliberate_break_marker_parses(markdown_path: Path) -> None:
    mod = _load_check_deliberate_break()
    spec = mod.parse_deliberate_break_spec(markdown_path.read_text(encoding="utf-8"))
    assert spec is not None
    assert (
        spec.test_id
        == "tests/test_review_outcomes_value_chain.py::test_grading_pass_fail_as_usable_made_the_chain_inconsistent"
    )
    assert spec.test_file == "tests/test_review_outcomes_value_chain.py"
    assert spec.break_file == "src/review_outcomes.py"


def test_issue_2139_bootstrap_documents_pr_acceptance_evidence() -> None:
    """PR body must carry the same facts as agents/cursor-2139.md (this file is the branch source)."""
    text = _AGENTS.read_text(encoding="utf-8")
    assert "## First broken step (#2139)" in text
    assert "**Step:** `usable`" in text and "acted_on` counted judge picks" in text
    assert "acted_on 4284 > usable 1300" in text
    assert "review_outcomes.value_chain" in text
    assert "SELECT r.ts, d.producer, d.decision" in text
    assert "same `_drawn_from_grades` predicate as `acted_on`" in text
    assert "## Acceptance criteria (PR body)" in text
    assert "inconsistent: review-outcomes" in text
    assert "head-passed-base-failed" in text


def _deliberate_break_base_ref() -> str:
    """Revision before the fix on this branch (merge-base with main), not PR-head FETCH_HEAD."""
    proc = subprocess.run(
        ["git", "rev-parse", "--verify", "origin/main"],
        cwd=_REPO,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if proc.returncode != 0:
        subprocess.run(
            ["git", "fetch", "origin", "main:refs/remotes/origin/main", "--depth=1"],
            cwd=_REPO,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
    merge_base = subprocess.run(
        ["git", "merge-base", "HEAD", "origin/main"],
        cwd=_REPO,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if merge_base.returncode == 0 and merge_base.stdout.strip():
        return merge_base.stdout.strip()
    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=_REPO,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    fetch_head = subprocess.run(
        ["git", "rev-parse", "FETCH_HEAD"],
        cwd=_REPO,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    if (
        head.returncode == 0
        and fetch_head.returncode == 0
        and head.stdout.strip() != fetch_head.stdout.strip()
    ):
        return "FETCH_HEAD"
    pytest.fail(
        "cannot resolve a pre-fix base for deliberate-break gate "
        "(merge-base with origin/main failed and FETCH_HEAD equals HEAD)"
    )


def test_issue_2139_deliberate_break_gate_passes() -> None:
    """Exercise check_deliberate_break on the #2139 marker (break file patch, not assertion edits)."""
    base_ref = _deliberate_break_base_ref()
    proc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--base",
            base_ref,
            "--head",
            "HEAD",
            "--pr-body-file",
            str(_AGENTS),
            "--no-tamper-check",
        ],
        cwd=_REPO,
        capture_output=True,
        text=True,
        check=False,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["verdict"] == "PASS"
    assert payload["reason"] == "head-passed-base-failed"
    assert payload["break_file"] == "src/review_outcomes.py"
