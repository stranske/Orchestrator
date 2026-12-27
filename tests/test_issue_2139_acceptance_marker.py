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


def test_issue_2139_deliberate_break_gate_passes() -> None:
    """Exercise check_deliberate_break on the #2139 marker (break file patch, not assertion edits)."""
    proc = subprocess.run(
        [
            sys.executable,
            str(_SCRIPT),
            "--base",
            "FETCH_HEAD",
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
