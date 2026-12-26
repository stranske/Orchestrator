"""Durable rows judged before the same-issue rule are read once more under it (2026-12-12).

THE GAP. The sweep labels a merged row once; the same-issue rule (#1750) therefore reached only
merges whose grace ended after its deploy, and the repairs that motivated it (#457 repaired by #478
through issue #417, #474 by #477, #473 by #483) stayed `durable`. The backfill selects `durable` rows
checked before SAME_ISSUE_RULE_FROM_TS that do not yet carry SAME_ISSUE_REREAD, newest first, up to
a per-run limit, and prints how many remain.
"""

from __future__ import annotations

import pytest

import durability_sweep as ds
import feedback

REPO = "stranske/Orchestrator"
MERGED = ds.SAME_ISSUE_RULE_FROM_TS - 40 * 86400
BEFORE = ds.SAME_ISSUE_RULE_FROM_TS - 30 * 86400
AFTER = ds.SAME_ISSUE_RULE_FROM_TS + 3600


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.delenv(ds.SAME_ISSUE_RECHECK_SWITCH, raising=False)
    return tmp_path


def _durable(run_id: str, checked_ts: int, *, durability="durable", notes="durability_sweep: ok"):
    feedback.record_run(run_id, f"{REPO}#{run_id[1:]}", "implementation", "codex", pr_number=None)
    feedback.record_outcome(run_id, merged=True, durability=durability, notes=notes)
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET durability_checked_ts=? WHERE run_id=?", (checked_ts, run_id)
        )


def test_selects_only_durable_rows_judged_before_the_rule_newest_first(brain):
    _durable("r1", BEFORE)
    _durable("r2", BEFORE + 60)
    _durable("r3", AFTER)  # judged under the rule already
    _durable("r4", BEFORE, notes=f"durability_sweep: ok; {ds.SAME_ISSUE_REREAD} 2026-12-13")
    _durable("r5", BEFORE, durability="broke_later")
    _durable("r6", BEFORE, notes=f"durability_sweep: held 7d; {ds.TRUNCATED_FIX_READ} 200")
    rows, remaining = ds._same_issue_backfill_runs(limit=1)
    assert remaining == 2
    assert [r["run_id"] for r in rows] == ["r2"]
    assert rows[0]["judged_ts"] == BEFORE + 60


def test_the_kill_switch_selects_nothing(brain, monkeypatch):
    _durable("r1", BEFORE)
    monkeypatch.setenv(ds.SAME_ISSUE_RECHECK_SWITCH, "0")
    assert ds._same_issue_backfill_runs() == ([], None)  # off, never "none remaining"


def _summary() -> dict:
    return {
        "same_issue": dict.fromkeys(
            (
                "selected",
                "remaining",
                "broke_later",
                "confirmed",
                "closed",
                "waiting",
                "role_runs",
                "stuck",
            ),
            0,
        ),
        "details": [],
    }


def _recheck(monkeypatch, line, *, issues=({"number": 417},)):
    recorded: list[dict] = []
    monkeypatch.setattr(feedback, "record_outcome", lambda run_id, **kw: recorded.append(kw))
    monkeypatch.setattr(ds, "same_issue_line_check", lambda *_a: line)
    monkeypatch.setattr(ds, "same_issue_closing_pr_count", lambda *_a: 2)
    fix = {
        "number": 478,
        "title": "docs(prompt): fix the diagram after comparison",
        "body": "Removes conflict markers.",
        "createdAt": ds._search_ts(MERGED + 3600),
        "mergedAt": ds._search_ts(MERGED + 7200),
        "mergeCommit": {"oid": "repair478"},
        "closingIssuesReferences": [{"number": 417}],
    }
    cache = {
        REPO: {
            "since": MERGED - 1,
            "covered_from": MERGED - 1,
            "items": {478: fix},
            "reads": 1,
            "error": None,
        }
    }
    pr = {
        "repo": REPO,
        "number": 457,
        "mergedAt": ds._search_ts(MERGED),
        "mergeCommit": {"oid": "merge457"},
        "closingIssuesReferences": list(issues),
    }
    run = {
        "run_id": "r457",
        "target": f"{REPO}#457",
        "notes": "durability_sweep: ok",
        "judged_ts": BEFORE,
    }
    summary = _summary()
    ds._recheck_same_issue(
        summary,
        run,
        pr,
        fix_cache=cache,
        fix_since={REPO: MERGED - 1},
        clocks={},
        now=AFTER,
        dry_run=False,
    )
    return summary, recorded


