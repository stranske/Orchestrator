"""lane_hooks verdict bars (2026-12-20): clean delivery, a bar per pair, and whether arrivals reach it."""

from __future__ import annotations

import json
import math

import pytest

import lane_hooks as lh

DAY = 86400
T0 = lh.CLEAN_FROM + DAY  # one assignment inside the pre-registered window
LATE = T0 + 30 * DAY  # a clock long after every window here closed


def _reader(hook, rows, repairs=None, durable=None, now=LATE, merges=None):
    return lh.clean_outcome(
        hook,
        now=now,
        rows=rows,
        repairs=repairs or {},
        durable=durable or (lambda repo, pr: None),
        merges=merges or {},
    )


def _row(disposition, at, pr=7, **extra):
    return {"disposition": disposition, "ts": at, "pr": pr, **extra}


# ---- the measure -------------------------------------------------------------------------------


def test_a_delivery_inside_the_window_with_only_the_decisions_own_repair_is_clean():
    rows = {"o/r#1": [_row("met", T0 + 3600)]}
    repairs = {"o/r#1": [T0 + 300]}  # the decision's own dispatch
    assert _reader("closer:repair", rows, repairs)("o/r#1", T0) is True


def test_a_second_repair_before_the_delivery_is_rework():
    rows = {"o/r#1": [_row("met", T0 + 9 * 3600)]}
    repairs = {"o/r#1": [T0 + 300, T0 + 4 * 3600]}
    assert _reader("closer:repair", rows, repairs)("o/r#1", T0) is False
    # at opener:start the decision dispatches no repair, so the first one is already rework
    assert _reader("opener:start", rows, {"o/r#1": [T0 + 300]})("o/r#1", T0) is False


def test_nothing_is_read_until_the_window_closes():
    rows = {"o/r#1": [_row("met", T0 + 3600)]}
    open_window = _reader("closer:repair", rows, now=T0 + lh.CLEAN_READ_S - 1)
    assert open_window("o/r#1", T0) is None
    assert _reader("closer:repair", rows, now=T0 + lh.CLEAN_READ_S)("o/r#1", T0) is True


# #1931: closer-core/outcomes.jsonl records issue closures only (0 of 1,229 rows name an orphan PR),
# while closer:stall and closer:repair assign arms to orphan PRs. Measured 2026-12-20 before this fix:
# 40 of 81 window-closed redirect-plan assignments were orphan PRs, every one scored False.
def test_an_orphan_pr_is_judged_by_its_own_merge_not_by_a_missing_closure_row(tmp_path):
    journal = tmp_path / "rounds.jsonl"
    journal.write_text(
        json.dumps(
            {
                "ts": "2026-12-22T01:00:00Z",
                "items": [
                    {
                        "action": "merge",
                        "pr": 5,
                        "target": "o/r#5",
                        "merge": {"executed": True, "blocked": False},
                    }
                ],
            }
        )
        + "\n"
    )
    for hook in ("closer:repair", "closer:stall"):
        read = lh.clean_outcome(
            hook, now=LATE, rows={}, rounds_path=journal, durable=lambda repo, pr: None
        )
        assert read("o/r#5", T0) is True

    merged = {"o/r#5": [T0 + 3600]}
    # an orphan the closer never merged inside the window delivered nothing
    assert _reader("closer:stall", {}, merges={"o/r#5": []})("o/r#5", T0) is False
    late = {"o/r#5": [T0 + lh.CLEAN_WINDOW_S + 60]}
    assert _reader("closer:stall", {}, merges=late)("o/r#5", T0) is False
    # the same rework and durability rules as a closed issue
    rework = {"o/r#5": [T0 + 300, T0 + DAY]}
    assert _reader("closer:stall", {}, rework, merges=merged)("o/r#5", T0) is False
    broke = _reader("closer:stall", {}, durable=lambda repo, pr: False, merges=merged)
    assert broke("o/r#5", T0) is False
    # an issue target with no closure row is still a failure, not unknown
    assert _reader("closer:repair", {}, merges=merged)("o/r#1", T0) is False


