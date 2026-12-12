"""acted_on / outcome / success for the two rows whose chain stopped at `not_acted_on` only because
nothing writes a Brain influence edge for them (2026-12-11; audit 2026-12-10-not-acted-on.md §3-§4).

switch-review: read from the owner's answers to its `switch:<FLAG>` questions and from the switch's
position in a later review. capability-admission-gate: graded on `enforced_failing` directly, so a
quiet window reads `works`, never `unusable`. An unread source is None (unmeasured), never 0.
"""

import sqlite3

import capabilities
import capability_recurrence_check
import feedback
import switch_review
import value_chain_monitor as monitor

NOW = 1_800_000_000
IN = NOW - 10 * 86400
OLD = NOW - (monitor.WINDOW_DAYS + 5) * 86400
REVIEW = NOW - 86400  # the latest review, after every in-window question below
DECLARED = {"ORCH_A": "a", "ORCH_B": "b", "ORCH_C": "c"}


def _held(flag):
    return f"{flag} is off and x's switch-on criterion reads met (e). Turn it on?"


def _idle(flag):
    return f"{flag} is ON but x has recorded no invocation outside consult trials in 14d."


def _q(flag, text, status="open", answer=None, answered_ts=None, ts=IN):
    return {
        "target": f"switch:{flag}",
        "question": text,
        "status": status,
        "answer": answer,
        "answered_ts": answered_ts,
        "ts": ts,
    }


def _switch_row(positions, questions, review_ts=REVIEW, monkeypatch=None):
    monkeypatch.setattr(capability_recurrence_check, "SWITCH_ON_CRITERIA", DECLARED)
    row = {"demand": 3, "usable": 0, "positions": positions, "review_ts": review_ts}
    monitor._switch_review_chain(row, questions, NOW)
    return row


def _graded(capability, population, monkeypatch, ledger_extra=None, extra_inputs=None):
    """The row as `report` grades it, with the ledger held in memory."""
    ledger = {capability: {"capability_id": capability, "status": "wired"}, **(ledger_extra or {})}
    monkeypatch.setattr(capabilities, "load_declared", lambda path: ledger)
    inputs = {"edges": [], "populations": {capability: population}, **(extra_inputs or {})}
    rep = monitor.report(now=NOW, inputs=inputs)
    row = next(r for r in rep["rows"] if r["capability"] == capability)
    return row, rep


# --- switch-review -------------------------------------------------------------------------------


def test_no_questions_yet_reads_a_counted_not_acted_on(monkeypatch):
    """2026-12-10's live state: five raised switches, no question ever filed. acted_on is a counted 0
    from the Brain's own table, not an edge count, and the first break names that step."""
    monkeypatch.setattr(capability_recurrence_check, "SWITCH_ON_CRITERIA", DECLARED)
    population = {"demand": 3, "usable": 2, "positions": {"ORCH_A": "held", "ORCH_B": "idle"}}
    population["review_ts"] = REVIEW
    row, rep = _graded(
        "switch-review", population, monkeypatch, extra_inputs={"switch_questions": []}
    )
    assert (row["invocation_count"], row["usable"], row["acted_on"]) == (3, 2, 0)
    assert row["first_break"] == "not_acted_on"
    line = next(x for x in monitor.format_lines(rep) if x.startswith("  switch-review:"))
    assert "acted_on 0;" in line and "first_break not_acted_on" in line, line


def test_an_answer_carried_out_by_the_next_review_is_a_success(monkeypatch):
    row = _switch_row(
        {"ORCH_A": "idle", "ORCH_B": "held"},
        [
            # answered on, and the next review shows it on (idle): carried out
            _q("ORCH_A", _held("ORCH_A"), "answered", "on", IN + 60),
            # answered on, but the next review still shows it held: decided, not carried out
            _q("ORCH_B", _held("ORCH_B"), "answered", "On, please", IN + 60),
        ],
        monkeypatch=monkeypatch,
    )
    chain = row["situation_chain"]
    assert row["usable"] == 2
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (2, 2, 1)
    assert chain["outcome_open"] == 0


def test_an_answer_with_no_review_since_is_open(monkeypatch):
    row = _switch_row(
        {"ORCH_A": "held"},
        [_q("ORCH_A", _held("ORCH_A"), "answered", "off", REVIEW + 60)],
        monkeypatch=monkeypatch,
    )
    chain = row["situation_chain"]
    assert (chain["acted_on"], chain["outcome"], chain["outcome_open"]) == (1, 0, 1)
    assert chain["outcome_success"] == 0


