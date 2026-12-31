"""Merge + validate PR-body evidence for issue #2139."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parent.parent
_SCRIPT = _REPO / "scripts" / "issue_2139_pr_evidence.py"
_BOOTSTRAP = _REPO / "agents" / "cursor-2139.md"

_SAMPLE_PR_BODY = """\
### Keepalive: OFF
<!-- meta:issue:2139 -->
<!-- auto-status-summary:start -->
## Automated Status Summary
#### Acceptance criteria
- [ ] The PR body identifies the first broken step and includes the query and counts that demonstrate it.
- [ ] Run `python3 src/switch_review.py --text-out /tmp/sr.md` before and after the reader fix.
- [ ] The PR body shows the regression test for `src/value_chain_monitor.py` failing with the defect deliberately restored and passing after the defect is reverted.
- [ ] The next deployed `value-chain-monitor` run does not report `inconsistent_chain` for `review-outcomes`.
<!-- auto-status-summary:end -->
<!-- pr-preamble:end -->
"""

_AUTO_SUMMARY_START = "<!-- auto-status-summary:start -->"


def _load_mod():
    spec = importlib.util.spec_from_file_location("issue_2139_pr_evidence", _SCRIPT)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def test_bootstrap_satisfies_required_snippets() -> None:
    mod = _load_mod()
    assert mod.missing_evidence(_BOOTSTRAP.read_text(encoding="utf-8")) == []


def test_merge_inserts_evidence_and_ticks_acceptance() -> None:
    mod = _load_mod()
    bootstrap = _BOOTSTRAP.read_text(encoding="utf-8")
    merged = mod.merge_pr_body(_SAMPLE_PR_BODY, bootstrap)
    assert mod.missing_evidence(merged) == []
    assert "deliberate-break:" in merged
    summary = merged.split(_AUTO_SUMMARY_START, 1)[1].split("<!-- auto-status-summary:end -->", 1)[
        0
    ]
    tasks = summary.split("#### Acceptance criteria", 1)[0]
    ac = summary.split("#### Acceptance criteria", 1)[1]
    assert tasks.count("- [x]") == 3
    assert tasks.count("- [ ]") == 0
    assert ac.count("- [x]") == 3
    assert ac.count("- [ ]") == 1


def test_merge_refreshes_partial_evidence_block() -> None:
    mod = _load_mod()
    bootstrap = _BOOTSTRAP.read_text(encoding="utf-8")
    partial = (
        "## First broken step (#2139)\n\nstale partial\n\n"
        + _SAMPLE_PR_BODY.split("<!-- auto-status-summary:start -->", 1)[1]
    )
    assert mod.missing_evidence(partial)
    merged = mod.merge_pr_body(partial, bootstrap)
    assert mod.missing_evidence(merged) == []


def test_strip_issue_2139_evidence_removes_marker() -> None:
    mod = _load_mod()
    body = (
        "intro\n\n## First broken step (#2139)\npartial\n\n"
        "<!-- deliberate-break: test=x break-file=y -->\n\n"
        "<!-- auto-status-summary:start -->\n"
    )
    stripped = mod._strip_issue_2139_evidence(body)
    assert "## First broken step" not in stripped
    assert "deliberate-break:" not in stripped
    assert "auto-status-summary:start" in stripped


_OPEN_SUMMARY_PR_BODY = """\
**Progress:** 3/7 tasks complete, 4 remaining

<!-- auto-status-summary:start -->
## Automated Status Summary
#### Tasks
- [x] one
- [x] two
- [x] three
#### Acceptance criteria
- [ ] The PR body identifies the first broken step and includes the query and counts that demonstrate it.
- [ ] Run `python3 src/switch_review.py --text-out /tmp/sr.md` before and after the reader fix.
- [ ] The PR body shows the regression test for `src/value_chain_monitor.py` failing with the defect deliberately restored and passing after the defect is reverted.
- [ ] Post-deploy only.
---

## Repository Guidance
stub
"""


def test_merge_syncs_summary_without_end_marker_and_updates_progress() -> None:
    mod = _load_mod()
    bootstrap = _BOOTSTRAP.read_text(encoding="utf-8")
    merged = mod.merge_pr_body(_OPEN_SUMMARY_PR_BODY, bootstrap)
    assert "<!-- auto-status-summary:end -->" in merged
    assert "**Progress:** 6/7 tasks complete, 1 remaining" in merged
    assert mod.missing_evidence(merged) == []


def test_check_subcommand_on_bootstrap() -> None:
    import subprocess

    out = subprocess.run(
        [sys.executable, str(_SCRIPT), "--check", "--pr-body-file", str(_BOOTSTRAP)],
        cwd=_REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr


def test_publish_target_from_workflow_dispatch_inputs(tmp_path: Path, monkeypatch) -> None:
    mod = _load_mod()
    event = tmp_path / "event.json"
    event.write_text(
        json.dumps({"inputs": {"pr_number": "2142"}, "repository": {"full_name": "a/b"}}),
        encoding="utf-8",
    )
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.delenv("GITHUB_REF", raising=False)
    repo, pr = mod.publish_target_from_env(repo_default="stranske/Orchestrator", pr_number=None)
    assert pr == 2142
    assert repo == "stranske/Orchestrator"


def test_publish_target_explicit_pr_wins(monkeypatch) -> None:
    mod = _load_mod()
    monkeypatch.setenv("GITHUB_EVENT_PATH", "/nonexistent")
    repo, pr = mod.publish_target_from_env(repo_default="stranske/Orchestrator", pr_number=99)
    assert (repo, pr) == ("stranske/Orchestrator", 99)