def test_the_orphan_merge_index_reads_executed_merges_and_observed_merges(tmp_path):
    log = tmp_path / "rounds.jsonl"
    items = [
        {
            "action": "merge",
            "pr": 5,
            "target": "o/r#5",
            "merge": {"executed": True, "blocked": False},
        },
        {
            "action": "merge",
            "pr": 6,
            "target": "o/r#6",
            "merge": {"executed": True, "blocked": True},
        },
        {"action": "complete", "pr": 7, "target": "o/r#7", "verdict": "MISSING"},
        {"action": "wait-unmerged", "pr": 8, "target": "o/r#8", "verdict": "UNMERGED"},
        {
            "action": "merge",
            "pr": 11,
            "target": "o/r#11",
            "merge": {"executed": False, "blocked": False},
        },
        {"action": "complete", "pr": 12, "target": "o/r#12", "verdict": "UNMERGED"},
        {"action": "merge", "pr": 10, "target": "o/r#9", "merge": {"executed": True}},  # an issue
    ]
    log.write_text(json.dumps({"ts": "2026-12-22T00:00:00Z", "items": items}) + "\n")
    got = lh._orphan_merges(log)
    stamp = lh._iso_ts("2026-12-22T00:00:00Z")
    assert got == {
        "o/r#5": [stamp],
        "o/r#6": [],
        "o/r#7": [stamp],
        "o/r#8": [],
        "o/r#11": [],
        "o/r#12": [],
    }


# #1931: durability_sweep labels a merge only after GRACE_DAYS (0 of 235 live broke_later/reverted
# labels landed within 7 days), so a read when the delivery window closes could never see one, and the
# cached True was final. The read waits for the label.
def test_the_read_waits_for_the_durability_label_of_a_merge_on_the_windows_last_day():
    import durability_sweep

    assert lh.CLEAN_READ_S >= lh.CLEAN_WINDOW_S + durability_sweep.GRACE_DAYS * DAY
    merged_at = T0 + lh.CLEAN_WINDOW_S - 60
    rows = {"o/r#1": [_row("met", merged_at)]}

    def label(now):
        return lambda repo, pr: (
            False if now >= merged_at + durability_sweep.GRACE_DAYS * DAY else None
        )

    at_window = T0 + lh.CLEAN_WINDOW_S
    assert (
        _reader("closer:repair", rows, durable=label(at_window), now=at_window)("o/r#1", T0) is None
    )
    at_read = T0 + lh.CLEAN_READ_S
    assert _reader("closer:repair", rows, durable=label(at_read), now=at_read)("o/r#1", T0) is False


def test_no_delivery_inside_the_window_is_a_failure_and_obsolete_is_unjudged():
    assert _reader("closer:repair", {})("o/r#1", T0) is False
    late = {"o/r#1": [_row("met", T0 + lh.CLEAN_WINDOW_S + 60)]}
    assert _reader("closer:repair", late)("o/r#1", T0) is False
    assert _reader("closer:repair", {"o/r#1": [_row("obsolete", T0 + 60)]})("o/r#1", T0) is None


def test_follow_up_first_or_redone_after_success_is_not_clean():
    first = {"o/r#1": [_row("followup", T0 + 60)]}
    assert _reader("closer:repair", first)("o/r#1", T0) is False
    redone = {"o/r#1": [_row("met", T0 + 60), _row("parked", T0 + 2 * DAY)]}
    assert _reader("closer:repair", redone)("o/r#1", T0) is False


def test_each_hook_reads_its_own_success_disposition():
    followup = {"o/r#1": [_row("followup", T0 + 60)]}
    assert _reader("closer:stall", followup, {"o/r#1": [T0 + 30]})("o/r#1", T0) is True
    assert _reader("closer:salvage", followup, {"o/r#1": [T0 + 30]})("o/r#1", T0) is True
    evidence = {"o/r#1": [_row("followup", T0 + 60, followup_kind="evidence")]}
    assert _reader("closer:repair", evidence)("o/r#1", T0) is True


def test_a_merge_the_sweep_labelled_broken_fails_and_an_unknown_label_does_not():
    rows = {"o/r#1": [_row("met", T0 + 60, pr=9)]}
    asked = []

    def broke(repo, pr):
        asked.append((repo, pr))
        return False

    assert _reader("closer:repair", rows, durable=broke)("o/r#1", T0) is False
    assert asked == [("o/r", 9)]
    assert _reader("closer:repair", rows, durable=lambda r, p: None)("o/r#1", T0) is True