def test_a_same_issue_repair_relabels_the_row_broke_later(brain, monkeypatch):
    summary, recorded = _recheck(monkeypatch, True)
    assert summary["same_issue"]["broke_later"] == 1
    assert recorded[0]["durability"] == "broke_later"
    assert "closes the same issue #417" in recorded[0]["notes"]
    assert ds.SAME_ISSUE_REREAD in recorded[0]["notes"]
    # The gap is merge -> repair merge (2 h here), never merge -> the old verdict (BEFORE).
    assert "it merged 0d after this change" in recorded[0]["notes"], recorded[0]["notes"]
    assert "held" not in recorded[0]["notes"], recorded[0]["notes"]


def test_no_repair_keeps_the_verdict_and_marks_the_row_read(brain, monkeypatch):
    summary, recorded = _recheck(monkeypatch, False)
    assert summary["same_issue"]["confirmed"] == 1
    assert "durability" not in recorded[0]  # the verdict stands
    assert recorded[0]["notes"].startswith("durability_sweep: ok; " + ds.SAME_ISSUE_REREAD)


def test_an_unread_line_check_waits_and_records_nothing(brain, monkeypatch):
    summary, recorded = _recheck(monkeypatch, None)
    assert summary["same_issue"]["waiting"] == 1 and recorded == []


def test_the_summary_line_prints_what_remains_and_what_drained():
    summary = {"same_issue": {"remaining": 0}}
    assert "same-issue backfill fully drained" in _line(summary)
    summary["same_issue"] = {
        "remaining": 5,
        "selected": 3,
        "broke_later": 1,
        "confirmed": 2,
        "closed": 0,
        "waiting": 0,
        "role_runs": 0,
        "stuck": 0,
    }
    assert "same-issue backfill 5 remaining before this run, re-read 3 (broke_later 1" in _line(
        summary
    )
    summary["same_issue"]["counted"] = "after"
    assert "same-issue backfill 5 remaining after this run, re-read 3" in _line(summary)


def test_a_switched_off_backfill_never_reads_as_drained(monkeypatch):
    """Latched-gate question 4: off and drained are two answers, so two sentinels."""
    monkeypatch.setenv(ds.SAME_ISSUE_RECHECK_SWITCH, "0")
    assert ds._same_issue_backfill_runs() == ([], None)
    line = _line({"same_issue": {"remaining": None}})
    assert f"same-issue backfill off ({ds.SAME_ISSUE_RECHECK_SWITCH}=0)" in line, line
    assert "same-issue backfill fully drained" not in line, line


def _line(same: dict) -> str:
    """The real summary renderer, fed a minimal summary."""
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
        "skipped": 0,
        "fix_search": {"covered": 0, "uncovered": 0, "closed": 0, "unstated": 0},
        "restated": {"selected": 0},
        "details": [],
        "retry_closed": 0,
    }
    base.update(same)
    return ds.summary_line(base)


def test_the_sweep_itself_reads_the_backfill(brain, monkeypatch):
    """Wiring: sweep_durability selects a pre-rule durable row and re-reads it, in its own run."""
    from test_durability_fix_search_coverage import DAY, NOW, FixSearch, PrView, _merged, _pr

    monkeypatch.setenv("ORCH_STATE_DIR", str(brain))
    monkeypatch.setattr(ds, "_run_json", lambda args, **_kw: [])  # revert checks find nothing
    merged_at = NOW - 20 * DAY
    _merged("old", "o/r", 101, merged_at)
    feedback.record_outcome("old", durability="durable", notes="durability_sweep: durable")
    with feedback._conn() as c:
        c.execute("UPDATE outcomes SET durability_checked_ts=? WHERE run_id='old'", (NOW - DAY,))
    result = ds.sweep_durability(
        _gh=PrView({("o/r", 101): _pr(101, merged_at)}),
        _fix_fn=FixSearch(),
        _now=NOW,
        _verifier_fetch_fn=lambda _repo, _nums: {},
        _review_fn=lambda _repo: ([], True),
    )
    assert result["same_issue"]["selected"] == 1, result["same_issue"]
    assert result["same_issue"]["confirmed"] == 1, result["same_issue"]
    with feedback._conn() as c:
        notes = c.execute("SELECT notes FROM outcomes WHERE run_id='old'").fetchone()[0]
    assert ds.SAME_ISSUE_REREAD in notes
    # The run that read the last row says so: remaining is counted after its own write.
    assert result["same_issue"]["remaining_before"] == 1, result["same_issue"]
    assert result["same_issue"]["remaining"] == 0, result["same_issue"]
    assert "same-issue backfill fully drained" in result["line"], result["line"]


