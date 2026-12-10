"""Certification repairs from role-adjudicator attempt 4 (2026-12-10).

Attempt 3 left 19 of 91 live cases uncertified against a cap of 10, and its passing-log picker
chose "Test job creation" (95 of 214 picks) and "Verify secrets available" (51) over the pytest
shards. These pin the four repairs: the picker, two criteria-list shapes, the closing-issue
criteria source, and a clipped patch that no longer blocks a case whose sources are complete.
"""

from __future__ import annotations

import pytest

import adjudicator_live as live
import adjudicator_retro as retro

REAL_NAMES = [
    "Test job creation",
    "Verify secrets available",
    "python ci shard 1/6 / logs summary",
    "python ci shard 1/6 / lint-ruff",
    "python ci shard 1/6 / select reusable CI scope",
    "Verify secrets and mark agent running",
    "Validate Integration-Tests sync",
    "github scripts tests",
    "python ci shard 1/6 / python 3.14",
    "pytest + coverage shard 2/6",
    "JavaScript Tests",
]


def test_picker_skips_jobs_that_run_no_tests_and_ranks_runners_first():
    checks = [{"name": name, "conclusion": "success"} for name in REAL_NAMES]
    checks.append({"name": "pytest shard 9/9", "conclusion": "failure"})
    picked = [check["name"] for check in live._passing_test_checks(checks)]
    assert picked == [
        "python ci shard 1/6 / python 3.14",
        "pytest + coverage shard 2/6",
        "github scripts tests",
        "JavaScript Tests",
    ]


QUOTED_ISSUE = (
    "#### Acceptance criteria\n- [x] one\n- [x] two\n\n<!-- auto-status-summary:end -->\n\n"
    "<details>\n<summary>Full Issue Text</summary>\n\n## Acceptance Criteria\n\n- [x] one\n\n"
    "A prose note inside the quoted issue.\n\n- [x] two\n\n</details>\n"
)


def test_criteria_outside_a_quoted_issue_block_are_the_contract():
    assert retro._criterion_texts(QUOTED_ISSUE) == ["one", "two"]


def test_criteria_only_inside_details_are_still_read_and_still_refused_when_malformed():
    inside_only = "Summary.\n\n<details>\n\n## Acceptance Criteria\n- [ ] alpha\n</details>\n"
    assert retro._criterion_texts(inside_only) == ["alpha"]
    with pytest.raises(ValueError, match="resume after prose"):
        retro._criterion_texts(QUOTED_ISSUE.replace("- [x] one\n- [x] two\n\n<!--", "<!--"))


def test_indented_continuation_joins_its_item():
    body = (
        "## Acceptance Criteria\n1. [ ] Pick the next target by ranking, then\n"
        "   churn, then uncovered mass.\n2. [ ] Break and revert.\n"
    )
    assert retro._criterion_texts(body) == [
        "Pick the next target by ranking, then churn, then uncovered mass.",
        "Break and revert.",
    ]


def test_closing_issue_supplies_criteria_only_when_the_pr_states_none():
    issue = {"number": 7, "body": "## Acceptance Criteria\n- [ ] the issue's criterion\n"}
    calls = []

    def reader(target):
        calls.append(target)
        return issue

    criteria, body = live._criteria_with_closing_issue("o/r#1", "## Summary\nNo list.", reader)
    assert criteria == ["the issue's criterion"]
    assert (
        body.startswith("## Summary\nNo list.") and live.CLOSING_ISSUE_MARK.format(number=7) in body
    )
    assert retro._criterion_texts(body) == criteria  # the certifier re-reads the same contract
    own = "## Acceptance Criteria\n- [ ] the PR's own\n"
    assert live._criteria_with_closing_issue("o/r#1", own, reader) == (["the PR's own"], own)
    assert calls == ["o/r#1"]


@pytest.mark.parametrize(
    "reader",
    [None, lambda _t: None, lambda _t: {"number": 7, "body": "No criteria in the issue either."}],
)
def test_no_single_closing_issue_with_criteria_keeps_the_refusal(reader):
    with pytest.raises(ValueError, match="no explicit acceptance criteria"):
        live._criteria_with_closing_issue("o/r#1", "## Summary\nNo list.", reader)


def test_closing_issue_reader_needs_exactly_one_same_repo_issue(monkeypatch):
    refs = {
        "o/r#1": [{"number": 7, "repository": {"name": "r", "owner": {"login": "o"}}}],
        "o/r#2": [
            {"number": 7, "repository": {"name": "r", "owner": {"login": "o"}}},
            {"number": 8, "repository": {"name": "r", "owner": {"login": "o"}}},
        ],
        "o/r#3": [{"number": 9, "repository": {"name": "other", "owner": {"login": "o"}}}],
    }

    def gh(args):
        if args[0] == "pr":
            return {"closingIssuesReferences": refs[f"{args[4]}#{args[2]}"]}
        return {"number": int(args[2]), "body": "issue body"}

    monkeypatch.setattr(retro, "_gh_json", gh)
    assert live.closing_issue_body("o/r#1") == {"number": 7, "body": "issue body"}
    assert live.closing_issue_body("o/r#2") is None
    assert live.closing_issue_body("o/r#3") is None


def _clipped_packet(source_bytes: int) -> dict:
    return {
        "ground_truth_evidence": {
            "diff_patch": {"text": "p" * 500, "truncated": True, "revision": "r"},
            "collected_evidence": {
                "sources": [{"path": "a.py", "bytes_utf8": "s" * source_bytes}],
                "before_sources": [{"path": "a.py", "bytes_utf8": "b" * source_bytes}],
                "acceptance_artifacts": [],
            },
            "qualification": {},
        }
    }


def test_oversized_clipped_patch_is_left_out_and_complete_sources_kept(monkeypatch):
    monkeypatch.setattr(retro, "_qualified_prompt_bytes", lambda packet: len(str(packet)))
    packet = _clipped_packet(100)
    record = retro._bound_qualified_prompt(packet, 600, patch_complete=False)
    ground = packet["ground_truth_evidence"]
    assert record["clipped_patch_omitted"] is True
    assert "text" not in ground["diff_patch"]
    assert ground["diff_patch"]["text_omitted"] == retro.OMITTED_CLIPPED_PATCH
    collected = ground["collected_evidence"]
    assert collected["sources"][0]["bytes_utf8"] == "s" * 100
    assert collected["before_sources"][0]["bytes_utf8"] == "b" * 100


def test_clipped_patch_that_fits_is_kept(monkeypatch):
    monkeypatch.setattr(retro, "_qualified_prompt_bytes", lambda packet: len(str(packet)))
    packet = _clipped_packet(100)
    record = retro._bound_qualified_prompt(packet, 10_000, patch_complete=False)
    assert "clipped_patch_omitted" not in record
    assert packet["ground_truth_evidence"]["diff_patch"]["text"] == "p" * 500