def test_the_durability_read_excludes_the_learning_excluded_classes(tmp_path):
    import sqlite3

    import feedback

    db = tmp_path / "brain.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE runs (run_id TEXT, target TEXT, pr_number INTEGER)")
    con.execute(
        "CREATE TABLE outcomes (run_id TEXT, merged INTEGER, durability TEXT, failure_class TEXT)"
    )
    excluded = sorted(feedback.LEARNING_EXCLUDED_FAILURE_CLASSES)[0]
    con.execute("INSERT INTO runs VALUES ('a', 'o/r#9', 9)")
    con.execute("INSERT INTO outcomes VALUES ('a', 1, 'broke_later', ?)", (excluded,))
    con.execute("INSERT INTO runs VALUES ('b', 'o/r#10', 10)")
    con.execute("INSERT INTO outcomes VALUES ('b', 1, 'broke_later', NULL)")
    con.commit()
    con.close()
    rows = {"o/r#1": [_row("met", T0 + 60, pr=9)], "o/r#2": [_row("met", T0 + 60, pr=10)]}
    reader = lh.clean_outcome("closer:repair", now=LATE, rows=rows, repairs={}, merges={}, db=db)
    assert reader("o/r#1", T0) is True  # an excluded-class row is unknown, never a failure
    assert reader("o/r#2", T0) is False  # the same label on a learning row is a failure


# ---- the bar -----------------------------------------------------------------------------------


def test_the_registered_n_has_power_for_25_points_at_every_hold_rate_in_range():
    """Exact power of the one-sided Fisher test at 140 invoke / 35 hold judged."""
    bar = lh.CLEAN_BAR
    ni, nh, alpha = bar["invoke_n"], bar["hold_n"], bar["alpha"]
    lo, hi = bar["base_range"]

    def power(p0, p1):
        total = 0.0
        for c in range(nh + 1):
            first = next(
                (a for a in range(ni + 1) if lh.fisher_one_sided(a, ni, c, nh) < alpha), None
            )
            if first is None:
                continue
            ph = math.comb(nh, c) * p0**c * (1 - p0) ** (nh - c)
            total += ph * sum(
                math.comb(ni, a) * p1**a * (1 - p1) ** (ni - a) for a in range(first, ni + 1)
            )
        return total

    bases = [round(lo + 0.05 * k, 2) for k in range(int(round((hi - lo) / 0.05)) + 1)]
    assert bases[0] == lo and bases[-1] == hi
    assert min(power(p, p + bar["effect"]) for p in bases) >= 0.8
    assert max(power(p, p) for p in (0.1, 0.4, 0.65)) <= alpha


def _records(n, *, start, every, hold_every=5):
    return [
        {
            "target": f"o/r#{k}",
            "arm": "hold" if k % hold_every == 0 else "invoke",
            "ts": start + k * every,
        }
        for k in range(n)
    ]


def test_assignments_before_registration_are_not_evidence_and_open_windows_are_pending():
    before = _records(10, start=lh.CLEAN_FROM - 20 * DAY, every=3600)
    after = _records(10, start=T0, every=3600)
    now = T0 + 5 * DAY  # every post-registration window still open
    got = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=now,
        records=before + after,
        reader=lambda t, s: True if s + lh.CLEAN_READ_S <= now else None,
    )
    assert got["counts"]["invoke"] == {"judged": 0, "success": 0, "pending": 8}
    assert got["counts"]["hold"] == {"judged": 0, "success": 0, "pending": 2}


def test_reachability_projects_from_the_measured_arrival_rate():
    now = T0 + 20 * DAY
    # 10 first assignments a day over the last 14 days, none of them read yet
    recs = _records(140, start=now - 14 * DAY + 60, every=DAY / 10)
    got = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=now,
        records=recs,
        reader=lambda t, s: True,
    )
    assert got["rate"] == pytest.approx(10.0)
    c = got["counts"]
    assert c["invoke"]["pending"] + c["hold"]["pending"] == 140  # before their read, on the way
    # the hold arm draws 20% of 10 a day; the invoke arm is short too and the slower one decides
    need_i = 140 - c["invoke"]["judged"] - c["invoke"]["pending"]
    need_h = 35 - c["hold"]["judged"] - c["hold"]["pending"]
    days = max(need_i / 8.0, need_h / 2.0)
    assert got["reach"]["projected"] == pytest.approx(now + days * DAY + lh.CLEAN_READ_S)
    assert got["state"] == (
        "reachable" if got["reach"]["projected"] <= lh._stop_ts(lh.CLEAN_STOP) else "unreachable"
    )


def test_no_arrivals_cannot_reach_and_says_why():
    got = lh.bar_reading(
        "opener:start", "x", {}, status="active", now=T0, records=[], reader=lambda t, s: None
    )
    assert got["state"] == "unreachable" and "no invoke arrivals" in got["reach"]["why"]
    assert "needs a better situation" in lh.format_bar(got)


