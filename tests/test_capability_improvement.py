"""capability_improvement: which capabilities are not succeeding once preliminary evidence exists,
and the owner questions that check raises (owner direction, 2026-12-04)."""

from __future__ import annotations

import capability_improvement as ci

NOW = 1796342400  # 2026-12-04T00:00Z
DAY = 86400


def vc(cap, **kw):
    row = {
        "capability": cap,
        "situation_count": None,
        "invocation_count": 50,
        "usable": None,
        "acted_on": 0,
        "outcome": 0,
        "outcome_success": 0,
        "outcome_open": 0,
        "outcome_awaiting_sweep": 0,
    }
    row.update(kw)
    return row


def hook_row(cap, hook, inv, hold, status="offered"):
    def arm(judged, ok):
        return {
            "assigned": judged,
            "judged": judged,
            "success": ok,
            "maturing": 0,
            "rate": ok / judged if judged else None,
        }

    return {
        "hook": hook,
        "capability": cap,
        "status": status,
        "compare": {"invoke": arm(*inv), "hold": arm(*hold)},
    }


def run(rep, history=(), raise_questions=True, now=NOW):
    recorded = []

    def record(question, default, **kw):
        recorded.append({"question": question, "default": default, **kw})
        return {"question_id": f"q{len(recorded)}", "status": "open", "deduped": False}

    sec = ci.section(
        rep,
        raise_questions=raise_questions,
        now=now,
        env={},
        history_fn=lambda prefix: list(history),
        record_fn=record,
    )
    return sec, recorded


# ---- the check ----------------------------------------------------------------------------


def test_each_monitor_break_is_flagged_only_past_its_evidence_minimum():
    rows = [
        vc("used-not-acted", usable=452, acted_on=0),
        vc("too-few-usable", usable=9, acted_on=0),
        vc("acted-no-outcome", usable=None, acted_on=13, outcome=0),
        vc("acted-mostly-pending", acted_on=13, outcome=0, outcome_open=10),
        vc("outcomes-no-success", acted_on=4, outcome=4, outcome_success=0),
        vc("two-outcomes", acted_on=2, outcome=2, outcome_success=0),
        vc("succeeding", usable=100, acted_on=90, outcome=80, outcome_success=60),
        vc("never-moved", invocation_count=0),
    ]
    got = {c["key"]: c["break"] for c in ci.monitor_candidates(rows)}
    assert got == {
        "used-not-acted": "not_acted_on",
        "acted-no-outcome": "no_outcome",
        "outcomes-no-success": "no_success",
    }


def test_passing_results_do_not_count_as_ignored():
    row = vc(
        "deliberate-break-verifier",
        usable=347,
        actionable=11,
        acted_on=7,
        outcome=7,
        outcome_success=7,
    )
    sec, recorded = run({"value_chain": {"rows": [row]}})
    assert sec["candidates"] == []
    assert recorded == []


def test_ignored_requests_still_raise_the_question():
    row = vc("runtime-ac-checks", usable=347, actionable=40, acted_on=1)
    sec, recorded = run({"value_chain": {"rows": [row]}})
    (raised,) = sec["raised"]
    assert raised["break"] == "not_acted_on"
    assert raised["n"] == 40
    assert raised["ratio"] == 1 / 40
    (question,) = recorded
    assert "usable 347; actionable 40; acted_on 1" in question["question"]


def test_actionable_rows_need_at_least_ten_requests():
    rows = [
        vc("no-requests", usable=100, actionable=0),
        vc("too-few-requests", usable=100, actionable=9),
        vc("too-few-for-later-rule", usable=100, actionable=9, acted_on=3, outcome=3),
        vc("unmeasured-requests", usable=100, actionable=None),
        vc("ten-requests", usable=100, actionable=10),
        vc("legacy-row", usable=10),
    ]
    assert [c["key"] for c in ci.monitor_candidates(rows)] == ["ten-requests", "legacy-row"]


def test_question_order_compares_conversion_over_the_results_that_needed_action():
    rows = [
        vc("runtime-ac-checks", usable=347, actionable=25, acted_on=1),
        vc("legacy-row", usable=100, acted_on=3),
    ]
    sec, recorded = run({"value_chain": {"rows": rows}})
    # 3/100 ranks before 1/25. Using 1/347 for runtime AC would reverse the order.
    assert [question["target"] for question in recorded] == [
        "capability-improve:legacy-row",
        "capability-improve:runtime-ac-checks",
    ]
    assert [item["ratio"] for item in sec["raised"]] == [3 / 100, 1 / 25]


def test_a_hook_flags_only_when_both_arms_are_past_the_minimum_and_invoking_does_not_help():
    rows = [
        hook_row("dbv", "closer:repair", inv=(15, 9), hold=(15, 10)),  # 60% vs 67%: flagged
        hook_row("rac", "closer:repair", inv=(15, 12), hold=(15, 9)),  # helps: not flagged
        hook_row("young", "opener:start", inv=(14, 0), hold=(30, 20)),  # too few: not flagged
    ]
    got = ci.hook_candidates(rows)
    assert [c["key"] for c in got] == ["dbv@closer:repair"]
    assert got[0]["n"] == 30 and "invoked 9/15" in got[0]["evidence"]


# ---- the questions ------------------------------------------------------------------------