def test_the_recount_runs_when_nothing_was_selected(brain, monkeypatch):
    """A row that becomes eligible during the run (none selected before it) is still counted."""
    calls = {"n": 0}

    def backfill(limit=ds.SAME_ISSUE_BACKFILL_PER_RUN):
        calls["n"] += 1
        return ([], 0) if calls["n"] == 1 else ([], 1)  # empty before, one eligible after

    monkeypatch.setattr(ds, "_same_issue_backfill_runs", backfill)
    monkeypatch.setattr(ds, "_pending_merged_runs", lambda: [])
    result = ds.sweep_durability(
        _now=AFTER,
        _verifier_fetch_fn=lambda _repo, _nums: {},
        _review_fn=lambda _repo: ([], True),
    )
    assert result["same_issue"]["selected"] == 0, result["same_issue"]
    assert result["same_issue"]["remaining"] == 1, result["same_issue"]
    assert "same-issue backfill 1 remaining after this run" in result["line"], result["line"]


def test_a_stated_repair_found_by_the_backfill_leaves_the_verdict_to_its_owner(brain, monkeypatch):
    recorded: list[dict] = []
    monkeypatch.setattr(feedback, "record_outcome", lambda run_id, **kw: recorded.append(kw))
    monkeypatch.setattr(
        ds,
        "_fix_followup_status",
        lambda *a, **k: (
            ds.STATED_REPAIR,
            "later fix PR #9 states it repairs this change",
            {"number": 9, "title": "", "body": "", "sentence": ""},
        ),
    )
    pr = {"repo": REPO, "number": 457, "mergedAt": ds._search_ts(MERGED)}
    run = {
        "run_id": "r457",
        "target": f"{REPO}#457",
        "notes": "durability_sweep: ok",
        "judged_ts": BEFORE,
    }
    summary = _summary()
    ds._recheck_same_issue(
        summary, run, pr, fix_cache={}, fix_since={}, clocks={}, now=AFTER, dry_run=False
    )
    assert summary["same_issue"]["confirmed"] == 1 and "durability" not in recorded[0]


def _closure_row(
    run_id: str,
    issue_num: int,
    checked_ts: int | None,
    *,
    durability: str | None = "durable",
    notes: str,
    task_type: str = ds.CLOSURE_TASK_TYPE,
):
    feedback.record_run(
        run_id,
        f"{REPO}#{issue_num}",
        task_type,
        "orchestrator",
        mode="deterministic",
        source="orchestrator_local",
        ts=MERGED,
        rationale="closer-core disposition met: rule",
    )
    feedback.record_outcome(
        run_id,
        adjudicated_verdict="PASS",
        durability=durability,
        notes=notes,
    )
    if checked_ts is not None:
        with feedback._conn() as c:
            c.execute(
                "UPDATE outcomes SET durability_checked_ts=? WHERE run_id=?",
                (checked_ts, run_id),
            )