def test_a_full_bar_is_decided_once_and_frozen():
    recs = _records(200, start=T0, every=600)
    entry: dict = {}
    now = T0 + 60 * DAY
    win = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=now,
        entry=entry,
        records=recs,
        reader=lambda t, s: t.endswith(
            ("1", "2", "3", "4", "6", "7", "8", "9")
        ),  # hold ends in 0/5
    )
    assert win["state"] == "decided" and win["frozen"]["verdict"] == "PASS"
    assert entry["verdict_bar"]["hold"] == [0, 35]
    later = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=now + DAY,
        entry=entry,
        records=recs,
        reader=lambda t, s: True,
    )
    assert later["frozen"]["verdict"] == "PASS" and later["frozen"]["decided_at"] == int(now)


def test_past_the_stop_short_of_n_the_condition_never_arrived():
    after_stop = lh._stop_ts(lh.CLEAN_STOP) + lh.CLEAN_READ_S + DAY  # pre-stop reads due
    got = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=after_stop,
        records=_records(20, start=T0, every=DAY),
        reader=lambda t, s: True,
    )
    assert got["state"] == "never_arrived"
    assert "condition never arrived: 16 of 140 invoke, 4 of 35 hold" in lh.format_bar(got)


def test_an_owner_bar_keeps_its_n_and_reads_its_own_comparison():
    hook, cid = lh.DBV_RESTART
    bar = lh.bar_for(hook, cid)
    assert bar["kind"] == "owner" and bar["invoke_n"] == bar["hold_n"] == 42
    cmp = {
        "invoke": {"assigned": 5, "judged": 3, "success": 1},
        "hold": {"assigned": 2, "judged": 1, "success": 0},
    }
    got = lh.bar_reading(hook, cid, cmp, status="active", now=T0, records=[])
    assert got["counts"]["invoke"] == {"judged": 3, "success": 1, "pending": 2}
    assert lh.arm_shares(hook, cid, "active") == {"invoke": 0.5, "hold": 0.5}


def test_an_unreadable_source_is_named_unmeasured_never_zero():
    def boom(t, s):
        raise OSError("journal gone")

    got = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=LATE,
        records=_records(3, start=T0, every=DAY),
        reader=boom,
    )
    assert "unmeasured" in got and "journal gone" in lh.format_bar(got)
    line = lh.format_reach_summary([{"hook": "closer:repair", "capability": "x", **got}])
    assert line.endswith("unmeasured: x@closer:repair") and "0 of 1" in line


# ---- the pass number on the review -------------------------------------------------------------


def _cmp(*_):
    side = {"assigned": 0, "judged": 0, "success": 0, "maturing": 0, "rate": None}
    return {"invoke": dict(side), "hold": dict(side), "results": {"invoke": [], "hold": []}}


def test_review_prints_each_bar_and_the_pass_number(tmp_path):
    states = {"a": "reachable", "b": "unreachable"}

    def bar_fn(hook, cid, cmp, status, entry):
        reach = {"reachable": states[cid] == "reachable", "projected": T0, "why": ""}
        return {
            "hook": hook,
            "capability": cid,
            "bar": {**lh.CLEAN_BAR, "kind": "clean"},
            "counts": {s: {"judged": 0, "success": 0, "pending": 0} for s in ("invoke", "hold")},
            "rate": 1.0,
            "frozen": None,
            "reach": reach,
            "state": states[cid],
        }

    out = lh.review(
        now=T0,
        hooks={"closer:t": ["a", "b"]},
        path=tmp_path / "s.json",
        compare_fn=_cmp,
        bar_fn=bar_fn,
        write=False,
    )
    assert "verdict bar (clean delivery" in out["lines"][0] and out["lines"][0].endswith(
        "reachable"
    )
    assert out["lines"][-1].startswith(
        "lane hooks: verdict bars reachable by their stop date at the measured arrival rate: 1 of 2"
    )
    assert out["lines"][-1].endswith("need a better situation: b@closer:t")
    assert out["rows"][1]["bar"]["state"] == "unreachable"


def test_a_fully_reachable_set_prints_none_short_not_a_blank():
    """Latched-gate question 4: the drained reading has an input that produces it."""
    rows = [
        {"hook": "h", "capability": c, "state": s}
        for c, s in (("a", "reachable"), ("b", "decided"))
    ]
    line = lh.format_reach_summary(rows)
    assert "2 of 2 hooked pairs (decided 1)" in line and line.endswith("situation: none")


def test_a_stubbed_comparison_never_reads_live_bar_sources(tmp_path):
    out = lh.review(
        now=T0, hooks={"closer:t": ["a"]}, path=tmp_path / "s.json", compare_fn=_cmp, write=False
    )
    assert len(out["lines"]) == 1 and "verdict bar" not in out["lines"][0]


