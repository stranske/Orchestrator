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
    assert ds._same_issue_backfill_runs() == ([], 0)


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
    fix = {
        "number": 478,
        "title": "docs(prompt): fix the diagram after comparison",
        "body": "Removes conflict markers.",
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
    assert "same-issue backfill 5 remaining, re-read 3 (broke_later 1" in _line(summary)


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
    )
    assert result["same_issue"]["selected"] == 1, result["same_issue"]
    assert result["same_issue"]["confirmed"] == 1, result["same_issue"]
    with feedback._conn() as c:
        notes = c.execute("SELECT notes FROM outcomes WHERE run_id='old'").fetchone()[0]
    assert ds.SAME_ISSUE_REREAD in notes


def test_a_stated_repair_found_by_the_backfill_leaves_the_verdict_to_its_owner(brain, monkeypatch):
    recorded: list[dict] = []
    monkeypatch.setattr(feedback, "record_outcome", lambda run_id, **kw: recorded.append(kw))
    monkeypatch.setattr(
        ds,
        "_fix_followup_status",
        lambda *a, **k: (True, "later fix PR #9 states it repairs this change"),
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
