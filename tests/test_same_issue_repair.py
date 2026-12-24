"""A repair PR that closes the SAME issue as the merge it repairs makes that merge `broke_later`.

THE DEFECT (measured 2026-12-12, attempt-6 audit). Repair PRs often never name the merge they
repair: #478 repaired #457 (conflict markers committed in the architecture diagram) through issue
#417, #477 repaired #474 through #423, #483 repaired #473 through #425, each within hours. The
stated-repair read found none of them, so the three merges stayed durable: the label the learner
trains as a success, and the adjudicator's truth said the role's correct holds were false ones.
On the 521-merge dispute pool the linkage below found 63 merges with such a repair.

THE RULE. A later repair-titled PR (the search filters titles by ds.REPAIR_TITLE_WORDS) that closes an issue this
merge closed, merged within SAME_ISSUE_REPAIR_WINDOW_S, and changes lines this merge wrote
(adjudicator_live.repair_touches_reviewed_lines) is its repair. A line check that cannot run is
unknown, never durable. And in the adjudicator's named mode, a named repaired defect is a FAIL
even when the post-merge recheck passed: the recheck ran the criteria, not the named defect.
"""

from __future__ import annotations

import adjudicator_live as live
import durability_sweep as ds
import feedback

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


def _closing_ref(number: int, repo: str = REPO) -> dict:
    return {"number": number, "repository": {"nameWithOwner": repo}}


