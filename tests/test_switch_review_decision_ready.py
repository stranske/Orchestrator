"""A switch question reaches the owner only when it can change something.

Full test, 2026-12-06: 0 switch questions were ever recorded (ORCH_SWITCH_REVIEW has never been
set), the five held switches all carried criteria reading unmet or decided, and `--raise` as written
would have asked all five, every week, "turn it on?". These tests pin the rule that replaces it:

1. an ON-but-idle switch is always asked;
2. a held switch whose criterion reads MET / POSSIBLY MET is asked;
3. a held switch whose criterion the machine reads UNMET is never asked, and is named;
4. a held switch carrying a decision or policy is asked once per CRITERION_REVISIT_DAYS;
5. the criteria readers: the exploration review from the report, the range-rollout preview from
   the state dir, and only on the live run;
6. the weekly report states how many questions are decision-ready and that the flag holds them.
"""

from __future__ import annotations

import json
import sqlite3
import time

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


def test_range_criterion_reads_the_preview_only_on_the_live_run(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    rep = {"held_off": [_held("ORCH_RANGE_LANE_ROLLOUT", None)]}
    sr.annotate_criteria(rep)
    assert rep["held_off"][0]["criterion_state"] == "unevaluated", "no preview file"
    preview = tmp_path / "range-rollout.json"
    fresh = time.time() - 3600
    preview.write_text(json.dumps({"eligible": False, "generated_at": fresh}))
    sr.annotate_criteria(rep)
    assert rep["held_off"][0]["criterion_state"] == "unmet"
    preview.write_text(json.dumps({"eligible": True, "generated_at": fresh}))
    sr.annotate_criteria(rep)
    assert rep["held_off"][0]["criterion_state"] == "possibly_met"
    # A preview left behind by a step that stopped running says nothing about today.
    stale = time.time() - (sr.RANGE_PREVIEW_MAX_AGE_HOURS + 1) * 3600
    preview.write_text(json.dumps({"eligible": False, "generated_at": stale}))
    sr.annotate_criteria(rep)
    assert rep["held_off"][0]["criterion_state"] == "unevaluated"
    assert "has not run" in rep["held_off"][0]["criterion_evidence"]
    sr.annotate_criteria(rep, read_machine=False)
    assert rep["held_off"][0]["criterion_state"] == "unevaluated"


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


def test_the_report_line_counts_decision_ready_questions_and_names_the_gate():
    section = {
        **_ask([_held("ORCH_A", "unmet")], [_idle("ORCH_C")]),
        "apply_enabled": False,
    }
    line = sr.switch_questions_line(section)
    assert "1 decision-ready," in line and "ORCH_C" not in line
    assert "NOT raised: ORCH_SWITCH_REVIEW is unset" in line
    assert "1 not decision-ready" in line
    assert "raising enabled (ORCH_SWITCH_REVIEW=1)" in sr.switch_questions_line(
        {**section, "apply_enabled": True}
    )
    assert sr.switch_questions_line(None) == "  switch questions: not computed"