# ---- review findings on #1929 ------------------------------------------------------------------


def _journal(tmp_path, lines):
    path = tmp_path / "rounds.jsonl"
    path.write_text("".join(lines))
    lh._REPAIR_INDEX.clear()
    return path


def _round(ts, target):
    return '{"ts": "%s", "items": [{"action": "repair-dispatch", "target": "%s"}]}' % (ts, target)


def test_the_repair_journal_is_read_from_its_file_and_an_unfinished_last_line_waits(tmp_path):
    path = _journal(
        tmp_path,
        [_round("2026-12-22T00:05:00Z", "o/r#1") + "\n", _round("2026-12-22T01:00:00Z", "o/r#1")],
    )
    got = lh._repair_dispatches(path)
    assert len(got["o/r#1"]) == 1  # the line without its newline is still being written


def test_damaged_repair_evidence_is_unmeasured_not_clean(tmp_path):
    for bad in (
        '{"ts": "2026-12-22T00:05:00Z", "items": [{"action": "repair-dispatch"\n',
        _round("not a time", "o/r#1") + "\n",
    ):
        path = _journal(tmp_path, [bad])
        with pytest.raises(ValueError):
            lh._repair_dispatches(path)
    rows = {"o/r#1": [_row("met", T0 + 60)]}

    def reader(t, s):  # building the reader reads the journal, which raises
        return lh.clean_outcome(
            "closer:repair", now=LATE, rows=rows, rounds_path=path, durable=lambda r, p: None
        )(t, s)

    got = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=LATE,
        records=_records(1, start=T0, every=DAY),
        reader=reader,
    )
    assert "unmeasured" in got and "repair-dispatch" in got["unmeasured"]


def test_an_unreadable_brain_is_unmeasured_not_clean(tmp_path):
    with pytest.raises(RuntimeError):
        lh.clean_outcome(
            "closer:repair",
            now=LATE,
            rows={},
            repairs={},
            merges={},
            db=tmp_path / "no" / "x.db",
        )


def test_a_further_repair_after_the_success_inside_the_window_is_rework():
    rows = {"o/r#1": [_row("met", T0 + 3600)]}
    repairs = {"o/r#1": [T0 + 300, T0 + 2 * DAY]}
    assert _reader("closer:repair", rows, repairs)("o/r#1", T0) is False
    outside = {"o/r#1": [T0 + 300, T0 + lh.CLEAN_WINDOW_S + 60]}
    assert _reader("closer:repair", rows, outside)("o/r#1", T0) is True


def test_assignments_after_the_stop_are_not_evidence_but_a_late_first_read_decides():
    stop = lh._stop_ts(lh.CLEAN_STOP)
    late = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=stop + 60 * DAY,
        records=_records(200, start=stop + DAY, every=600),
        reader=lambda t, s: True,
    )
    assert late["state"] == "never_arrived" and late["frozen"]["judged"] == [0, 0]
    early = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=stop + 60 * DAY,
        records=_records(200, start=T0, every=600),
        reader=lambda t, s: True,
    )
    assert early["state"] == "decided" and early["frozen"]["invoke"][1] == 140


def test_a_closed_window_result_is_kept_and_a_later_label_cannot_change_it():
    entry: dict = {}
    recs = _records(5, start=T0, every=DAY)
    first = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=LATE,
        entry=entry,
        records=recs,
        reader=lambda t, s: True,
    )
    assert first["counts"]["invoke"]["success"] == 4
    later = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=LATE + DAY,
        entry=entry,
        records=recs,
        reader=lambda t, s: False,
    )  # e.g. the sweep said broke_later
    assert later["counts"]["invoke"]["success"] == 4
    assert set(entry["verdict_bar_results"]) == {r["target"] for r in recs}


def test_bar_does_not_cache_success_before_durability_can_be_known(tmp_path):
    import durability_sweep

    hook = "closer:repair"
    target = "o/r#1"
    entry: dict = {}
    records = [{"target": target, "arm": "invoke", "ts": T0}]
    window_end = T0 + lh.CLEAN_WINDOW_S
    merged_at = window_end - 60
    durability_due = merged_at + durability_sweep.GRACE_DAYS * DAY
    rows = {target: [_row("met", merged_at)]}
    journal = tmp_path / "rounds.jsonl"
    journal.touch()

    def read_bar(now):
        reader = lh.clean_outcome(
            hook,
            now=now,
            rows=rows,
            rounds_path=journal,
            durable=lambda repo, pr: False if now >= durability_due else None,
        )
        return lh.bar_reading(
            hook, "x", {}, status="active", now=now, entry=entry, records=records, reader=reader
        )

    first = read_bar(window_end)
    assert entry["verdict_bar_results"] == {}
    assert first["counts"]["invoke"] == {"judged": 0, "success": 0, "pending": 1}

    later = read_bar(T0 + lh.CLEAN_WINDOW_S + (durability_sweep.GRACE_DAYS + 1) * DAY)
    assert entry["verdict_bar_results"] == {target: False}
    assert later["counts"]["invoke"] == {"judged": 1, "success": 0, "pending": 0}