def test_selects_sweep_judged_closer_core_closure_rows_with_null_merged(brain):
    """Closer-core closure rows keep merged=NULL by design; pre-rule sweep-judged ones must backfill."""
    _closure_row(
        "closer-core:a",
        2019,
        BEFORE,
        notes=(
            "durability_sweep: held 19d; no revert PR or base-branch revert commit found; "
            "no later fix PR found; judged #2020 (named in the outcome notes)"
        ),
    )
    _closure_row(
        "closer-core:b",
        2029,
        BEFORE + 60,
        notes=(
            "durability_sweep: held 19d; no revert PR or base-branch revert commit found; "
            "no later fix PR found; judged #2030 (named in the outcome notes)"
        ),
    )
    # Must NOT be selected: pre-#1692 legacy record-time constant (never judged by the sweep).
    _closure_row(
        "closer-core:legacy",
        2039,
        BEFORE,
        notes="closer-core met (closed by lane); PR #2040",
    )
    # Must NOT be selected: already re-read under the same-issue rule.
    _closure_row(
        "closer-core:reread",
        2049,
        BEFORE,
        notes=(
            "durability_sweep: held 19d; judged #2050 (named in the outcome notes); "
            f"{ds.SAME_ISSUE_REREAD} 2026-12-13 up to this verdict"
        ),
    )
    # Must NOT be selected: judged after the same-issue rule deployed.
    _closure_row(
        "closer-core:after",
        2059,
        AFTER,
        notes="durability_sweep: held 19d; judged #2060 (named in the outcome notes)",
    )
    # Must NOT be selected: cut-short fix read belongs to the truncated re-check.
    _closure_row(
        "closer-core:truncated",
        2069,
        BEFORE,
        notes=(
            f"durability_sweep: held 19d; {ds.TRUNCATED_FIX_READ} 200; "
            "judged #2070 (named in the outcome notes)"
        ),
    )
    # Must NOT be selected: another closer (supervisor-close) or non-closure row with merged=NULL.
    _closure_row(
        "supervisor-close:x",
        2079,
        BEFORE,
        notes="Supervisor closure action confirmed; rule=r; merge=abc",
    )
    _closure_row(
        "other:unmerged",
        2089,
        BEFORE,
        task_type="implementation",
        notes="durability_sweep: held 19d; judged #2090 (named in the outcome notes)",
    )

    rows, remaining = ds._same_issue_backfill_runs(limit=1)
    assert remaining == 2
    assert [r["run_id"] for r in rows] == ["closer-core:b"]
    assert ds._state_lookup_target(rows[0]) == f"{REPO}#2030"

    all_rows, total_remaining = ds._same_issue_backfill_runs(limit=10)
    assert total_remaining == 2
    assert [r["run_id"] for r in all_rows] == ["closer-core:b", "closer-core:a"]


def test_sweep_rechecks_closer_core_closure_row_via_judged_pr_and_relabels_broke_later(
    brain, monkeypatch
):
    """End-to-end: a sweep-judged closer-core row (merged=NULL) is re-read via its judged PR
    and relabelled broke_later on a same-issue repair without setting merged=1."""
    from test_durability_fix_search_coverage import DAY, FixSearch, PrView, _pr

    monkeypatch.setenv("ORCH_STATE_DIR", str(brain))
    monkeypatch.setattr(ds, "_run_json", lambda args, **_kw: [])
    monkeypatch.setattr(ds, "same_issue_line_check", lambda *_a: True)
    monkeypatch.setattr(ds, "same_issue_closing_pr_count", lambda *_a: 2)

    merged_at = BEFORE - 20 * DAY
    # Step 1: initial pending closer-core row judged durable BEFORE the same-issue rule.
    _closure_row(
        "closer-core:repair",
        2019,
        None,
        durability=None,
        notes="closer-core met (closed by lane); PR #2020",
    )
    pr_2020 = {
        **_pr(2020, merged_at),
        "closingIssuesReferences": [{"number": 2019, "repository": {"nameWithOwner": REPO}}],
    }
    first = ds.sweep_durability(
        _gh=PrView({(REPO, 2020): pr_2020}),
        _fix_fn=FixSearch(),
        _now=BEFORE,
        _verifier_fetch_fn=lambda _repo, _nums: {},
        _review_fn=lambda _repo: ([], True),
    )
    assert first["durable"] == 1, first["line"]
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET durability_checked_ts=? WHERE run_id='closer-core:repair'",
            (BEFORE,),
        )
        dur, merged, notes = c.execute(
            "SELECT durability, merged, notes FROM outcomes WHERE run_id='closer-core:repair'"
        ).fetchone()
    assert (
        dur == "durable" and merged is None and "judged #2020 (named in the outcome notes)" in notes
    )

    # Step 2: backfill sweep after the rule deploys sees a same-issue repair PR #2025.
    repair_pr = {
        "number": 2025,
        "title": "fix: repair issue 2019 regression",
        "body": "Fixes the bug left behind.",
        "createdAt": ds._search_ts(merged_at + 3600),
        "mergedAt": ds._search_ts(merged_at + 7200),
        "mergeCommit": {"oid": "repair2025"},
        "closingIssuesReferences": [{"number": 2019, "repository": {"nameWithOwner": REPO}}],
    }
    second = ds.sweep_durability(
        _gh=PrView({(REPO, 2020): pr_2020}),
        _fix_fn=FixSearch({REPO: [repair_pr]}),
        _now=AFTER,
        _verifier_fetch_fn=lambda _repo, _nums: {},
        _review_fn=lambda _repo: ([], True),
    )
    assert second["same_issue"]["remaining_before"] == 1, second["same_issue"]
    assert second["same_issue"]["remaining"] == 0, second["same_issue"]  # counted after its write
    assert second["same_issue"]["selected"] == 1, second["same_issue"]
    assert second["same_issue"]["broke_later"] == 1, second["same_issue"]
    assert second["same_issue"]["closed"] == 0, second["same_issue"]
    with feedback._conn() as c:
        dur, merged, notes = c.execute(
            "SELECT durability, merged, notes FROM outcomes WHERE run_id='closer-core:repair'"
        ).fetchone()
    assert dur == "broke_later"
    assert merged is None, "backfill must not set merged=1 on a closer-core closure row"
    assert "closes the same issue #2019" in notes and ds.SAME_ISSUE_REREAD in notes
    assert "judged #2020 (named in the outcome notes)" in notes
    assert ds._same_issue_backfill_runs() == ([], 0)


