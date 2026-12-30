"""Adversarial review follow-up issues make a named merge `broke_later` when repaired (#1756 shape).

THE DEFECT (#2012). A BLOCKED adversarial panel files a follow-up issue (`adversarial.FOLLOWUP_TITLE`)
naming the merged PR. A later repair PR that closes that issue with product-code changes shows the
original merge was not durable, but `_fix_followup_status` never read those issues, so merges like
#1756 stayed `durable` after follow-up #1766 closed via repair #1767.

THE RULE. One issue search per repo per sweep (`read_review_followup_issues`, title prefix imported
from `FOLLOWUP_TITLE`). When an issue naming merge N is closed by a merged repair PR that changes
something beyond tests and docs, N is `broke_later` with both numbers in the note. An open issue
keeps the row pending; closed without such a repair does not count as a repair.
"""

from __future__ import annotations

import pytest
from test_durability_fix_search_coverage import (
    DAY,
    NOW,
    FixSearch,
    PrView,
    _iso,
    _merged,
    _pr,
    _row,
    _sweep,
)

import adversarial
import durability_sweep as ds
import feedback

REPO = "stranske/Orchestrator"
MERGE_PR = 1756
FOLLOWUP_ISSUE = 1766
REPAIR_PR = 1767
MERGED_AT = NOW - 20 * DAY


def _followup_title() -> str:
    return adversarial.FOLLOWUP_TITLE.format(target=f"{REPO}#{MERGE_PR}", short="68aae39")


def _followup_issue(*, state: str = "CLOSED", closing=None) -> dict:
    return {
        "number": FOLLOWUP_ISSUE,
        "title": _followup_title(),
        "body": f"merged PR {REPO}#{MERGE_PR} at head",
        "state": state,
        "closedByPullRequestsReferences": (
            closing
            if closing is not None
            else [
                {
                    "number": REPAIR_PR,
                    "repository": {"nameWithOwner": REPO},
                }
            ]
        ),
    }


class ReviewFollowupSearch:
    """The adversarial follow-up issue read for one repo."""

    def __init__(self, issues: dict[str, list] | None = None, *, fail=None):
        self.issues = issues or {}
        self.fail = fail
        self.calls: list[str] = []

    def __call__(self, repo):
        self.calls.append(repo)
        if self.fail and self.fail(repo):
            return None, False
        rows = self.issues.get(repo, [])
        return rows, True


class RepairPrView:
    """`gh pr view` answers for repair PR file checks."""

    def __init__(self, prs: dict[tuple[str, int], dict]):
        self.prs = prs

    def __call__(self, repo, number):
        return self.prs.get((repo, number))


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(ds, "_run_json", lambda args, **_kw: [])
    monkeypatch.setattr(ds, "_REVIEW_REPAIR_PR", {})
    return tmp_path


def test_repaired_review_finding_marks_the_original_as_broken(brain):
    """Live shape: #1756 durable until follow-up #1766 closes on repair #1767 with product code."""
    _merged("orig", REPO, MERGE_PR, MERGED_AT)
    merge_pr = _pr(MERGE_PR, MERGED_AT)
    repair_pr = {
        "number": REPAIR_PR,
        "state": "MERGED",
        "mergedAt": _iso(MERGED_AT + 2 * 3600),
        "files": [{"path": "src/playbook_miner.py"}, {"path": "tests/test_playbook_miner.py"}],
    }
    review = ReviewFollowupSearch({REPO: [_followup_issue()]})
    _sweep(
        PrView({(REPO, MERGE_PR): merge_pr}),
        FixSearch(),
        _review_fn=review,
        _repair_pr_fn=RepairPrView({(REPO, REPAIR_PR): repair_pr}),
    )
    durability, _fclass, notes = _row("orig")
    assert durability == "broke_later", (durability, notes)
    assert f"#{FOLLOWUP_ISSUE}" in notes and f"#{REPAIR_PR}" in notes, notes
    assert review.calls == [REPO]


def test_finding_closed_without_a_repair_stays_durable(brain):
    """Follow-up closed as not planned (no closing PR) leaves the original merge durable."""
    _merged("orig", REPO, MERGE_PR, MERGED_AT)
    merge_pr = _pr(MERGE_PR, MERGED_AT)
    review = ReviewFollowupSearch(
        {REPO: [_followup_issue(state="CLOSED", closing=[])]},
    )
    _sweep(
        PrView({(REPO, MERGE_PR): merge_pr}),
        FixSearch(),
        _review_fn=review,
    )
    assert _row("orig")[0] == "durable"


