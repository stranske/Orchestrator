"""A switch question reaches the owner only when it can change something.

Full test, 2026-12-06: 0 switch questions were ever recorded (ORCH_SWITCH_REVIEW has never been
set), the five held switches all carried criteria reading unmet or decided, and `--raise` as written
would have asked all five, every week, "turn it on?". These tests pin the rule that replaces it:

1. an ON-but-idle switch is always asked;
2. a held switch whose criterion reads MET / POSSIBLY MET is asked;
3. a held switch whose criterion the machine reads UNMET is never asked, and is named;
4. a held switch carrying a decision or policy is asked once per CRITERION_REVISIT_DAYS;
5. the criteria readers: the exploration review from the report, the range-rollout preview from
   the state dir, only on the live run and only when generated on the review's UTC day;
6. the weekly report states how many questions are decision-ready and that the flag holds them.
"""

from __future__ import annotations

import json
import sqlite3

import switch_review as sr

NOW = 2_000_000_000
DAY = 86400


def _held(flag: str, state: str | None, **extra) -> dict:
    row = {
        "flag": flag,
        "capability": "cap",
        "state": "off",
        "value_source": "explicit",
        "criterion": "a recorded criterion",
        **extra,
    }
    if state is not None:
        row["criterion_state"] = state
        row["criterion_evidence"] = f"fixture {state}"
    return row


def _idle(flag: str) -> dict:
    return {"flag": flag, "capability": "cap", "state": "on", "value_source": "explicit"}


def _ask(held=(), idle=(), **kwargs) -> dict:
    return sr.raise_questions(
        {"held_off": list(held), "on_but_idle": list(idle)}, dry_run=True, now=NOW, **kwargs
    )


def test_an_unmet_criterion_is_never_asked_and_is_named():
    out = _ask([_held("ORCH_A", "unmet")])
    assert out["raised"] == []
    assert out["not_decision_ready"] == [{"flag": "ORCH_A", "why": "fixture unmet"}]


def test_met_possibly_met_and_idle_are_asked():
    out = _ask([_held("ORCH_A", "met"), _held("ORCH_B", "possibly_met")], [_idle("ORCH_C")])
    assert out["raised"] == ["ORCH_A", "ORCH_B", "ORCH_C"], out
    assert out["not_decision_ready"] == []


def test_a_decision_is_revisited_on_its_period_not_weekly():
    held = [_held("ORCH_D", "unevaluated")]
    assert _ask(held)["raised"] == ["ORCH_D"], "never asked: due now"
    recent = _ask(held, last_asked=lambda _flag: NOW - 10 * DAY)
    assert recent["raised"] == [] and recent["not_decision_ready"][0]["flag"] == "ORCH_D"
    stale = NOW - (sr.CRITERION_REVISIT_DAYS + 1) * DAY
    assert _ask(held, last_asked=lambda _flag: stale)["raised"] == ["ORCH_D"]

    # An unreadable Brain asks rather than staying silent.
    def broken(_flag):
        raise OSError("locked")

    out = _ask(held, last_asked=broken)
    assert out["raised"] == ["ORCH_D"]
    # ...and says so, rather than presenting unreadable history as a due decision.
    assert out["history_warnings"] and "ORCH_D" in out["history_warnings"][0]
    # A row nobody annotated is unevaluated, so it is revisited, never silently dropped.
    assert _ask([_held("ORCH_E", None)])["raised"] == ["ORCH_E"]


def test_the_recorded_question_says_what_reads_met(monkeypatch):
    import feedback

    recorded = []
    monkeypatch.setattr(
        feedback,
        "record_owner_question",
        lambda q, d, **k: recorded.append((q, d, k)) or {"deduped": False},
    )
    sr.raise_questions(
        {"held_off": [_held("ORCH_A", "met")], "on_but_idle": []},
        dry_run=False,
        now=NOW,
        last_asked=lambda _flag: None,
    )
    ((question, default, kwargs),) = recorded
    assert "reads met (fixture met)" in question and question.endswith("Turn it on?")
    assert default == "keep it off; re-ask in a week"
    assert kwargs["target"] == "switch:ORCH_A"


def test_exploration_criterion_reads_the_review_in_the_report():
    rep = {"held_off": [_held("ORCH_EXPLORATION_MODE", None)]}
    for status, want in (
        ("eligible_for_thompson_default_review", "met"),
        ("epsilon_still_preferred", "unmet"),
        ("too_many_zero_observation_cells", "unmet"),
    ):
        rep["exploration_gate"] = {"status": status, "suspect": False}
        sr.annotate_criteria(rep)
        assert rep["held_off"][0]["criterion_state"] == want, status
    rep["exploration_gate"] = {"status": "exploration_report_error", "suspect": True}
    sr.annotate_criteria(rep)
    assert rep["held_off"][0]["criterion_state"] == "unevaluated"