def test_sweep_confirms_closer_core_closure_row_and_drains_backfill(brain, monkeypatch):
    """When no same-issue repair exists, the closer-core row stays durable (merged=NULL) and drains."""
    from test_durability_fix_search_coverage import DAY, FixSearch, PrView, _pr

    monkeypatch.setenv("ORCH_STATE_DIR", str(brain))
    monkeypatch.setattr(ds, "_run_json", lambda args, **_kw: [])

    merged_at = BEFORE - 20 * DAY
    _closure_row(
        "closer-core:ok",
        3019,
        BEFORE,
        notes=(
            "durability_sweep: held 20d; no revert PR or base-branch revert commit found; "
            "no later fix PR found; judged #3020 (named in the outcome notes)"
        ),
    )
    pr_3020 = {
        **_pr(3020, merged_at),
        "closingIssuesReferences": [{"number": 3019, "repository": {"nameWithOwner": REPO}}],
    }
    res = ds.sweep_durability(
        _gh=PrView({(REPO, 3020): pr_3020}),
        _fix_fn=FixSearch(),
        _now=AFTER,
        _verifier_fetch_fn=lambda _repo, _nums: {},
        _review_fn=lambda _repo: ([], True),
    )
    assert res["same_issue"]["remaining_before"] == 1, res["same_issue"]
    assert res["same_issue"]["remaining"] == 0, res["same_issue"]  # counted after its write
    assert res["same_issue"]["selected"] == 1, res["same_issue"]
    assert res["same_issue"]["confirmed"] == 1, res["same_issue"]
    assert res["same_issue"]["closed"] == 0, res["same_issue"]
    with feedback._conn() as c:
        dur, merged, notes = c.execute(
            "SELECT durability, merged, notes FROM outcomes WHERE run_id='closer-core:ok'"
        ).fetchone()
    assert dur == "durable" and merged is None
    assert "judged #3020 (named in the outcome notes)" in notes
    assert ds.SAME_ISSUE_REREAD in notes
    assert ds._same_issue_backfill_runs() == ([], 0)
    # Closer-core rows still never join verifier PR claims.
    found, inherited = ds._verifier_claims()
    assert (REPO.lower(), 3020) not in found and (REPO.lower(), 3020) not in inherited


def test_judged_pr_target_recovers_pr_even_when_note_quotes_another_pr():
    run = {
        "run_id": "closer-core:q",
        "target": f"{REPO}#100",
        "task_type": ds.CLOSURE_TASK_TYPE,
        "notes": (
            "durability_sweep: later fix PR #99 merged earlier; "
            "judged #2020 (named in the outcome notes)"
        ),
    }
    assert ds._state_lookup_target(run) == f"{REPO}#2020"