def test_raises_at_most_the_cap_largest_evidence_first_and_holds_the_rest_by_name():
    rep = {"value_chain": {"rows": [vc("a", usable=20), vc("b", usable=400), vc("c", usable=60)]}}
    sec, recorded = run(rep)
    assert [r["target"] for r in recorded] == ["capability-improve:b", "capability-improve:c"]
    assert [h["key"] for h in sec["held_by_cap"]] == ["a"]
    first = recorded[0]
    assert first["default"] == ci.DEFAULT_ACTION
    assert first["expires_days"] == ci.QUESTION_EXPIRY_DAYS
    assert first["run_id"] == "capability-improve/n=400"
    assert "usable 400" in first["question"]  # the evidence travels with the question
    assert "held 1 for a later week" in sec["lines"][0]


def test_the_cap_counts_asks_in_the_window_and_releases_them_as_it_slides():
    rep = {"value_chain": {"rows": [vc("new", usable=20)]}}
    spent = [
        {
            "target": f"capability-improve:old{i}",
            "ts": NOW - 2 * DAY,
            "status": "open",
            "run_id": "capability-improve/n=10",
            "expires_ts": NOW + 5 * DAY,
        }
        for i in range(2)
    ]
    sec, recorded = run(rep, spent)
    assert recorded == [] and [h["key"] for h in sec["held_by_cap"]] == ["new"]
    # The same history a week later: the window has slid past both asks, so the cap is open again.
    later = NOW + int(ci.ASK_WINDOW_DAYS * DAY)
    sec, recorded = run(rep, spent, now=later)
    assert [r["target"] for r in recorded] == ["capability-improve:new"]


def test_never_reasks_an_open_key_and_reasks_a_closed_one_only_when_evidence_doubles():
    rep = {"value_chain": {"rows": [vc("x", usable=30)]}}
    old = NOW - 30 * DAY
    open_q = [
        {
            "target": "capability-improve:x",
            "ts": old,
            "status": "open",
            "run_id": "capability-improve/n=20",
            "expires_ts": NOW + DAY,
        }
    ]
    sec, recorded = run(rep, open_q)
    assert recorded == [] and sec["waiting"][0]["why"] == "open question"

    expired = [{**open_q[0], "status": "expired_default", "expires_ts": old + 7 * DAY}]
    sec, recorded = run(rep, expired)  # 30 < 2 x 20
    assert recorded == [] and "re-asks at 40" in sec["waiting"][0]["why"]

    rep = {"value_chain": {"rows": [vc("x", usable=40)]}}
    sec, recorded = run(rep, expired)
    assert [r["run_id"] for r in recorded] == ["capability-improve/n=40"]


def test_nothing_flagged_prints_what_was_checked_and_none_flagged():
    rep = {
        "value_chain": {
            "rows": [vc("fine", usable=10, acted_on=10, outcome=10, outcome_success=9)]
        },
        "lane_hooks": {"rows": []},
    }
    sec, recorded = run(rep)
    assert recorded == []
    assert sec["lines"] == [
        "capability improvement: 0 not succeeding on preliminary evidence "
        "(checked 1 value-chain rows, 0 lane-hook pairs); none flagged"
    ]


def test_without_the_raise_flag_it_reports_what_it_would_ask_and_records_nothing():
    rep = {"value_chain": {"rows": [vc("a", usable=20)]}}
    sec, recorded = run(rep, raise_questions=False)
    assert recorded == [] and [w["key"] for w in sec["would_raise"]] == ["a"]
    assert "would ask: a" in "\n".join(sec["lines"])


def test_kill_switch_and_unreadable_history_ask_nothing_and_say_why():
    rep = {"value_chain": {"rows": [vc("a", usable=20)]}}
    off = ci.section(rep, raise_questions=True, env={"ORCH_CAPABILITY_IMPROVE": "0"})
    assert off["status"] == "disabled"

    def broken(prefix):
        raise OSError("db locked")

    sec = ci.section(
        rep,
        raise_questions=True,
        now=NOW,
        env={},
        history_fn=broken,
        record_fn=lambda *a, **k: (_ for _ in ()).throw(AssertionError("asked")),
    )
    assert sec["status"] == "unknown" and "asked nothing" in sec["lines"][0]


def test_the_brain_history_round_trips_through_the_real_store(tmp_path, monkeypatch):
    import feedback

    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    rep = {"value_chain": {"rows": [vc("a", usable=20)]}}
    sec = ci.section(rep, raise_questions=True, now=NOW, env={})
    assert [r["key"] for r in sec["raised"]] == ["a"]
    hist = feedback.owner_questions_with_target_prefix(ci.TARGET_PREFIX)
    assert [(h["target"], h["run_id"], h["status"]) for h in hist] == [
        ("capability-improve:a", "capability-improve/n=20", "open")
    ]
    # The second weekly run finds its own open question and does not ask again.
    again = ci.section(rep, raise_questions=True, now=NOW + DAY, env={})
    assert again["raised"] == [] and again["waiting"][0]["why"] == "open question"


def test_the_tick_passes_the_raise_flag():
    from pathlib import Path

    import paths

    text = (Path(paths.REPO_ROOT) / "orchestrate.sh").read_text()
    assert text.count("switch_args+=(--raise-" + "improvement)") == 1