def test_expired_default_is_not_acted_on_unless_the_tick_moved(monkeypatch):
    """An expired question ratified its default with nobody deciding: not acted on. Its switch
    moving before the next review is a decision taken at the tick, and is."""
    row = _switch_row(
        {"ORCH_A": "held", "ORCH_B": "idle"},
        [
            _q("ORCH_A", _held("ORCH_A"), "expired_default", answered_ts=IN + 7 * 86400),
            # raised held, the review now shows it on: someone turned it on
            _q("ORCH_B", _held("ORCH_B"), "expired_default", answered_ts=IN + 7 * 86400),
            # raised idle, the review no longer raises it: its capability came alive
            _q("ORCH_C", _idle("ORCH_C"), "open"),
        ],
        monkeypatch=monkeypatch,
    )
    chain = row["situation_chain"]
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (2, 2, 2)


def test_a_question_this_review_raised_is_not_judged_by_it(monkeypatch):
    """The review that raised a question writes its artifact first, so the question is younger
    than that review: a position difference there is not a move."""
    row = _switch_row({}, [_q("ORCH_A", _held("ORCH_A"), ts=REVIEW + 5)], monkeypatch=monkeypatch)
    assert row["situation_chain"]["acted_on"] == 0


def test_undeclared_old_or_unplaceable_questions_are_not_counted(monkeypatch):
    row = _switch_row(
        {},
        [
            _q("ORCH_UNDECLARED", _held("ORCH_UNDECLARED"), "answered", "on", IN + 1),
            _q("ORCH_A", _held("ORCH_A"), "answered", "on", OLD + 1, ts=OLD),
            # wording this function cannot place: never read as a move
            _q("ORCH_B", "Something else entirely about ORCH_B", "open"),
        ],
        monkeypatch=monkeypatch,
    )
    assert row["usable"] == 1  # ORCH_B was asked in the window
    assert row["situation_chain"]["acted_on"] == 0


def test_unread_sources_are_unmeasured_never_zero(monkeypatch):
    unread_questions = _switch_row({"ORCH_A": "held"}, None, monkeypatch=monkeypatch)
    chain = unread_questions["situation_chain"]
    assert chain["invocation_count"] == 3 and unread_questions["usable"] == 1
    assert chain["acted_on"] is None and chain["outcome_success"] is None
    unread_review = _switch_row(None, [], monkeypatch=monkeypatch)
    assert unread_review["situation_chain"]["acted_on"] is None
    assert unread_review["situation_chain"]["invocation_count"] is None
    stale = _switch_row({"ORCH_A": "held"}, [], review_ts=OLD, monkeypatch=monkeypatch)
    assert stale["situation_chain"]["invocation_count"] == 0 and stale["usable"] == 0
    row, _ = _graded(
        "switch-review",
        {"demand": 3, "usable": 1, "positions": {"ORCH_A": "held"}, "review_ts": REVIEW},
        monkeypatch,
        extra_inputs={"switch_questions": None},
    )
    assert row["acted_on"] is None and row["first_break"] is None


def test_question_position_places_every_form_raise_questions_writes(monkeypatch):
    """The monitor reads a question's raised position from its text, so every wording
    `raise_questions` writes must be placed. Driven through the real raiser."""
    written = []

    def record(question, default, **kw):
        written.append((kw["target"].removeprefix("switch:"), question))
        return {"deduped": False}

    monkeypatch.setattr(feedback, "record_owner_question", record)
    rep = {
        "held_off": [
            {"flag": "ORCH_M", "capability": "m", "state": "off", "criterion_state": "met"},
            {"flag": "ORCH_U", "capability": "u", "state": "off", "criterion": "policy"},
        ],
        "on_but_idle": [{"flag": "ORCH_I", "capability": "i", "state": "on"}],
    }
    out = switch_review.raise_questions(rep, dry_run=False, now=NOW, last_asked=lambda f: None)
    assert sorted(out["raised"]) == ["ORCH_I", "ORCH_M", "ORCH_U"]
    placed = {flag: switch_review.question_position(text, flag) for flag, text in written}
    assert placed == {"ORCH_M": "held", "ORCH_U": "held", "ORCH_I": "idle"}
    assert switch_review.question_position("ORCH_X is off and y", "ORCH_XY") is None