def test_a_decided_bar_survives_a_source_that_fails_later():
    entry = {
        "verdict_bar": {
            "verdict": "PASS",
            "invoke": [120, 140],
            "hold": [15, 35],
            "uplift": 0.43,
            "p": 0.001,
            "decided_at": 1,
        }
    }

    def boom(t, s):
        raise OSError("journal gone")

    got = lh.bar_reading(
        "closer:repair",
        "x",
        {},
        status="active",
        now=LATE,
        entry=entry,
        records=_records(3, start=T0, every=DAY),
        reader=boom,
    )
    assert got["state"] == "decided" and "unmeasured" not in got
    assert lh.format_bar(got).endswith(": PASS")


def test_projected_shares_follow_the_arm_assignment_for_every_status():
    for hook, cid in (lh.DBV_RESTART, ("closer:repair", "x")):
        for status in ("active", "retired"):
            sides = [lh.arm(hook, cid, f"o/r#{n}", status) for n in range(4000)]
            share = lh.arm_shares(hook, cid, status)["invoke"]
            assert sides.count("invoke") / 4000 == pytest.approx(share, abs=0.03)


# ---- owner decisions 2026-12-20 ----------------------------------------------------------------


def test_the_even_split_pairs_draw_half_and_carry_the_bar_sized_for_it():
    for hook, cid in lh.EVEN_SPLIT:
        assert lh.arm_shares(hook, cid, "active") == {"invoke": 0.5, "hold": 0.5}
        bar = lh.bar_for(hook, cid)
        assert bar["kind"] == "clean" and bar["invoke_n"] == bar["hold_n"] == 56
    assert lh.bar_for("opener:start", "repo-playbook")["hold_n"] == 35


def test_the_even_bar_has_power_for_25_points_at_every_hold_rate_in_range():
    bar = lh.CLEAN_BAR_EVEN
    n, alpha = bar["invoke_n"], bar["alpha"]

    def power(p0, p1):
        total = 0.0
        for c in range(n + 1):
            first = next((a for a in range(n + 1) if lh.fisher_one_sided(a, n, c, n) < alpha), None)
            if first is None:
                continue
            ph = math.comb(n, c) * p0**c * (1 - p0) ** (n - c)
            total += ph * sum(
                math.comb(n, a) * p1**a * (1 - p1) ** (n - a) for a in range(first, n + 1)
            )
        return total

    lo, hi = bar["base_range"]
    bases = [round(lo + 0.05 * k, 2) for k in range(int(round((hi - lo) / 0.05)) + 1)]
    assert min(power(p, p + bar["effect"]) for p in bases) >= 0.8


def test_the_owner_dbv_bar_stops_on_its_moved_date():
    assert lh.bar_for(*lh.DBV_RESTART)["stop"] == "2027-06-30"


def test_a_pair_read_elsewhere_names_where_and_is_counted_apart():
    hook, cid = next(iter(lh.VERDICT_ELSEWHERE))

    def never(t, s):
        raise AssertionError("a pair read elsewhere reads no source here")

    got = lh.bar_reading(hook, cid, {}, status="active", now=LATE, records=[], reader=never)
    assert got["state"] == "elsewhere" and lh.VERDICT_ELSEWHERE[(hook, cid)] in lh.format_bar(got)
    line = lh.format_reach_summary([got, {"hook": "h", "capability": "a", "state": "reachable"}])
    assert "1 of 2 hooked pairs" in line and f"read elsewhere: {cid}@{hook};" in line
    assert line.endswith("situation: none")
    assert "read elsewhere: none;" in lh.format_reach_summary([{"hook": "h", "capability": "a"}])


# ---- owner decisions 2026-12-21: the six pairs that could not reach a bar ------------------------