def test_range_criterion_reads_only_todays_preview_and_only_on_the_live_run(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    rep = {"held_off": [_held("ORCH_RANGE_LANE_ROLLOUT", None)]}

    def state(**kwargs) -> str:
        sr.annotate_criteria(rep, now=NOW, **kwargs)
        return rep["held_off"][0]["criterion_state"]

    assert state() == "unevaluated", "no preview file"
    preview = tmp_path / "range-rollout.json"
    # NOW is 03:33 UTC, so an hour earlier is the same UTC day and five hours earlier is not.
    same_day, prior_day = NOW - 3600, NOW - 5 * 3600
    assert sr._utc_day(same_day) == sr._utc_day(NOW) != sr._utc_day(prior_day)
    preview.write_text(json.dumps({"eligible": False, "generated_at": same_day}))
    assert state() == "unmet"
    preview.write_text(json.dumps({"eligible": True, "generated_at": same_day}))
    assert state() == "possibly_met"
    # Yesterday's preview, only five hours old, was left by a step that has not run today: it says
    # nothing about today's streak, so it never reads unmet.
    preview.write_text(json.dumps({"eligible": False, "generated_at": prior_day}))
    assert state() == "unevaluated"
    assert sr._utc_day(prior_day) in rep["held_off"][0]["criterion_evidence"]
    preview.write_text(json.dumps({"eligible": False, "generated_at": same_day}))
    assert state(read_machine=False) == "unevaluated"


def test_the_history_reader_takes_the_latest_question_on_that_switch(tmp_path, monkeypatch):
    import feedback

    # A '#' in the path would truncate a plain file: URI; the reader must open THIS file.
    db = tmp_path / "brain#1.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE owner_questions (target TEXT, ts INTEGER)")
        conn.executemany(
            "INSERT INTO owner_questions VALUES (?, ?)",
            [
                ("switch:ORCH_A", NOW - 50 * DAY),
                ("switch:ORCH_A", NOW - 5 * DAY),
                ("switch:ORCH_B", NOW - DAY),
            ],
        )
    monkeypatch.setattr(feedback, "DB_PATH", db)
    assert sr.last_switch_question_ts("ORCH_A") == NOW - 5 * DAY
    assert sr.last_switch_question_ts("ORCH_B") == NOW - DAY
    assert sr.last_switch_question_ts("ORCH_C") is None


def test_policy_switches_are_unevaluated():
    rep = {"held_off": [_held("ORCH_STRATEGY_EXPERIMENT", None)]}
    sr.annotate_criteria(rep)
    assert rep["held_off"][0]["criterion_state"] == "unevaluated"


def test_switch_page_headline_matches_the_decision_ready_line():
    section = {
        **_ask([_held("ORCH_A", "unmet"), _held("ORCH_B", "unmet"), _held("ORCH_C", "unmet")]),
        "apply_enabled": False,
    }
    report = sr.format_report(
        {
            "generated_at": 0,
            "review_days": 7,
            "held_off": [],
            "on_but_idle": [],
            "unconditioned": [],
            "stale_runners": [],
            "raise_count": 3,
            "switch_questions": section,
        }
    )
    headline = next(
        line for line in report.splitlines() if line.startswith("  due for a decision:")
    )
    assert headline == "  due for a decision: 0 decision-ready, 3 not decision-ready"
    assert headline in report
    assert sr.switch_questions_line(section) in report


def test_the_report_line_counts_decision_ready_questions_and_names_the_gate():
    section = {
        **_ask([_held("ORCH_A", "unmet")], [_idle("ORCH_C")]),
        "apply_enabled": False,
    }
    line = sr.switch_questions_line(section)
    assert "1 decision-ready," in line and "ORCH_C" not in line
    assert (
        "NOT raised by this run (ORCH_SWITCH_REVIEW is not 1 here; the tick defaults it to 1)"
        in line
    )
    assert "1 not decision-ready" in line
    assert "raising enabled (ORCH_SWITCH_REVIEW=1)" in sr.switch_questions_line(
        {**section, "apply_enabled": True}
    )
    assert sr.switch_questions_line(None) == "  switch questions: not computed"


def test_an_answered_decision_is_asked_again_in_the_next_window(tmp_path, monkeypatch):
    """The revisit must reach the owner after an ANSWER, not only after an expiry.

    The revisit question's wording was fixed per switch and criterion, and the Brain keeps one row
    per wording while it is open or answered, so an answered decision was deduplicated on every
    later revisit and never asked again. Break demo: drop the window from the question text and
    the second raise below comes back under `already_open`.
    """
    import feedback

    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.delenv("ORCH_FEEDBACK_DB", raising=False)
    rep = {"held_off": [_held("ORCH_D", "unevaluated")], "on_but_idle": []}

    first = sr.raise_questions(rep, dry_run=False, now=NOW, last_asked=lambda _f: None)
    assert first["raised"] == ["ORCH_D"] and not first["errors"], first
    with sqlite3.connect(tmp_path / "brain.db") as conn:
        ((qid,),) = conn.execute("SELECT question_id FROM owner_questions").fetchall()
    assert feedback.answer_owner_question(qid, "off")

    # Same window: the period gate holds it, as before.
    held = sr.raise_questions(rep, dry_run=False, now=NOW + DAY, last_asked=lambda _f: NOW)
    assert held["raised"] == [] and held["not_decision_ready"], held

    # One period later the revisit is due, and it is a NEW question, not the answered one.
    later = NOW + sr.CRITERION_REVISIT_DAYS * DAY
    second = sr.raise_questions(rep, dry_run=False, now=later, last_asked=lambda _f: NOW)
    assert second["raised"] == ["ORCH_D"] and second["already_open"] == [], second
    with sqlite3.connect(tmp_path / "brain.db") as conn:
        statuses = sorted(r[0] for r in conn.execute("SELECT status FROM owner_questions"))
    assert statuses == ["answered", "open"], statuses


def test_any_revisit_lands_in_a_later_window():
    period = sr.CRITERION_REVISIT_DAYS * DAY
    for asked in (NOW, NOW - 1, NOW - period + 1, (NOW // period) * period):
        assert sr.revisit_window_start(asked + period) > sr.revisit_window_start(asked)