def test_finding_closed_by_doc_only_repair_stays_durable(brain):
    """Follow-up closed with only test/doc changes does not relabel the original merge."""
    _merged("orig", REPO, MERGE_PR, MERGED_AT)
    merge_pr = _pr(MERGE_PR, MERGED_AT)
    repair_pr = {
        "number": REPAIR_PR,
        "state": "MERGED",
        "mergedAt": _iso(MERGED_AT + 2 * 3600),
        "files": [{"path": "tests/test_only.py"}, {"path": "docs/note.md"}],
    }
    review = ReviewFollowupSearch({REPO: [_followup_issue()]})
    _sweep(
        PrView({(REPO, MERGE_PR): merge_pr}),
        FixSearch(),
        _review_fn=review,
        _repair_pr_fn=RepairPrView({(REPO, REPAIR_PR): repair_pr}),
    )
    assert _row("orig")[0] == "durable"


def test_followup_still_open_keeps_the_row_pending(brain):
    _merged("orig", REPO, MERGE_PR, MERGED_AT)
    review = ReviewFollowupSearch({REPO: [_followup_issue(state="OPEN", closing=[])]})
    res = _sweep(
        PrView({(REPO, MERGE_PR): _pr(MERGE_PR, MERGED_AT)}),
        FixSearch(),
        _review_fn=review,
    )
    assert _row("orig")[0] == "pending"
    assert res["fix_search"]["uncovered"] == 1


def test_hermetic_sweep_without_review_fn_never_calls_live_followup_search(brain, monkeypatch):
    """Injected sweeps must not hit `gh issue list` when tests omit `_review_fn`."""

    def _live_fetch_must_not_run(_repo):
        raise AssertionError("live adversarial follow-up search must not run in hermetic sweeps")

    monkeypatch.setattr(ds, "_fetch_repo_review_followups", _live_fetch_must_not_run)
    _merged("orig", REPO, MERGE_PR, MERGED_AT)
    _sweep(
        PrView({(REPO, MERGE_PR): _pr(MERGE_PR, MERGED_AT)}),
        FixSearch(),
    )


def test_a_sweep_without_injected_readers_reads_follow_ups(brain, monkeypatch):
    """The production call injects nothing, so it must read the follow-up issues itself (#2186)."""
    followup_calls: list[str] = []

    def _record_followups(repo):
        followup_calls.append(repo)
        return [_followup_issue()], True

    monkeypatch.setattr(ds, "refresh_verifier_verdicts", lambda **_kw: {})
    monkeypatch.setattr(ds, "_post_merge_rechecks", lambda **_kw: {})
    monkeypatch.setattr(
        ds,
        "_gh_answer",
        PrView({(REPO, MERGE_PR): _pr(MERGE_PR, MERGED_AT)}),
    )
    monkeypatch.setattr(
        ds,
        "_fetch_repo_fix_prs",
        lambda _repo, _since, _until=None: ([], True),
    )
    monkeypatch.setattr(ds, "_fetch_repo_review_followups", _record_followups)
    _merged("orig", REPO, MERGE_PR, MERGED_AT)
    ds.sweep_durability(_now=NOW)
    assert followup_calls == [REPO]


def test_review_followup_backfill_preserves_same_issue_reread_stamp(brain, monkeypatch):
    """Same sweep: same-issue backfill stamps notes; review-followup backfill appends, not replaces."""
    monkeypatch.setenv("ORCH_STATE_DIR", str(brain))
    monkeypatch.setattr(ds, "_run_json", lambda args, **_kw: [])
    _merged("dual", REPO, MERGE_PR, MERGED_AT)
    feedback.record_outcome(
        "dual",
        durability="durable",
        notes="durability_sweep: held 20d; no later fix PR states it repairs this change",
    )
    with feedback._conn() as c:
        c.execute("UPDATE outcomes SET durability_checked_ts=? WHERE run_id='dual'", (NOW - DAY,))
    result = ds.sweep_durability(
        _gh=PrView({(REPO, MERGE_PR): _pr(MERGE_PR, MERGED_AT)}),
        _fix_fn=FixSearch(),
        _now=NOW,
        _verifier_fetch_fn=lambda _repo, _nums: {},
        _review_fn=lambda _repo: ([], True),
    )
    assert result["same_issue"]["confirmed"] == 1, result["same_issue"]
    assert result["review_followup"]["confirmed"] == 1, result["review_followup"]
    with feedback._conn() as c:
        notes = c.execute("SELECT notes FROM outcomes WHERE run_id='dual'").fetchone()[0]
    assert ds.SAME_ISSUE_REREAD in notes and ds.REVIEW_FOLLOWUP_REREAD in notes, notes


