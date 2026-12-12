"""A repair PR that closes the SAME issue as the merge it repairs makes that merge `broke_later`.

THE DEFECT (measured 2026-12-12, attempt-6 audit). Repair PRs often never name the merge they
repair: #478 repaired #457 (conflict markers committed in the architecture diagram) through issue
#417, #477 repaired #474 through #423, #483 repaired #473 through #425, each within hours. The
stated-repair read found none of them, so the three merges stayed durable: the label the learner
trains as a success, and the adjudicator's truth said the role's correct holds were false ones.
On the 521-merge dispute pool the linkage below found 63 merges with such a repair.

THE RULE. A later fix-titled PR (the fix search already filters titles) that closes an issue this
merge closed, merged within SAME_ISSUE_REPAIR_WINDOW_S, and changes lines this merge wrote
(adjudicator_live.repair_touches_reviewed_lines) is its repair. A line check that cannot run is
unknown, never durable. And in the adjudicator's named mode, a named repaired defect is a FAIL
even when the post-merge recheck passed: the recheck ran the criteria, not the named defect.
"""

from __future__ import annotations

import adjudicator_live as live
import durability_sweep as ds

REPO = "stranske/Orchestrator"
MERGED = 1_760_000_000
HOUR = 3600


def _iso(ts: int) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entry(*items: dict) -> dict:
    return {
        "since": MERGED - 1,
        "covered_from": MERGED - 1,
        "items": {i["number"]: i for i in items},
        "reads": 1,
        "error": None,
    }


def _fix(
    number: int, *, closes: int = 417, after: int = 2 * HOUR, title: str | None = None
) -> dict:
    return {
        "number": number,
        "title": title or "docs(prompt): fix the diagram and acceptance evidence after comparison",
        "body": f"Closes #{closes}\n\nRemoves the conflict markers from orchestrator-loop.svg.",
        "mergedAt": _iso(MERGED + after),
        "mergeCommit": {"oid": f"repair{number}"},
    }


def _status(*items: dict, closing=frozenset({417}), line=lambda *_a: True, calls=None):
    def line_fn(repo, merge_sha, repair_sha):
        if calls is not None:
            calls.append((repo, merge_sha, repair_sha))
        return line(repo, merge_sha, repair_sha)

    return ds._fix_followup_status(
        REPO,
        457,
        MERGED,
        fix_cache={REPO: _entry(*items)},
        now=MERGED + 40 * 86400,
        closing_issues=set(closing),
        merge_sha="merge457",
        _line_fn=line_fn,
    )


def test_a_same_issue_fix_that_changes_the_merge_lines_is_its_repair():
    calls: list = []
    broke, note = _status(_fix(478), calls=calls)
    assert broke is True, note
    assert calls == [(REPO, "merge457", "repair478")]
    # The adjudicator's named label reads the repair PR out of this note.
    assert live.STATED_REPAIR_NOTE.search(note)[1] == "478"


def test_a_same_issue_fix_that_changes_none_of_its_lines_is_not_a_repair():
    broke, note = _status(_fix(478), line=lambda *_a: False)
    assert broke is False, note


def test_an_unreadable_line_check_is_unknown_never_durable():
    broke, note = _status(_fix(478), line=lambda *_a: None)
    assert broke is None and "could not be read" in note


def test_another_issue_or_a_late_fix_is_never_line_checked():
    calls: list = []
    assert _status(_fix(479, closes=999), calls=calls)[0] is False
    assert _status(_fix(480, after=31 * 86400), calls=calls)[0] is False
    assert _status(_fix(481), closing=frozenset(), calls=calls)[0] is False
    assert calls == []


def test_a_stated_repair_still_wins_without_a_line_check():
    stated = _fix(482, closes=999, title="fix: repair the diagram")
    stated["body"] = "This PR repairs #457, which committed conflict markers."
    calls: list = []
    broke, note = _status(stated, calls=calls)
    assert broke is True and "states it repairs" in note and calls == []


def test_closed_issues_reads_both_shapes_and_only_this_repository():
    pr = {
        "closingIssuesReferences": [
            {"number": 417, "repository": {"nameWithOwner": REPO}},
            {"number": 9, "repository": {"nameWithOwner": "stranske/Workflows"}},
            {"number": 418},
        ]
    }
    assert ds._closed_issues(pr, REPO) == {417, 418}
    assert ds._closed_issues({"closingIssuesReferences": {"nodes": [{"number": 5}]}}, REPO) == {5}
    assert ds._closed_issues({}, REPO) == set()
    assert "closingIssuesReferences" in ds.PR_FIELDS


def test_named_mode_grades_a_named_repaired_defect_fail_over_a_passed_recheck(monkeypatch):
    rows = [
        {
            "run_id": "a",
            "target": "o/r#1",
            "decision": "uphold_blocker",
            "later_truth": "FAIL",
            "fail_named": {"named": True},
        },
        {
            "run_id": "b",
            "target": "o/r#2",
            "decision": "uphold_blocker",
            "later_truth": "FAIL",
            "fail_named": {"named": False},
        },
        {"run_id": "c", "target": "o/r#3", "decision": "uphold_blocker", "later_truth": "PASS"},
    ]
    monkeypatch.setattr(live.retro, "_refresh_saved_verdicts", lambda rows, db: None)
    monkeypatch.setattr(live, "row_merge_sha", lambda row: row["run_id"])
    monkeypatch.setattr(live, "scaffold_only_merge", lambda row: False)
    passed = {"truth": "PASS", "event_id": "recheck"}
    monkeypatch.setattr(live, "acceptance_truths", lambda shas, db=None: {s: passed for s in shas})
    live.refresh_truth(rows, env={})
    assert [r["later_truth"] for r in rows] == ["FAIL", "PASS", "PASS"]
    assert rows[0]["truth_basis"] == live.DURABILITY_FAIL_TRUTH_BASIS
    assert rows[0]["acceptance_truth"] == passed  # kept beside the verdict, not dropped
    # The kill switch restores the passed recheck's PASS.
    rows[0]["later_truth"] = "FAIL"
    live.refresh_truth(rows[:1], env={live.TRUTH_SWITCH: "visible"})
    assert rows[0]["later_truth"] == "PASS"