def test_the_per_case_pairs_invoke_every_eligible_target_and_carry_a_per_case_bar():
    for hook, cid in lh.PER_CASE_PAIRS:
        assert lh.arm_shares(hook, cid, "active") == {"invoke": 1.0, "hold": 0.0}
        assert {lh.arm(hook, cid, f"o/r#{n}") for n in range(500)} == {"invoke"}
        bar = lh.bar_for(hook, cid)
        assert bar["kind"] == "per_case" and bar["stop"] == "2027-06-30"
        assert bar["from"] == lh.CLEAN_FROM
    assert lh.bar_for(*lh.EPIC_START)["n"] == 3 and lh.bar_for(*lh.EPIC_START)["k"] == 2
    for pair in lh.FRONTEND_HOOKS:
        bar = lh.bar_for(*pair)
        assert (bar["n"], bar["k"], bar["group"]) == (6, 2, lh.FRONTEND_HOOKS)


def test_the_moved_stops_apply_to_their_pairs_only():
    assert lh.KEEPALIVE_STALL in lh.EVEN_SPLIT
    for pair in (lh.KEEPALIVE_STALL, lh.ROLE_TRIAGE_START):
        bar = lh.bar_for(*pair)
        assert (bar["invoke_n"], bar["hold_n"], bar["stop"]) == (56, 56, "2027-06-30")
    assert lh.bar_for(*lh.ROLE_TRIAGE_START)["from"] == lh.CLEAN_FROM  # its start is unchanged
    assert lh.bar_for("closer:stall", "redirect-plan")["stop"] == lh.CLEAN_STOP
    assert lh.bar_for("opener:start", "cross-repo-coordination")["stop"] == lh.CLEAN_STOP


def _run(at, ok, head, branch="codex/issue-5", repo="o/r"):
    return {"ts": at, "ok": ok, "head": head, "branch": branch, "repo": repo}


def test_a_catch_is_a_failing_run_then_a_passing_run_at_a_later_head_on_the_targets_branch():
    def read(runs, now=LATE):
        return lh.frontend_catch(now=now, runs=runs)("o/r#5", T0)

    assert read([_run(T0 + 60, False, "a"), _run(T0 + 600, True, "b")]) is True
    assert read([_run(T0 + 60, False, "a"), _run(T0 + 600, True, "b", "closer-r2/issue-5")])
    assert read([_run(T0 + 60, True, "a")]) is False  # verified, nothing caught
    assert read([_run(T0 + 60, False, "a"), _run(T0 + 600, True, "a")]) is False  # same head
    assert read([_run(T0 + 60, True, "b"), _run(T0 + 600, False, "a")]) is False  # never fixed
    assert read([]) is False  # instructed and never ran
    late = T0 + lh.CLEAN_WINDOW_S + 60
    assert read([_run(T0 + 60, False, "a"), _run(late, True, "b")]) is False  # after the window
    assert read([_run(T0 - 60, False, "a"), _run(T0 + 60, True, "b")]) is False  # before the arm
    other = [_run(T0 + 60, False, "a", repo="o/x"), _run(T0 + 600, True, "b", repo="o/x")]
    assert read(other) is False
    other = [_run(T0 + 60, False, "a", "codex/issue-6"), _run(T0 + 600, True, "b", "codex/issue-6")]
    assert read(other) is False
    assert read([_run(T0 + 60, False, "a")], now=T0 + lh.CLEAN_WINDOW_S - 1) is None
    with pytest.raises(OSError):
        lh.frontend_catch(now=LATE, runs=None)


def _cases(n, start=T0, step=DAY, arm="invoke"):
    return [{"target": f"o/r#{i}", "arm": arm, "ts": start + i * step} for i in range(n)]


def _per_case(pair, records, results, now=LATE, entry=None):
    def reader(target, ts):
        return results.get(target, False)

    return lh.bar_reading(
        *pair,
        {},
        status="active",
        now=now,
        records=records,
        reader=reader,
        entry={} if entry is None else entry,
    )


def test_a_per_case_bar_passes_at_k_and_fails_at_n_short_of_k():
    pair = lh.FRONTEND_HOOKS[0]
    got = _per_case(pair, _cases(6), {"o/r#1": True, "o/r#4": True})
    assert got["state"] == "decided" and got["frozen"]["verdict"] == "PASS"
    assert "2 caught of the first 6 judged: PASS" in lh.format_bar(got)
    early = _per_case(pair, _cases(3), {"o/r#0": True, "o/r#1": True})  # k reached inside n
    assert early["frozen"]["verdict"] == "PASS" and early["frozen"]["judged"] == 3  # of 6
    got = _per_case(pair, _cases(8), {"o/r#5": True, "o/r#6": True, "o/r#7": True})
    assert got["frozen"]["verdict"] == "NOT MET"  # the first 6 hold 1: later catches never count
    assert "1 caught of the first 6 judged: NOT MET" in lh.format_bar(got)
    zero = _per_case(lh.EPIC_START, _cases(3), {})
    assert zero["frozen"] == {**zero["frozen"], "verdict": "NOT MET", "success": 0, "judged": 3}