def test_deliberate_break_empty_followup_read_does_not_mark_broke_later(brain):
    """Wiring pin: with no follow-up issues read, the #1756/#1766/#1767 repair is invisible."""

    class EmptyReview(ReviewFollowupSearch):
        def __call__(self, repo):
            return [], True

    _merged("break", REPO, MERGE_PR, MERGED_AT)
    repair_pr = {
        "number": REPAIR_PR,
        "state": "MERGED",
        "mergedAt": _iso(MERGED_AT + 2 * 3600),
        "files": [{"path": "src/playbook_miner.py"}],
    }
    _sweep(
        PrView({(REPO, MERGE_PR): _pr(MERGE_PR, MERGED_AT)}),
        FixSearch(),
        _review_fn=EmptyReview(),
        _repair_pr_fn=RepairPrView({(REPO, REPAIR_PR): repair_pr}),
    )
    assert _row("break")[0] != "broke_later"


BEFORE_RULE = ds.REVIEW_FOLLOWUP_RULE_FROM_TS - 30 * 86400
AFTER_RULE = ds.REVIEW_FOLLOWUP_RULE_FROM_TS + 3600


def _durable_backfill_row(
    run_id: str, checked_ts: int, *, durability="durable", notes="durability_sweep: durable"
):
    feedback.record_run(run_id, f"{REPO}#{run_id[1:]}", "implementation", "codex", pr_number=None)
    feedback.record_outcome(run_id, merged=True, durability=durability, notes=notes)
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET durability_checked_ts=? WHERE run_id=?", (checked_ts, run_id)
        )


def test_review_followup_backfill_selects_durable_rows_judged_before_the_rule(brain):
    """One-time re-read pool: pre-rule durable rows without REVIEW_FOLLOWUP_REREAD, newest first."""
    _durable_backfill_row("f1", BEFORE_RULE)
    _durable_backfill_row("f2", BEFORE_RULE + 60)
    _durable_backfill_row("f3", AFTER_RULE)
    _durable_backfill_row(
        "f4", BEFORE_RULE, notes=f"durability_sweep: ok; {ds.REVIEW_FOLLOWUP_REREAD} 2026-12-24"
    )
    _durable_backfill_row("f5", BEFORE_RULE, durability="broke_later")
    rows, remaining = ds._review_followup_backfill_runs(limit=1)
    assert remaining == 2
    assert [r["run_id"] for r in rows] == ["f2"]


def test_review_followup_backfill_kill_switch_selects_nothing(brain, monkeypatch):
    _durable_backfill_row("f1", BEFORE_RULE)
    monkeypatch.setenv(ds.REVIEW_FOLLOWUP_RECHECK_SWITCH, "0")
    assert ds._review_followup_backfill_runs() == ([], None)


def _summary_line(review: dict) -> str:
    base = {
        "checked": 0,
        "judged": 0,
        "durable": 0,
        "reverted": 0,
        "reopened": 0,
        "abandoned": 0,
        "broke_later": 0,
        "unjudgeable": 0,
        "truncated": {"selected": 0},
        "restated": {"selected": 0},
        "same_issue": {"remaining": 0},
        "skipped": 0,
        "fix_search": {"covered": 0, "uncovered": 0, "closed": 0, "unstated": 0},
        "details": [],
        "retry_closed": 0,
        "drains": dict.fromkeys(ds.DRAINS, 0),
        "drainable": 0,
        "undrainable": 0,
    }
    base["review_followup"] = review
    return ds.summary_line(base)


def test_review_followup_backfill_summary_prints_changed_and_unread_counts():
    """Backfill reports how many rows relabeled (broke_later) and how many it could not read (unread)."""
    assert "review-followup backfill fully drained" in _summary_line({"remaining": 0})
    review = {
        "remaining": 4,
        "selected": 2,
        "broke_later": 1,
        "confirmed": 0,
        "closed": 0,
        "waiting": 0,
        "unread": 1,
        "role_runs": 0,
        "stuck": 0,
    }
    line = _summary_line(review)
    assert (
        "review-followup backfill 4 remaining before this run, re-read 2 "
        "(broke_later 1, confirmed 0, closed 0, waiting 0, unread 1, role runs 0)"
    ) in line, line
    review["counted"] = "after"
    assert "review-followup backfill 4 remaining after this run, re-read 2" in _summary_line(review)