def _fix(
    number: int,
    *,
    closes: int = 417,
    close_repo: str = REPO,
    after: int = 2 * HOUR,
    title: str | None = None,
    body: str | None = None,
    closing_refs: list[dict] | None = None,
    merge_commit: dict | None = None,
    opened: int | None = None,
) -> dict:
    return {
        "createdAt": _iso(MERGED + (after // 2 if opened is None else opened)),
        "number": number,
        "title": title or "docs(prompt): fix the diagram and acceptance evidence after comparison",
        "body": (
            body if body is not None else "Removes the conflict markers from orchestrator-loop.svg."
        ),
        "mergedAt": _iso(MERGED + after),
        "mergeCommit": merge_commit if merge_commit is not None else {"oid": f"repair{number}"},
        "closingIssuesReferences": (
            closing_refs if closing_refs is not None else [_closing_ref(closes, close_repo)]
        ),
    }


def _status(
    *items: dict, closing=frozenset({417}), line=lambda *_a: True, calls=None, closing_prs=2
):
    def line_fn(repo, merge_sha, repair_sha):
        if calls is not None:
            calls.append((repo, merge_sha, repair_sha))
        return line(repo, merge_sha, repair_sha)

    status, note, _ctx = ds._fix_followup_status(
        REPO,
        457,
        MERGED,
        fix_cache={REPO: _entry(*items)},
        now=MERGED + 40 * 86400,
        closing_issues=set(closing),
        merge_sha="merge457",
        _line_fn=line_fn,
        _closing_prs_fn=lambda *_a: closing_prs,
    )
    return status, note


def test_a_same_issue_fix_that_changes_the_merge_lines_is_its_repair():
    calls: list = []
    broke, note = _status(_fix(478), calls=calls)
    assert broke is True, note
    assert calls == [(REPO, "merge457", "repair478")]
    # The adjudicator's named label reads the repair PR out of this note.
    assert live.STATED_REPAIR_NOTE.search(note)[1] == "478"


def test_a_repair_titled_without_fix_is_judged_like_any_other():
    # #478's real title. Until 2026-12-14 the search asked for "fix" in the title, so it never saw
    # this PR; nothing after the search may filter on the word again.
    real = _fix(478, title="docs(prompt): repair diagram and acceptance evidence after comparison")
    assert "fix" not in real["title"]
    broke, note = _status(real)
    assert broke is True, note
    assert live.STATED_REPAIR_NOTE.search(note)[1] == "478"


def test_a_same_issue_fix_that_changes_none_of_its_lines_is_not_a_repair():
    broke, note = _status(_fix(478), line=lambda *_a: False)
    assert broke is False, note


def test_an_unreadable_line_check_is_unknown_never_durable():
    broke, note = _status(_fix(478), line=lambda *_a: None)
    assert broke is None and "could not be read" in note


def test_unreadable_closing_references_and_merge_sha_stay_unknown():
    missing_refs = {k: v for k, v in _fix(492).items() if k != "closingIssuesReferences"}
    broke, note = _status(missing_refs)
    assert broke is None and "closing references could not be read" in note
    no_sha = _fix(493, merge_commit={})
    broke, note = _status(no_sha)
    assert broke is None and "merge commit could not be read" in note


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
    assert broke is ds.STATED_REPAIR and "states it repairs" in note and calls == []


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
    # The shape gh actually returns (2026-12-12, #457): {name, owner: {login}}, no nameWithOwner.
    gh_shape = {
        "closingIssuesReferences": [
            {"number": 417, "repository": {"name": "Orchestrator", "owner": {"login": "stranske"}}},
            {"number": 50, "repository": {"name": "Workflows", "owner": {"login": "stranske"}}},
        ]
    }
    assert ds._closed_issues(gh_shape, REPO) == {417}
    assert "closingIssuesReferences" in ds.PR_FIELDS


def test_same_issue_number_in_another_repository_is_not_linked():
    fix = _fix(
        490,
        closing_refs=[_closing_ref(417, "stranske/Workflows")],
        body="Removes conflict markers for the workflows issue.",
    )
    calls: list = []
    broke, note = _status(fix, calls=calls)
    assert broke is False and calls == [], note


def test_structured_closing_reference_links_without_a_body_keyword():
    fix = _fix(491, body="Removes conflict markers from orchestrator-loop.svg.")
    calls: list = []
    broke, note = _status(fix, calls=calls)
    assert broke is True and calls == [(REPO, "merge457", "repair491")], note


def test_same_issue_unknown_waits_then_drains_under_fix_search_horizon():
    broke, note = _status(_fix(478), line=lambda *_a: None)
    assert broke is None and "could not be read" in note
    run = {"run_id": "run-457", "target": f"{REPO}#457"}
    summary = {
        "skipped": 0,
        "drainable": 0,
        "undrainable": 0,
        "drains": {d: 0 for d in ds.DRAINS},
        "skip_reasons": {},
        "next_fix_search_close": None,
        feedback.DURABILITY_UNJUDGEABLE: 0,
        "fix_search": {"covered": 0, "uncovered": 1, "closed": 0},
        "retry_closed": 0,
        "details": [],
    }
    clocks: dict[str, int] = {}
    now = MERGED + HOUR
    ds._wait_or_close(summary, run, note, ds.DRAIN_FIX_SEARCH, clocks, now, dry_run=True)
    assert summary["fix_search"]["closed"] == 0 and summary["details"][-1]["action"] == "skip"
    _, closes_at = ds._retry_close_at(clocks, run["run_id"], now)
    ds._wait_or_close(summary, run, note, ds.DRAIN_FIX_SEARCH, clocks, closes_at, dry_run=True)
    assert summary["fix_search"]["closed"] == 1
    assert summary["details"][-1]["failure_class"] == feedback.BROKE_LATER_UNCHECKED


def test_durability_fail_acceptance_fail_still_feeds_the_idf_corpus(tmp_path):
    import test_adjudicator_named_truth as named_tests

    texts = {
        "1": named_tests.REPAIR,
        **{str(i + 10): t for i, t in enumerate(named_tests._filler(25))},
    }
    notes = {k: f"later fix PR #{k} closes the same issue #1 and changes lines" for k in texts}
    db = named_tests._db(tmp_path, notes)
    acceptance_fail = named_tests._row(
        "1",
        acceptance_truth={
            "truth": "FAIL",
            "transcript_path": named_tests._transcript(tmp_path, "pytest -q tests/other.py"),
        },
    )
    pool = [acceptance_fail] + [named_tests._row(k, body="") for k in texts if k != "1"]
    live.resolve_fail_named(pool, db, repair_text=lambda repo, n: texts[str(n)])
    assert pool[0]["fail_named"]["rule"] == "failing_check"
    assert pool[0]["fail_named"]["named"] is False
    assert "corpus" not in pool[0]["fail_named"]
    durability_row = next(r for r in pool if r["run_id"] == "10")
    assert durability_row["fail_named"]["corpus"] == 26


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


def test_a_fix_opened_before_the_merge_is_a_parallel_attempt_not_its_repair():
    """Workflows #3841 was opened 6 min after #3843 and merged after it (2026-12-13 hand-check)."""
    calls: list = []
    broke, note = _status(_fix(478, opened=-1800), calls=calls)
    assert broke is False, note
    assert calls == []  # never reaches the line check


def test_a_fix_on_an_epic_many_prs_close_is_one_of_its_steps():
    """Orchestrator #428, closed by 7 PRs: #511 after #509 was the next step, not a repair."""
    broke, note = _status(_fix(478), closing_prs=ds.SAME_ISSUE_MAX_CLOSING_PRS + 1)
    assert broke is False, note
    broke, note = _status(_fix(478), closing_prs=ds.SAME_ISSUE_MAX_CLOSING_PRS)
    assert broke is True, note


def test_an_unread_open_time_or_closing_count_is_unknown_never_durable():
    item = _fix(478)
    del item["createdAt"]
    broke, note = _status(item)
    assert broke is None and "when it was opened could not be read" in note, (broke, note)
    broke, note = _status(_fix(478), closing_prs=None)
    assert broke is None and "how many PRs close it could not be read" in note, (broke, note)


def test_the_closing_pr_count_reads_github_once_per_issue(monkeypatch):
    calls: list = []
    answers = {
        "417": {"closedByPullRequestsReferences": [{"number": 457}, {"number": 478}]},
        "428": {"closedByPullRequestsReferences": "not a list"},
        "429": None,
    }

    def run_json(args, **_kw):
        calls.append(args)
        return answers[args[3]]

    monkeypatch.setattr(ds, "_run_json", run_json)
    monkeypatch.setattr(ds, "_CLOSING_PR_COUNTS", {})
    assert ds.same_issue_closing_pr_count(REPO, 417) == 2
    assert ds.same_issue_closing_pr_count(REPO.upper(), 417) == 2  # cached, case-insensitive
    assert calls == [
        ["gh", "issue", "view", "417", "-R", REPO, "--json", "closedByPullRequestsReferences"]
    ]
    assert ds.same_issue_closing_pr_count(REPO, 428) is None  # malformed: unknown
    assert ds.same_issue_closing_pr_count(REPO, 429) is None  # unanswered: unknown
    assert len(calls) == 3