def test_a_per_case_bar_counts_only_invoked_cases_from_its_start_and_waits_for_their_lag():
    pair = lh.EPIC_START
    early = _cases(3, start=lh.CLEAN_FROM - 10 * DAY)  # before the measure: not evidence
    hold = _cases(3, arm="hold")
    got = _per_case(pair, early + hold, {f"o/r#{i}": True for i in range(3)})
    assert got["state"] in ("reachable", "unreachable") and got["counts"]["judged"] == 0
    fresh = _cases(2, start=LATE - DAY)
    got = _per_case(pair, fresh, {"o/r#0": True, "o/r#1": True})
    assert got["counts"] == {"judged": 0, "success": 0, "pending": 2}


def test_a_per_case_verdict_is_frozen_and_never_revived():
    pair = lh.FRONTEND_HOOKS[1]
    entry: dict = {}
    first = _per_case(pair, _cases(6), {"o/r#0": True, "o/r#1": True}, entry=entry)
    assert first["frozen"]["verdict"] == "PASS" and entry["per_case_verdict"]["verdict"] == "PASS"
    again = _per_case(pair, _cases(6), {}, entry=entry)
    assert again["frozen"]["verdict"] == "PASS"
    assert "verdict_bar" not in entry and "verdict_bar_results" not in entry  # apart from clean


def test_a_per_case_bar_short_past_its_stop_never_arrived_and_projects_before_it():
    pair = lh.EPIC_START
    stop = lh._stop_ts(lh.PER_CASE_STOP)
    after = stop + lh.bar_for(*pair)["lag_days"] * DAY + DAY
    got = _per_case(pair, _cases(1), {"o/r#0": True}, now=after)
    assert got["frozen"]["verdict"] == "never_arrived"
    assert "condition never arrived: 1 of 3 judged (1 clean)" in lh.format_bar(got)
    now = T0 + 20 * DAY
    recs = [{"target": f"o/r#{i}", "arm": "invoke", "ts": now - i * DAY} for i in range(1, 3)]
    got = _per_case(pair, recs, {}, now=now)  # both still in their lag
    assert got["counts"]["pending"] == 2 and got["reach"]["need"] == 1
    assert got["state"] == "reachable" and "reachable" in lh.format_bar(got)
    got = _per_case(pair, [], {}, now=now)
    assert got["state"] == "unreachable" and "no arrivals: cannot reach" in lh.format_bar(got)
    line = lh.format_reach_summary([got])
    assert f"situation: {pair[1]}@{pair[0]}" in line


def test_a_per_case_bar_whose_source_fails_is_unmeasured_never_zero():
    def broken(target, ts):
        raise OSError("run record unreadable")

    got = lh.bar_reading(
        *lh.FRONTEND_HOOKS[2], {}, status="active", now=LATE, records=_cases(2), reader=broken
    )
    assert "unmeasured" in got and "OSError" in lh.format_bar(got)


def test_a_pass_after_two_failures_counts_when_its_head_differs_from_either():
    runs = [_run(T0 + 60, False, "a"), _run(T0 + 120, False, "b"), _run(T0 + 600, True, "a")]
    assert lh.frontend_catch(now=LATE, runs=runs)("o/r#5", T0) is True


def test_a_pooled_case_assigned_before_the_start_at_one_hook_counts_from_its_in_window_invoke():
    def event(hook, ts):
        meta = {"lane_hook": hook, "arm": "invoke", "target": "o/r#9"}
        return {"timestamp": ts, "metadata": meta}

    ledger = {
        "frontend-verifier": {
            "event_history": [
                event("closer:repair", lh.CLEAN_FROM - DAY),  # 12-20: before the measure
                event("opener:start", lh.CLEAN_FROM + DAY),  # 12-22: inside it
            ]
        }
    }
    seen = []

    def reader(target, ts):
        seen.append((target, ts))
        return True

    got = lh.bar_reading(
        *lh.FRONTEND_HOOKS[0],
        {},
        status="active",
        now=LATE,
        entry={},
        ledger=ledger,
        reader=reader,
    )
    assert seen == [("o/r#9", lh.CLEAN_FROM + DAY)] and got["counts"]["judged"] == 1