def test_the_brain_read_returns_switch_questions_in_the_window(tmp_path, monkeypatch):
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    with feedback._conn():
        pass  # a private Brain at the current schema
    con = sqlite3.connect(db)
    rows = [
        ("q1", IN, None, "switch:ORCH_A", "orchestrator", _held("ORCH_A"), "d", "[]", 0, "open"),
        ("q2", OLD, None, "switch:ORCH_B", "orchestrator", _held("ORCH_B"), "d", "[]", 0, "open"),
        ("q3", IN, None, "capability-improve:x", "orchestrator", "q", "d", "[]", 0, "open"),
    ]
    con.executemany(
        "INSERT INTO owner_questions (question_id, ts, run_id, target, repo, question, "
        "default_action, options, expires_ts, status) VALUES (?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    con.commit()
    con.close()
    got = monitor._brain(db, NOW - monitor.WINDOW_DAYS * 86400, NOW)
    assert [q["question_id"] for q in got["switch_questions"]] == ["q1"]
    assert monitor._brain(tmp_path / "absent.db", 0, NOW)["switch_questions"] is None


def test_review_feeds_the_monitor_its_own_positions():
    """`review()` hands the monitor THIS review's positions; a pin on the fragment, unique."""
    source = (switch_review.__file__ and open(switch_review.__file__).read()) or ""
    assert source.count("value_chain_monitor." + "review_positions(") == 1


# --- capability-admission-gate ---------------------------------------------------------------------


def _admission(monkeypatch, judged, enforced, failing):
    registered = {"type": "declaration_registered", "timestamp": IN}
    extra = {
        cid: {"capability_id": cid, "status": "wired", "event_history": [registered]}
        for cid in ("new-a", "new-b")
    }
    population = {"judged": judged, "enforced": enforced, "enforced_failing": failing}
    row, rep = _graded("capability-admission-gate", population, monkeypatch, ledger_extra=extra)
    return row, rep


def test_a_quiet_window_reads_works_not_unusable(monkeypatch):
    """2026-12-10's live state: every new row binding, none failing. Nothing to block is the
    gate's outcome, not a defect."""
    row, rep = _admission(monkeypatch, ["new-a", "new-b", "old"], ["new-a", "new-b"], [])
    assert (row["situation_count"], row["invocation_count"], row["usable"]) == (2, 2, 2)
    assert (row["acted_on"], row["outcome"], row["outcome_success"]) == (2, 2, 2)
    assert row["first_break"] == "works"
    line = next(x for x in monitor.format_lines(rep) if x.startswith("  capability-admission-gate"))
    assert "ledger-wide enforced failing 0" in line, line


def test_a_failing_binding_verdict_is_not_a_success(monkeypatch):
    row, _ = _admission(monkeypatch, ["new-a", "new-b"], ["new-a", "new-b"], ["new-b"])
    assert (row["acted_on"], row["outcome_success"]) == (2, 1)
    row, _ = _admission(monkeypatch, ["new-a", "new-b"], ["new-a", "new-b"], ["new-a", "new-b"])
    assert row["first_break"] == "no_success"


def test_advisory_verdicts_only_read_not_acted_on(monkeypatch):
    """Legacy or waived rows: the verdict binds nothing, so nothing acted on it."""
    row, _ = _admission(monkeypatch, ["new-a", "new-b"], [], [])
    assert (row["usable"], row["acted_on"]) == (2, 0)
    assert row["first_break"] == "not_acted_on"


def test_an_artifact_without_the_enforced_list_is_unmeasured(monkeypatch):
    row, _ = _admission(monkeypatch, ["new-a"], None, None)
    assert row["invocation_count"] == 1 and row["acted_on"] is None
    assert row["first_break"] is None
    unread, _ = _admission(monkeypatch, None, None, None)
    assert unread["usable"] is None and unread["acted_on"] is None


def test_the_weekly_section_carries_the_enforced_list(monkeypatch):
    import capability_admission

    monkeypatch.setenv("ORCH_SWITCH_REVIEW_ADMISSION", "1")
    rep = {
        "rows": [
            {"capability_id": "a", "enforced": True},
            {"capability_id": "b", "enforced": False},
        ],
        "total": 2,
        "enforced_total": 1,
        "enforced_failing": [],
    }
    monkeypatch.setattr(capability_admission, "report", lambda **kw: rep)
    got = switch_review.capability_admission_section(now=NOW)
    assert got["enforced"] == ["a"] and got["enforced_failing"] == []
