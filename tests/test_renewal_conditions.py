"""A ledger hold ends when its completion condition completes; its date is only the stop rule.

`capabilities.renew` held a row for `GATED_TTL_DAYS` and recorded nothing about what the hold waited
for, so the 13 KNOWN_GATES rows renewed on 2026-10-04 all waited for 2027-01-02, rows whose measure
had already completed included. A renewal now carries a completion condition (a probe registered in
`renewal_conditions.PROBES`, the measure it decides, and its source), and `renewal_conditions.settle`
acts on the first read at which the condition completes, whatever the date.

These tests pin that relationship and its voice:

* a condition that completes before the stop date is acted on at the next read (the named test,
  with a deliberate break: date-only holds make it FAIL);
* the stop date reports that the condition never arrived, instead of retiring silently;
* the 13 renewals of 2026-10-04 each get the measure already decided for them, once;
* a refused renewal, a failing measure and a later decision each settle the hold and say so;
* unknown is never a fail, and the drained line is a measured zero.

Tests use temporary ledgers and fixture evidence sources.
"""

from __future__ import annotations

import calendar
import hashlib
import json
from pathlib import Path

import pytest

import capabilities
import experiment_producer
import renewal_conditions


@pytest.fixture(autouse=True)
def _durability_truth_label(monkeypatch):
    """These tests pin the durability label's grading; the acceptance-primary label (default
    since 2026-12-10) is pinned in tests/test_adjudicator_acceptance_truth.py."""
    monkeypatch.setenv("ORCH_ADJUDICATOR_TRUTH", "durability")


DAY = 86400
TTL = capabilities.GATED_TTL_DAYS * DAY
# A fixed clock, so no assertion depends on the day the suite runs.
NOW = calendar.timegm((2026, 12, 7, 12, 0, 0))
STUB = "_test_stub"


@pytest.fixture(autouse=True)
def _fixed_clock_and_stub_probe(monkeypatch):
    monkeypatch.setattr(capabilities, "_now", lambda: NOW)
    state = {"state": "waiting", "line": "stub: not yet"}

    def stub(params, *, held_since, now):
        if state["state"] == "raise":
            raise RuntimeError("source unreadable")
        return {"state": state["state"], "line": state["line"]}

    monkeypatch.setitem(renewal_conditions.PROBES, STUB, stub)
    return state


def _condition(**extra) -> dict:
    return {"probe": STUB, "measure": "n >= 20 graded", "source": "test decision", **extra}


def _ledger(tmp_path: Path, **rows: dict) -> Path:
    path = tmp_path / "capabilities.json"
    capabilities.save(rows, path)
    return path


def _plain(cap_id: str, **fields) -> dict:
    row = capabilities._blank_capability(cap_id)
    row.update({"status": "wired", "expiry": NOW + DAY, **fields})
    return row


def _gate(cap_id: str, **fields) -> dict:
    """A KNOWN_GATES row as registration seeds it: a live gate must carry `next_transition`."""
    row = capabilities._blank_capability(cap_id)
    row.update(json.loads(json.dumps(capabilities.KNOWN_GATES[cap_id])))
    row.update({"next_transition": "retired", **fields})
    return row


def _raw(path: Path, cap_id: str) -> dict:
    return capabilities.load(path, create=False)[cap_id]


def _held(path: Path, cap_id: str):
    return capabilities.pending_condition(_raw(path, cap_id))


@pytest.mark.parametrize("hold", ["manual", "october", "timed_out"])
def test_delivered_outcomes_defer_to_the_existing_decision_hold(tmp_path, hold):
    cid = "synthesis-promotion"
    held_at = calendar.timegm((2026, 10, 4, 12, 0, 0))
    stop_rule = held_at + TTL
    now = stop_rule + DAY if hold == "timed_out" else stop_rule - DAY
    path = _ledger(
        tmp_path,
        **{cid: _gate(cid, expiry=held_at + DAY), "plain": _plain("plain", expiry=now + DAY)},
    )
    capabilities.renew(
        cid,
        reason="hold for the trial",
        evidence_refs=["test#1"],
        path=path,
        timestamp=held_at,
        condition=None if hold == "october" else _condition(),
    )
    if hold == "timed_out":
        capabilities.sweep(path, now=now)
    before = _raw(path, cid)
    before_hold = renewal_conditions.read(now=now, path=path)["rows"][0]

    out = capabilities.auto_renew_on_outcomes(
        [{"capability": name, "outcome_success": 1, "acted_on": 1} for name in (cid, "plain")],
        now=now,
        horizon_days=14,
        path=path,
        env={},
    )

    assert [row["capability_id"] for row in out["renewed"]] == ["plain"]
    assert [row["capability_id"] for row in out["refused"]] == [cid]
    assert "deferred" in out["refused"][0]["reason"]
    assert _raw(path, cid) == before
    after_hold = renewal_conditions.read(now=now, path=path)["rows"][0]
    assert after_hold["held_since"] == before_hold["held_since"] == held_at
    assert after_hold["stop_rule"] == before_hold["stop_rule"] == stop_rule


def _pair_trial(root, index, pair, singles=(6.0, 8.0), *, offset=0, status="completed"):
    import strategy_experiment

    edir = root / f"tick-{index:03d}"
    edir.mkdir(parents=True)
    created = strategy_experiment.PAIR_TEST_SINCE + index + offset
    (edir / "strategy.json").write_text(json.dumps({"created_ts": created}))
    (edir / "meta.json").write_text(json.dumps({"producer": "experiment_producer"}))
    ids = [f"agent-{n}" for n in range(len(singles))]
    receipt = {
        "status": status,
        "scores": {"pair": pair, **dict(zip(ids, singles, strict=True))},
        "comparison": {"pair": {"arm_ids": ["pair"]}, "single": {"arm_ids": ids}},
    }
    (edir / "strategy-receipt.json").write_text(json.dumps(receipt))
    if status == "completed":
        (edir / "producer-evaluation.json").write_text("{}")


@pytest.mark.parametrize(
    ("wins", "non_wins", "state"),
    [(0, 0, "waiting"), (10, 9, "waiting"), (11, 0, "pass"), (11, 9, "pass"), (10, 10, "fail")],
)
def test_the_pair_test_counts_outright_wins_over_the_best_single(
    tmp_path, monkeypatch, wins, non_wins, state
):
    """Cost never decides, and a pair above the MEAN single (7.0) but not the best (8.0) is a non-win."""
    import exp_abcd

    root = tmp_path / "experiments"
    root.mkdir()
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root)
    # The deciding kind comes last, so the tally reads every pair before it stops.
    lost, won = [8.0 if n % 2 else 7.5 for n in range(non_wins)], [8.5] * wins
    for index, pair in enumerate(won + lost if state == "fail" else lost + won):
        _pair_trial(root, index, pair)

    reading = renewal_conditions.strategy_comparison({}, held_since=NOW, now=NOW)

    assert reading["state"] == state, reading
    assert f"wins {wins} of {wins + non_wins} fair pairs" in reading["line"]


def test_unfair_pairs_are_shown_and_never_counted(tmp_path, monkeypatch):
    import exp_abcd
    import strategy_experiment

    root = tmp_path / "experiments"
    root.mkdir()
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root)
    _pair_trial(root, 1, 9.0)
    _pair_trial(root, 2, 9.0, offset=-10)  # before the reviewer repair
    _pair_trial(root, 3, 9.0, singles=(6.0,))  # only one single scored
    _pair_trial(root, 4, None, status="UNKNOWN")
    since = strategy_experiment.PAIR_TEST_SINCE
    window = experiment_producer.PRODUCER_FOLLOWUP_DAYS * DAY
    for now, pending, unscored in ((since + 9, 1, 1), (since + 5 + window, 0, 2)):
        assert strategy_experiment.pair_test(now=now) == {
            "wins": 1,
            "non_wins": 0,
            "unchanged": 0,
            "pending": pending,
            "unscored": unscored,
            "verdict": None,
        }


def test_a_late_early_pair_cannot_reverse_a_verdict(tmp_path, monkeypatch):
    """Eleven pairs launch, then ten more, and the ten finish first, all non-wins. Failing there would
    turn into a pass when the first eleven finish as wins, so the verdict waits until they are judged
    or have ended, and a pair that ended unjudged is never counted after that."""
    import exp_abcd
    import strategy_experiment

    root = tmp_path / "experiments"
    root.mkdir()
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root)
    for index in range(1, 22):
        _pair_trial(root, index, 7.5, status="UNKNOWN" if index <= 11 else "completed")
    since = strategy_experiment.PAIR_TEST_SINCE
    waiting = strategy_experiment.pair_test(now=since + DAY)
    assert (waiting["non_wins"], waiting["pending"], waiting["verdict"]) == (10, 11, None)
    # The producer still visits an unended pair, so its marker may yet appear: no verdict until it stops.
    visited = since + experiment_producer.PRODUCER_FOLLOWUP_DAYS * DAY
    assert strategy_experiment.pair_test(now=visited)["verdict"] is None
    ended = since + DAY + experiment_producer.PRODUCER_FOLLOWUP_DAYS * DAY
    assert strategy_experiment.pair_test(now=ended)["verdict"] == "fail"

    # Time moves on, and somebody scores the eleven by hand: the failure stands.
    early = [root / f"tick-{index:03d}" for index in range(1, 12)]
    for edir in early:
        receipt = json.loads((edir / "strategy-receipt.json").read_text())
        receipt["status"], receipt["scores"]["pair"] = "completed", 9.0
        (edir / "strategy-receipt.json").write_text(json.dumps(receipt))
    late = strategy_experiment.pair_test(now=ended + DAY)
    assert (late["wins"], late["unscored"], late["verdict"]) == (0, 11, "fail")

    # Read inside the window, those receipts without the producer's marker are a judging in progress
    # (evaluate writes the receipt first): still pending, so no verdict; then the marker counts them.
    between = strategy_experiment.pair_test(now=since + DAY)
    assert (between["pending"], between["unscored"], between["verdict"]) == (11, 0, None)
    for edir in early:
        (edir / "producer-evaluation.json").write_text("{}")
    assert strategy_experiment.pair_test(now=since + DAY)["verdict"] == "pass"


@pytest.mark.parametrize(
    ("name", "content", "pending"),
    [
        ("producer-evaluation.json", {"ranking": []}, 0),  # judged once, and the pair got no score
        ("producer-delivery.json", {"status": "discarded", "reason": "72h_without_pr"}, 0),
        ("producer-delivery.json", {"status": "delegated_or_pr"}, 1),  # not a final status
        ("strategy-receipt.json", {"status": "UNKNOWN", "scores": None}, 1),
    ],
)
def test_an_early_pair_that_will_never_be_scored_does_not_hold_the_verdict(
    tmp_path, monkeypatch, name, content, pending
):
    import exp_abcd
    import strategy_experiment

    root = tmp_path / "experiments"
    root.mkdir()
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root)
    _pair_trial(root, 1, None, status="UNKNOWN")
    for index in range(2, 12):
        _pair_trial(root, index, 7.5)
    (root / "tick-001" / name).write_text(json.dumps(content))
    got = strategy_experiment.pair_test(now=strategy_experiment.PAIR_TEST_SINCE + DAY)
    assert (got["non_wins"], got["pending"], got["unscored"]) == (10, pending, 1 - pending)
    assert got["verdict"] == (None if pending else "fail")


@pytest.mark.parametrize("status", [None, "no_winner"])
def test_a_pair_judged_while_the_tally_runs_is_still_pending(tmp_path, monkeypatch, status):
    """The producer's marker (and its delivery status) can land between this read and the next. One
    observation classifies the pair, so it is pending now and counted next time, never written off.
    """
    import exp_abcd
    import strategy_experiment

    root = tmp_path / "experiments"
    root.mkdir()
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root)
    for index in range(1, 22):
        _pair_trial(root, index, 9.0 if index <= 11 else 7.5)
    marker = root / "tick-011" / "producer-evaluation.json"
    marker.unlink()
    real = type(marker).exists

    def exists(path, **kwargs):
        found = real(path, **kwargs)
        if path == marker and not found:
            marker.write_text("{}")
            if status:
                (marker.parent / "producer-delivery.json").write_text(
                    json.dumps({"status": status})
                )
        return found

    monkeypatch.setattr(type(marker), "exists", exists)
    now = strategy_experiment.PAIR_TEST_SINCE + DAY
    during = strategy_experiment.pair_test(now=now)
    assert (during["wins"], during["non_wins"], during["pending"]) == (10, 10, 1)
    assert during["verdict"] is None
    assert strategy_experiment.pair_test(now=now)["verdict"] == "pass"


def test_a_judged_pair_whose_receipt_is_not_written_yet_is_pending(tmp_path, monkeypatch):
    import exp_abcd
    import strategy_experiment

    root = tmp_path / "experiments"
    root.mkdir()
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root)
    _pair_trial(root, 1, 9.0)
    (root / "tick-001" / "strategy-receipt.json").unlink()
    got = strategy_experiment.pair_test(now=strategy_experiment.PAIR_TEST_SINCE + DAY)
    assert (got["pending"], got["unscored"]) == (1, 0)


@pytest.mark.parametrize("meta", [None, "[]", "{}", '{"producer": "operator"}'])
def test_a_trial_the_producer_did_not_field_neither_counts_nor_holds_the_verdict(
    tmp_path, monkeypatch, meta
):
    import exp_abcd
    import strategy_experiment

    root = tmp_path / "experiments"
    root.mkdir()
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root)
    _pair_trial(root, 1, 9.0, status="UNKNOWN")
    path = root / "tick-001" / "meta.json"
    path.unlink() if meta is None else path.write_text(meta)
    for index in range(2, 12):
        _pair_trial(root, index, 7.5)
    got = strategy_experiment.pair_test(now=strategy_experiment.PAIR_TEST_SINCE + DAY)
    assert (got["wins"], got["pending"], got["unscored"], got["verdict"]) == (0, 0, 0, "fail")


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
@pytest.mark.parametrize("position", [0, 1, 2])
def test_a_score_that_is_not_finite_is_no_fair_comparison(bad, position):
    import strategy_experiment

    def compare(pair, first, second):
        return strategy_experiment.pair_against_best_single(
            {
                "status": "completed",
                "scores": {"pair": pair, "a": first, "b": second},
                "comparison": {"pair": {"arm_ids": ["pair"]}, "single": {"arm_ids": ["a", "b"]}},
            }
        )

    scores = [8.0, 6.0, 8.0]
    assert compare(*scores) == (8.0, 8.0)
    scores[position] = bad
    assert compare(*scores) is None


def test_a_patch_the_reviewer_left_unchanged_never_wins(tmp_path, monkeypatch):
    """The judges score every patch blind, so noise can rank a copy above its own original."""
    import exp_abcd
    import strategy_experiment

    root = tmp_path / "experiments"
    root.mkdir()
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root)
    seed = {
        "reviewer": "pair-m",
        "patch_sha256": hashlib.sha256(b"patch").hexdigest(),
        "instructions": exp_abcd.PAIR_REVIEW_INSTRUCTIONS,
    }
    for index, delivered in ((1, b"patch"), (2, b"improved"), (3, None)):
        _pair_trial(root, index, 9.0)
        edir = next(d for d in root.iterdir() if not (d / "review-seed-pair-m.json").exists())
        (edir / "review-seed-pair-m.json").write_text(json.dumps(seed))
        if delivered is not None:  # no recorded patch: unknown, so the scores stand
            (edir / "diff-pair-m.patch").write_bytes(delivered)
    got = strategy_experiment.pair_test()
    assert (got["wins"], got["non_wins"], got["unchanged"]) == (2, 1, 1)
    line = renewal_conditions.strategy_comparison({}, held_since=NOW, now=NOW)["line"]
    assert "1 returned unchanged by the reviewer" in line


def test_a_pair_reviewed_under_other_instructions_is_not_in_this_test(tmp_path, monkeypatch):
    """The count restarted when the reviewer's instructions changed. A pair launched after the restart
    by code that still had the old ones carries no version, so it neither counts nor waits."""
    import exp_abcd
    import strategy_experiment

    root = tmp_path / "experiments"
    root.mkdir()
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root)
    current = exp_abcd.PAIR_REVIEW_INSTRUCTIONS
    for index, seed in enumerate(({"instructions": current}, {}, {"instructions": current - 1})):
        for offset, status in ((0, "completed"), (10, "UNKNOWN")):
            _pair_trial(root, index + offset, 9.0, status=status)
            path = root / f"tick-{index + offset:03d}" / "review-seed-pair-m.json"
            path.write_text(json.dumps(seed))
    got = strategy_experiment.pair_test(now=strategy_experiment.PAIR_TEST_SINCE + DAY)
    assert (got["wins"], got["pending"], got["unscored"]) == (1, 1, 0)


def test_an_absent_experiments_directory_is_unmeasured_not_zero_pairs(tmp_path, monkeypatch):
    import exp_abcd

    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path / "absent")
    path = _ledger(tmp_path, strategy=_plain("strategy"))
    capabilities.renew(
        "strategy",
        reason="hold for the pair test",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - DAY,
        condition=_condition(probe="strategy_comparison"),
    )
    report = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert report["rows"][0]["state"] == "unmeasured"


@pytest.mark.parametrize(
    ("first_attempted_at", "state"),
    [(NOW - DAY - 1, "waiting"), (NOW - DAY, "pass"), (None, "unmeasured")],
)
def test_adjudicator_uses_dated_cases_instead_of_report_time(
    tmp_path, monkeypatch, first_attempted_at, state
):
    import adjudicator_live

    path = tmp_path / "adjudicator-live.json"
    path.write_text(json.dumps({"generated_at": NOW}), encoding="utf-8")
    monkeypatch.setattr(adjudicator_live, "report_path", lambda: path)
    rows = [
        {
            "first_attempted_at": first_attempted_at,
            "attempted_at": NOW,
            "decision": decision,
            "later_truth": truth,
            "certification": {"status": "certified"},
        }
        for _ in range(10)
        for decision, truth in (("uphold_blocker", "FAIL"), ("reject_blocker", "PASS"))
    ]
    monkeypatch.setattr(adjudicator_live, "_load_rows", lambda path: rows)
    monkeypatch.setattr(
        adjudicator_live.retro, "_refresh_saved_verdicts", lambda rows, db=None: None
    )

    reading = renewal_conditions.adjudicator_live_pool({}, held_since=NOW - DAY, now=NOW)

    assert reading["state"] == state, reading


# ---------------------------------------------------------------------------------------------
# The named test (STEP 3): completed before the stop date -> acted on at the next read.
# ---------------------------------------------------------------------------------------------


def test_a_condition_completed_before_its_stop_date_is_acted_on_at_the_next_read(
    tmp_path, _fixed_clock_and_stub_probe
):
    probe = _fixed_clock_and_stub_probe
    path = _ledger(tmp_path, held=_plain("held"))
    held_at = NOW - 10 * DAY
    capabilities.renew(
        "held",
        reason="hold for the trial",
        evidence_refs=["test#1"],
        path=path,
        timestamp=held_at,
        condition=_condition(),
    )
    stop_rule = held_at + TTL
    assert _held(path, "held")["stop_rule"] == stop_rule

    # Not complete: the read holds it, says so, and writes nothing.
    before = _raw(path, "held")
    waiting = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert waiting["counts"]["waiting"] == 1
    assert waiting["completed_held"] == 0
    assert _raw(path, "held") == before

    # The condition completes on day 20 of a 90-day hold: the NEXT read acts on it.
    probe.update(state="pass", line="stub: 21 of 20 graded")
    read_at = NOW + 10 * DAY
    assert read_at < stop_rule, "the point is acting before the date"
    done = renewal_conditions.settle(now=read_at, path=path, env={}, acting={})
    assert done["completed_held_before"] == 1
    assert done["completed_held"] == 0, done
    assert [(s["capability_id"], s["action"]) for s in done["settled"]] == [("held", "renewed")]
    row = _raw(path, "held")
    assert capabilities.pending_condition(row) is None
    assert row["expiry"] == read_at + TTL, "a pass keeps the row through renew, from the read"
    settled = [e for e in row["event_history"] if e["type"] == capabilities.CONDITION_SETTLED_EVENT]
    assert len(settled) == 1 and settled[0]["reading"] == "stub: 21 of 20 graded"
    line = renewal_conditions.format_line(done)
    assert "completed but still held 0" in line
    assert "settled this read 1 (renewed 1)" in line

    # Settled once: the next read has nothing to do and writes nothing.
    after = _raw(path, "held")
    again = renewal_conditions.settle(now=read_at + DAY, path=path, env={}, acting={})
    assert again["rows"] == [] and again["completed_held"] == 0
    assert _raw(path, "held") == after


def test_an_early_pass_on_a_long_hold_can_renew_when_the_window_would_extend_it(
    tmp_path, _fixed_clock_and_stub_probe
):
    path = _ledger(tmp_path, held=_plain("held"))
    hold = capabilities.renew(
        "held",
        reason="hold through the trial stop",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW,
        condition=_condition(stop="2027-06-30"),
    )
    before = _raw(path, "held")
    _fixed_clock_and_stub_probe.update(state="pass", line="stub: passed early")
    renewal_boundary = hold["expiry"] - TTL

    early_at = calendar.timegm((2027, 4, 1, 0, 0, 0))
    saved = {
        "timestamp": early_at,
        "type": capabilities.CONDITION_PASSED_EVENT,
        "probe": STUB,
        "measure": "n >= 20 graded",
        "reading": "stub: passed early",
        "renewal_id": capabilities.pending_condition(before)["renewal_id"],
    }
    for read_at in (early_at, renewal_boundary):
        early = renewal_conditions.settle(now=read_at, path=path, env={}, acting={})
        assert early["counts"]["pass"] == early["completed_held"] == 1
        assert early["settled"][0]["settled"] is False
        assert early["settled"][0]["action"] == "renewal_pending"
        # The first read saves the passing reading, the second finds it; nothing else changes.
        assert _raw(path, "held") == {
            **before,
            "event_history": [*before["event_history"], saved],
        }

    read_at = renewal_boundary + 1
    done = renewal_conditions.settle(now=read_at, path=path, env={}, acting={})
    assert done["completed_held"] == 0
    assert [settlement["action"] for settlement in done["settled"]] == ["renewed"]
    row = _raw(path, "held")
    assert row["expiry"] == read_at + TTL > hold["expiry"]
    assert row["expiry"] == hold["expiry"] + 1
    assert capabilities.pending_condition(row) is None
    (settled,) = [
        e for e in row["event_history"] if e["type"] == capabilities.CONDITION_SETTLED_EVENT
    ]
    assert settled["timestamp"] == read_at and settled["reading"] == "stub: passed early"
    again = renewal_conditions.settle(now=read_at + DAY, path=path, env={}, acting={})
    assert again["settled"] == []
    assert _raw(path, "held") == row


def _early_pass(path, probe, **condition) -> tuple[dict, int]:
    """A `held` row whose condition passed on 2027-04-01 against a 2027-06-30 stop, and the last
    second at which its renewal still waits."""
    hold = capabilities.renew(
        "held",
        reason="hold through the trial stop",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW,
        condition=_condition(stop="2027-06-30", on_fail="retire", **condition),
    )
    probe.update(state="pass", line="stub: passed early")
    early = renewal_conditions.settle(
        now=calendar.timegm((2027, 4, 1, 0, 0, 0)), path=path, env={}, acting={}
    )
    assert [done["action"] for done in early["settled"]] == ["renewal_pending"]
    return hold, hold["expiry"] - TTL


@pytest.mark.parametrize("later", ["fail", "unmeasured", "waiting", "cannot_arrive", "raise"])
def test_the_first_pass_survives_later_readings_and_renews_once(
    tmp_path, _fixed_clock_and_stub_probe, later
):
    path = _ledger(tmp_path, held=_plain("held"))
    hold, boundary = _early_pass(path, _fixed_clock_and_stub_probe)
    saved = _raw(path, "held")
    _fixed_clock_and_stub_probe.update(state=later, line=f"stub: later {later}")

    between = renewal_conditions.settle(now=boundary, path=path, env={}, acting={})
    assert between["counts"]["pass"] == 1 and between["errors"] == []
    assert [done["action"] for done in between["settled"]] == ["renewal_pending"]
    assert between["rows"][0]["line"] == "stub: passed early"
    # A reading taken before the pass was saved, and applied after it, cannot retract it either.
    stale = capabilities.settle_condition(
        "held", verdict="fail", reading="stub: stale fail", path=path, timestamp=boundary
    )
    assert stale["settled"] is False and stale["action"] == "renewal_pending"
    assert _raw(path, "held") == saved

    done = renewal_conditions.settle(now=boundary + 1, path=path, env={}, acting={})
    assert [row["action"] for row in done["settled"]] == ["renewed"]
    row = _raw(path, "held")
    assert row["status"] == "wired" and row["expiry"] == hold["expiry"] + 1
    (settled,) = [
        e for e in row["event_history"] if e["type"] == capabilities.CONDITION_SETTLED_EVENT
    ]
    assert (settled["verdict"], settled["reading"]) == ("pass", "stub: passed early")
    renewal = capabilities._latest_renewal(row)[1]
    assert renewal["evidence_refs"] == [f"renewal-condition:held {STUB}: stub: passed early"]
    again = renewal_conditions.settle(now=boundary + DAY, path=path, env={}, acting={})
    assert again["rows"] == again["settled"] == []
    assert _raw(path, "held") == row


@pytest.mark.parametrize("rule", ["decision", "blocker", "replaced"])
def test_a_saved_pass_keeps_the_decision_and_renewal_rules(
    tmp_path, _fixed_clock_and_stub_probe, rule
):
    path = _ledger(tmp_path, held=_plain("held", last_invocation=NOW - DAY))
    _, boundary = _early_pass(path, _fixed_clock_and_stub_probe)
    _fixed_clock_and_stub_probe.update(state="fail", line="stub: later fail")
    if rule == "decision":
        capabilities.transition(
            "held", "retired", reason="owner decision", path=path, timestamp=boundary
        )
    elif rule == "replaced":  # a pass belongs to the hold it was read for, never to the next one
        capabilities.renew(
            "held",
            reason="a new hold",
            evidence_refs=["test#2"],
            path=path,
            timestamp=boundary,
            condition=_condition(stop="2027-08-30", on_fail="retire"),
        )
    done = renewal_conditions.settle(now=boundary + 1, path=path, env={}, acting={"held": 0})
    expected = {
        "decision": ("decided", "decided"),
        "blocker": ("pass", "kept_to_expiry"),
        "replaced": ("fail", "retired"),
    }
    assert [(row["verdict"], row["action"]) for row in done["settled"]] == [expected[rule]]
    assert _held(path, "held") is None


def test_a_saved_pass_the_reader_missed_is_not_reported_as_never_arrived(
    tmp_path, _fixed_clock_and_stub_probe
):
    path = _ledger(tmp_path, held=_plain("held"))
    hold, _ = _early_pass(path, _fixed_clock_and_stub_probe)
    _fixed_clock_and_stub_probe.update(state="fail", line="stub: later fail")
    assert capabilities.sweep(path, now=hold["expiry"]) == ["held"]
    assert "condition_never_arrived" not in _raw(path, "held")["event_history"][-1]
    done = renewal_conditions.settle(now=hold["expiry"] + DAY, path=path, env={}, acting={})
    assert [row["action"] for row in done["settled"]] == ["renewed"]
    assert _raw(path, "held")["status"] == "wired"


def test_the_stop_date_reports_that_the_condition_never_arrived(tmp_path, monkeypatch):
    held_at = NOW - 100 * DAY
    path = _ledger(tmp_path, held=_plain("held", expiry=held_at + DAY))
    capabilities.renew(
        "held",
        reason="hold for the trial",
        evidence_refs=["test#1"],
        path=path,
        timestamp=held_at,
        condition=_condition(),
    )
    stop_rule = held_at + TTL
    assert stop_rule < NOW

    capabilities.load(path)  # the writing load: the timeout retires the row at its stop rule
    row = _raw(path, "held")
    assert row["status"] == "retired"
    timeout = row["event_history"][-1]
    assert timeout["cause"] == capabilities.EXPIRY_CAUSE
    assert timeout["condition_never_arrived"] == {
        "probe": STUB,
        "measure": "n >= 20 graded",
        "held_since": held_at,
    }

    report = renewal_conditions.read(now=NOW, path=path)
    (only,) = report["rows"]
    assert only["never_arrived"] is True and only["state"] == "waiting"
    assert report["never_arrived"] == 1
    assert "stop rule passed, never arrived 1" in renewal_conditions.format_line(report)


def test_a_condition_that_arrives_after_its_stop_rule_still_brings_the_row_back(
    tmp_path, _fixed_clock_and_stub_probe
):
    """The timeout is not a decision, so the condition stays pending and its drain stays open."""
    path = _ledger(tmp_path, held=_plain("held", status="shadow", expiry=NOW - 99 * DAY))
    capabilities.renew(
        "held",
        reason="hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - 100 * DAY,
        condition=_condition(),
    )
    capabilities.load(path)
    assert _raw(path, "held")["status"] == "retired"

    _fixed_clock_and_stub_probe.update(state="pass", line="stub: arrived late")
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert [s["action"] for s in done["settled"]] == ["renewed"]
    row = _raw(path, "held")
    assert row["status"] == "shadow", "revived to the state the timeout interrupted"
    assert capabilities.pending_condition(row) is None


# ---------------------------------------------------------------------------------------------
# Each verdict settles the hold once, and says what it did.
# ---------------------------------------------------------------------------------------------


def test_a_failing_measure_with_on_fail_retire_retires_as_a_decision(
    tmp_path, _fixed_clock_and_stub_probe
):
    path = _ledger(tmp_path, held=_plain("held"), told=_plain("told"))
    for cid, on_fail in (("held", "retire"), ("told", "report")):
        capabilities.renew(
            cid,
            reason="hold",
            evidence_refs=["test#1"],
            path=path,
            timestamp=NOW - DAY,
            condition=_condition(on_fail=on_fail),
        )
    _fixed_clock_and_stub_probe.update(state="fail", line="stub: 10 of 21 against 0.75")
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert sorted((s["capability_id"], s["action"]) for s in done["settled"]) == [
        ("held", "retired"),
        ("told", "reported"),
    ]
    retired = _raw(path, "held")
    assert retired["status"] == "retired"
    assert [e for e in retired["event_history"] if e["type"] == "transition"][-1]["cause"] == (
        capabilities.CONDITION_CAUSE
    )
    # A decision, never a timeout: renew must not undo it.
    assert capabilities.expiry_retirement(retired) is None
    assert "retired by a decision" in capabilities.renewal_blocker(retired, now=NOW)
    assert _raw(path, "told")["status"] == "wired"
    assert done["completed_held"] == 0


def test_a_pass_whose_renewal_is_refused_settles_and_keeps_the_row_to_its_stop_rule(
    tmp_path, _fixed_clock_and_stub_probe
):
    """Acting is still the renewal currency: a pass never bypasses `renewal_blocker`."""
    path = _ledger(tmp_path, held=_plain("held", last_invocation=NOW - DAY))
    capabilities.renew(
        "held",
        reason="hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - DAY,
        condition=_condition(),
    )
    expiry = _raw(path, "held")["expiry"]
    _fixed_clock_and_stub_probe.update(state="pass", line="stub: passed")
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={"held": 0})
    (settled,) = done["settled"]
    assert settled["action"] == "kept_to_expiry"
    assert "acted_on 0" in settled["detail"]
    row = _raw(path, "held")
    assert row["expiry"] == expiry and row["status"] == "wired"
    assert capabilities.pending_condition(row) is None, "settled once, not re-read every day"
    assert done["completed_held"] == 0


def test_a_decision_after_the_hold_settles_it_as_decided(tmp_path):
    path = _ledger(tmp_path, held=_plain("held"))
    capabilities.renew(
        "held",
        reason="hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - 2 * DAY,
        condition=_condition(),
    )
    capabilities.transition(
        "held",
        "retired",
        reason="owner decision",
        evidence_refs=["owner#2"],
        path=path,
        timestamp=NOW - DAY,
    )
    report = renewal_conditions.read(now=NOW, path=path)
    assert [r["state"] for r in report["rows"]] == ["decided"]
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert [s["action"] for s in done["settled"]] == ["decided"]
    assert _held(path, "held") is None


def test_unknown_is_never_a_fail_and_the_switch_makes_it_read_only(
    tmp_path, _fixed_clock_and_stub_probe
):
    path = _ledger(tmp_path, held=_plain("held"))
    capabilities.renew(
        "held",
        reason="hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - DAY,
        condition=_condition(on_fail="retire"),
    )
    _fixed_clock_and_stub_probe.update(state="raise")
    before = _raw(path, "held")
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert [r["state"] for r in done["rows"]] == ["unmeasured"]
    assert "RuntimeError: source unreadable" in done["rows"][0]["line"]
    assert done["settled"] == [] and _raw(path, "held") == before

    _fixed_clock_and_stub_probe.update(state="fail", line="stub: failed")
    off = renewal_conditions.settle(
        now=NOW, path=path, env={renewal_conditions.SWITCH: "0"}, acting={}
    )
    assert off["applied"] is False and _raw(path, "held") == before
    assert off["completed_held"] == 1, "read-only still counts what it would settle"
    assert "read only" in renewal_conditions.format_line(off)


def test_the_drained_line_is_a_measured_zero_and_an_unreadable_ledger_is_not(tmp_path):
    path = _ledger(tmp_path, plain=_plain("plain"))
    drained = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert drained["status"] == "ok"
    assert drained["completed_held"] == 0  # a count, never its truthiness
    assert renewal_conditions.format_line(drained).startswith(
        "renewal conditions: completed but still held 0 "
    )
    missing = renewal_conditions.settle(now=NOW, path=tmp_path / "absent.json", env={}, acting={})
    assert missing["status"] == "unknown"
    assert renewal_conditions.format_line(missing).startswith("renewal conditions: NOT MEASURED")


# ---------------------------------------------------------------------------------------------
# The 13 renewals of 2026-10-04, migrated with the measures already decided for them.
# ---------------------------------------------------------------------------------------------

OCT_4 = calendar.timegm((2026, 10, 4, 15, 0, 0))


def test_the_migration_names_a_decided_measure_for_each_of_the_13_rows():
    assert len(renewal_conditions.MIGRATION) == 13
    for cid, condition in renewal_conditions.MIGRATION.items():
        assert cid in capabilities.KNOWN_GATES, cid
        stored = capabilities.validate_condition(
            condition, require_probe=condition["probe"] is not None
        )
        assert stored["measure"] and stored["source"], cid
        if condition.get("depends_on"):
            assert condition["depends_on"] in renewal_conditions.MIGRATION, cid
    # A row with no probe is one the owner has already decided: the reader settles it as decided.
    probeless = {cid for cid, c in renewal_conditions.MIGRATION.items() if c["probe"] is None}
    declared = {cid.removeprefix("capability:") for cid in capabilities.DECLARED_RETIREMENTS}
    assert probeless and probeless <= declared, probeless - declared


def test_a_migrated_row_whose_measure_completed_is_acted_on_at_the_first_read(
    tmp_path, monkeypatch
):
    cid = "local-model-profile-trial"
    monkeypatch.setitem(
        renewal_conditions.PROBES,
        renewal_conditions.MIGRATION[cid]["probe"],
        lambda params, **_: {"state": "pass", "line": "stub: 6 instances, every profile rated"},
    )
    path = _ledger(tmp_path, **{cid: _gate(cid, expiry=OCT_4 + DAY)})
    capabilities.renew(  # the 2026-10-04 shape: a date, no condition
        cid,
        reason="hold to the trial",
        evidence_refs=["Audits/2026-10-04"],
        path=path,
        timestamp=OCT_4,
    )
    assert _held(path, cid) is None
    assert renewal_conditions.migration_due(cid, _raw(path, cid)) is not None

    first = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert first["completed_held_before"] == 1 and first["completed_held"] == 0, first
    assert [(s["capability_id"], s["action"]) for s in first["settled"]] == [(cid, "renewed")]
    kinds = [e["type"] for e in _raw(path, cid)["event_history"]]
    assert kinds.count(capabilities.CONDITION_ATTACHED_EVENT) == 1
    assert kinds.count(capabilities.CONDITION_SETTLED_EVENT) == 1

    after = _raw(path, cid)
    second = renewal_conditions.settle(now=NOW + DAY, path=path, env={}, acting={})
    assert second["rows"] == [] and _raw(path, cid) == after, "attached and settled once"


def test_a_migrated_row_still_waiting_is_attached_once_and_keeps_its_stop_rule(
    tmp_path, monkeypatch
):
    cid = "thompson-hybrid-routing"
    # Retired by owner decision 2026-12-22; this tests the mechanism on the row as it was.
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, cid)
    monkeypatch.setitem(
        renewal_conditions.PROBES,
        renewal_conditions.MIGRATION[cid]["probe"],
        lambda params, **_: {"state": "waiting", "line": "stub: 40 of 100 graded per arm"},
    )
    path = _ledger(tmp_path, **{cid: _gate(cid, expiry=OCT_4 + DAY)})
    capabilities.renew(
        cid, reason="hold", evidence_refs=["Audits/2026-10-04"], path=path, timestamp=OCT_4
    )
    report = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    (row,) = report["rows"]
    assert row["state"] == "waiting" and row["stop_rule"] == OCT_4 + TTL
    assert row["stop_rule_on"] == "2027-01-02"
    held = _held(path, cid)
    assert held["held_since"] == OCT_4, "evidence since the hold counts, not since the attachment"
    assert held["condition"]["measure"] == renewal_conditions.MIGRATION[cid]["measure"]
    renewal_conditions.settle(now=NOW + DAY, path=path, env={}, acting={})
    kinds = [e["type"] for e in _raw(path, cid)["event_history"]]
    assert kinds.count(capabilities.CONDITION_ATTACHED_EVENT) == 1


def test_a_row_renewed_on_another_day_is_not_migrated(tmp_path):
    cid = "thompson-hybrid-routing"
    path = _ledger(tmp_path, **{cid: _gate(cid, expiry=NOW + DAY)})
    capabilities.renew(cid, reason="hold", evidence_refs=["x#1"], path=path, timestamp=NOW - DAY)
    assert renewal_conditions.migration_due(cid, _raw(path, cid)) is None
    assert renewal_conditions.read(now=NOW, path=path)["rows"] == []


# ---------------------------------------------------------------------------------------------
# Only the weekly tick writes the real ledger from switch review.
# ---------------------------------------------------------------------------------------------


def test_only_the_tick_flag_lets_switch_review_settle_the_real_ledger(monkeypatch, capsys):
    """2026-12-07: a test drove `switch_review.main()` with only the Brain isolated, and the review
    settled this branch's 13 attachments into the LIVE ledger. A live clock does not mark the tick;
    the flag `orchestrate.sh` passes does."""
    import switch_review

    seen = []
    monkeypatch.setenv("ORCH_VALUE_CHAIN_MONITOR", "0")
    monkeypatch.setenv("ORCH_DISABLE_STEPS", "issue-size-quality")
    monkeypatch.setattr(switch_review, "credential_exposure", lambda **_k: {"status": "disabled"})
    monkeypatch.setattr(
        switch_review, "fleet_delivery_measures", lambda **_k: {"status": "disabled"}
    )
    monkeypatch.setattr(switch_review.python_standard_audit, "snapshot", lambda: {})
    monkeypatch.setattr(
        switch_review, "review", lambda **kw: seen.append(kw) or {"generated_at": NOW}
    )
    assert switch_review.main(["--json", "--env", "process"]) == 0
    assert switch_review.main(["--json", "--env", "process", "--settle-renewal-conditions"]) == 0
    capsys.readouterr()
    assert [kw["settle_renewal_conditions"] for kw in seen] == [False, True]
    tick = (Path(__file__).resolve().parents[1] / "orchestrate.sh").read_text()
    assert "switch_args+=(--settle-renewal-conditions)" in tick


def test_fail_after_timeout_records_decision_and_closes_timeout_revival(
    tmp_path, _fixed_clock_and_stub_probe
):
    """A late failing retire-on-fail probe records a decision transition, not a silent report."""
    path = _ledger(tmp_path, held=_plain("held", status="shadow", expiry=NOW - 99 * DAY))
    capabilities.renew(
        "held",
        reason="hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - 100 * DAY,
        condition=_condition(on_fail="retire"),
    )
    capabilities.load(path)
    timed_out = _raw(path, "held")
    assert timed_out["status"] == "retired"
    assert capabilities.expiry_retirement(timed_out) is not None

    _fixed_clock_and_stub_probe.update(state="fail", line="stub: failed after stop rule")
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert [(s["capability_id"], s["action"]) for s in done["settled"]] == [("held", "retired")]
    assert done["completed_held"] == 0

    row = _raw(path, "held")
    assert row["status"] == "retired"
    transitions = [e for e in row["event_history"] if e["type"] == "transition"]
    assert transitions[-1]["from"] == "retired" and transitions[-1]["to"] == "retired"
    assert transitions[-1]["cause"] == capabilities.CONDITION_CAUSE
    assert "stub: failed after stop rule" in transitions[-1]["evidence_refs"][0]
    assert capabilities.expiry_retirement(row) is None
    assert "retired by a decision" in capabilities.renewal_blocker(row, now=NOW)
    with pytest.raises(ValueError, match="retired by a decision"):
        capabilities.renew(
            "held",
            reason="try timeout revival",
            evidence_refs=["test#2"],
            path=path,
            timestamp=NOW + DAY,
            condition=_condition(),
        )
    assert capabilities.pending_condition(row) is None


def test_a_hold_replaced_between_read_and_apply_discards_the_stale_reading(tmp_path, monkeypatch):
    """Readings apply only to the exact renewal event that produced them, under the ledger lock."""
    path = _ledger(tmp_path, held=_plain("held", expiry=NOW - 5 * DAY))
    first_at = NOW - 10 * DAY
    second_at = NOW - 2 * DAY
    capabilities.renew(
        "held",
        reason="first hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=first_at,
        condition=_condition(on_fail="retire"),
    )
    first_held = _held(path, "held")
    replaced = []

    def replacing_probe(params, *, held_since, now):
        # Simulate another writer replacing the hold after read() starts and before settle applies.
        capabilities.renew(
            "held",
            reason="replacement hold",
            evidence_refs=["test#2"],
            path=path,
            timestamp=second_at,
            condition=_condition(measure="fresh replacement measure", on_fail="retire"),
        )
        replaced.append(_held(path, "held"))
        return {"state": "fail", "line": "stub: stale failure from first hold"}

    monkeypatch.setitem(renewal_conditions.PROBES, STUB, replacing_probe)
    done = renewal_conditions.settle(now=NOW, path=path, env={}, acting={})
    assert len(replaced) == 1
    assert replaced[0]["renewal_id"] != first_held["renewal_id"]
    assert done["settled"] == [
        {
            "capability_id": "held",
            "settled": False,
            "action": None,
            "stale": True,
            "detail": "renewal changed before settlement; reading discarded",
        }
    ]
    assert done["completed_held"] == 0
    row = _raw(path, "held")
    assert row["status"] == "wired", "stale retire-on-fail must not retire the replacement hold"
    assert _held(path, "held") == replaced[0]
    assert not [
        e for e in row["event_history"] if e["type"] == capabilities.CONDITION_SETTLED_EVENT
    ]

    # Same protection for migration attachment: a 2026-10-04 hold replaced before apply must not
    # inherit the old migration condition or settlement.
    cid = "local-model-profile-trial"
    mig_path = _ledger(tmp_path / "mig", **{cid: _gate(cid, expiry=OCT_4 + DAY)})
    capabilities.renew(
        cid,
        reason="2026-10-04 hold",
        evidence_refs=["Audits/2026-10-04"],
        path=mig_path,
        timestamp=OCT_4,
    )

    def replacing_migration_probe(params, *, held_since, now):
        capabilities.renew(
            cid,
            reason="auto-renewed on outcomes",
            evidence_refs=["value-chain:1"],
            path=mig_path,
            timestamp=NOW - DAY,
            condition=None,
        )
        return {"state": "pass", "line": "stub: stale migration pass"}

    monkeypatch.setitem(
        renewal_conditions.PROBES,
        renewal_conditions.MIGRATION[cid]["probe"],
        replacing_migration_probe,
    )
    mig_done = renewal_conditions.settle(now=NOW, path=mig_path, env={}, acting={})
    assert mig_done["settled"][0]["settled"] is False and mig_done["settled"][0]["stale"] is True
    assert mig_done["completed_held"] == 0
    mig_row = _raw(mig_path, cid)
    kinds = [e["type"] for e in mig_row["event_history"]]
    assert capabilities.CONDITION_ATTACHED_EVENT not in kinds
    assert capabilities.CONDITION_SETTLED_EVENT not in kinds
    assert mig_row["expiry"] == NOW - DAY + TTL


def test_triage_shadow_probe_scopes_counts_to_held_since(tmp_path, monkeypatch):
    """Pre-hold triage cycles and followed receipts never settle a newer hold."""
    import feedback
    import outcomes
    import triage_shadow

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **k: None)

    held_since = NOW - 5 * DAY
    seq = 0

    def add_triage_evidence(tag: str, ts_sec: int, *, legacy_link: bool = False) -> None:
        nonlocal seq
        seq += 1
        issue_num = 100 + seq
        pr_num = 200 + seq
        ts_ns = ts_sec * 1_000_000_000
        pick = f"stranske/Orchestrator#{issue_num}"
        triage_shadow._append(
            triage_shadow.corpus_path(),
            {
                "schema_version": 1,
                "ts": ts_ns,
                "shadow": True,
                "candidate_count": 1,
                "candidate_targets": [pick],
                "rule_pick": pick,
                "triage_top_three": [pick],
                "triage_valid": True,
                "live_proposal": True,
                "role_run_id": f"role-{tag}",
                "backend_run_id": f"backend-{tag}",
            },
        )
        receipt: dict[str, object] = {
            "ts": ts_ns + 1_000_000_000,
            "role_run_id": f"role-{tag}",
            "picked": pick,
        }
        link: dict[str, object] = {"status": "followed", "run_id": f"run-{tag}"}
        if legacy_link:
            link["consumed_ts"] = receipt["ts"]
        else:
            receipt["consumption_id"] = f"cid-{tag}"
            link["consumption_id"] = f"cid-{tag}"
        triage_shadow._append(triage_shadow.consumed_path(), receipt)
        triage_shadow._append(triage_shadow.linked_path(), link)
        triage_shadow._append(
            outcomes._pr_cover_path(),
            {
                "repo": "stranske/Orchestrator",
                "pr": pr_num,
                "covers": [issue_num],
                "final": True,
            },
        )
        feedback.record_run(
            f"run-{tag}",
            pick,
            "implement",
            "codex",
            mode="local",
            ts=ts_sec + 10,
            pr_number=pr_num,
        )
        feedback.record_outcome(
            f"run-{tag}",
            merged=True,
            durability="durable",
            adjudicated_verdict="PASS",
        )

    # Pre-hold evidence exceeds the thresholds on its own (including a legacy consumed_ts link).
    add_triage_evidence("pre-1", held_since - 3 * DAY, legacy_link=True)
    add_triage_evidence("pre-2", held_since - 2 * DAY)
    add_triage_evidence("pre-3", held_since - DAY)

    assert triage_shadow.pool_followed() == 3
    assert triage_shadow.pool_followed(since_ts=held_since) == 0
    unscoped = triage_shadow.summary()
    scoped = triage_shadow.summary(since_ts=held_since)
    assert unscoped["triage"]["judged"] == 3 and unscoped["rule"]["judged"] == 3
    assert scoped["triage"]["judged"] == 0 and scoped["rule"]["judged"] == 0

    pre_only = renewal_conditions.triage_shadow_pool(
        {"followed_pool": 2, "judged_min": 2}, held_since=held_since, now=NOW
    )
    assert pre_only["state"] == "waiting", pre_only
    assert "followed 0 of 2" in pre_only["line"]
    assert "judged triage 0, rule 0" in pre_only["line"]

    # Post-hold evidence settles once it reaches the hold's own thresholds.
    add_triage_evidence("post-1", held_since + DAY)
    add_triage_evidence("post-2", held_since + 2 * DAY)
    post = renewal_conditions.triage_shadow_pool(
        {"followed_pool": 2, "judged_min": 2}, held_since=held_since, now=NOW
    )
    assert post["state"] == "pass", post
    assert "followed 2 of 2" in post["line"]
    assert "(2 judged)" in post["line"]


@pytest.mark.parametrize(
    ("merged_at", "need", "state"),
    [
        ("2026-12-07T00:00:00Z", 6, "waiting"),
        ("2026-12-07T00:00:00Z", 2, "pass"),
        ("2026-12-05T00:00:00Z", 2, "waiting"),
        (None, 2, "unmeasured"),
    ],
)
def test_codemod_counts_durability_only_for_dated_merges(
    tmp_path, monkeypatch, merged_at, need, state
):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    artifact = tmp_path / "capability-program" / "codemod-campaign.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(
        json.dumps(
            {
                "repos": {
                    repo: {
                        "merged": True,
                        "durable": True,
                        "delivery_prs": [{"state": "MERGED", "mergedAt": merged_at}],
                    }
                    for repo in ("a", "b")
                }
            }
        ),
        encoding="utf-8",
    )
    reading = renewal_conditions.codemod_campaign_durable(
        {"durable_min": need}, held_since=NOW - DAY, now=NOW
    )
    assert reading["state"] == state, reading


@pytest.mark.parametrize(
    ("brain", "copy", "state", "words"),
    [
        # The live case of 2026-12-15: the copy was written before Brain judged the PRs.
        (("durable", "durable"), (None, None), "pass", "durability judged 2, durable 2 of 2"),
        # Brain's later verdict outranks a stale copy, so a revert cannot be hidden by it.
        (("durable", "reverted"), (True, True), "fail", "durability judged 2, durable 1 of 2"),
        # Brain has no outcome for one row: that row keeps the copy's verdict.
        (("durable", None), (None, True), "pass", "durability judged 2, durable 2 of 2"),
        # Neither source judged anything: unknown, never a fail.
        ((None, None), (None, None), "unmeasured", "neither Brain nor the artifact"),
    ],
)
def test_codemod_durability_is_read_from_brain_not_the_campaign_copy(
    tmp_path, monkeypatch, brain, copy, state, words
):
    """The artifact's `durable` is refreshed only when the codemod lane runs a campaign, which is
    the work range-lane-rollout's hold is about, so a probe reading the copy could not complete
    while held. The probe reads Brain through the lane's own measure."""
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **k: None)
    repos = ("stranske/a", "stranske/b")
    for repo, durability in zip(repos, brain):
        if durability is None:
            continue
        feedback.record_run(
            f"run-{repo}",
            f"{repo}#10",
            "implement",
            "codex",
            mode="local",
            ts=NOW - 3600,
            pr_number=10,
        )
        feedback.record_outcome(f"run-{repo}", merged=True, durability=durability)
    artifact = tmp_path / "capability-program" / "codemod-campaign.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(
        json.dumps(
            {
                "repos": {
                    repo: {
                        "target": f"{repo}#9",
                        "merged": True,
                        "durable": stored,
                        "delivery_prs": [
                            {"number": 10, "state": "MERGED", "mergedAt": "2026-12-07T00:00:00Z"}
                        ],
                    }
                    for repo, stored in zip(repos, copy)
                }
            }
        ),
        encoding="utf-8",
    )

    reading = renewal_conditions.codemod_campaign_durable(
        {"durable_min": 2}, held_since=NOW - DAY, now=NOW
    )

    assert reading["state"] == state, reading
    assert words in reading["line"], reading


def test_codemod_says_when_brains_measure_failed_and_the_copy_counted(tmp_path, monkeypatch):
    """A row whose Brain measure raises keeps the copy's verdict, and the line names it, so a
    pass built partly on the copy is visible where the hold is read."""
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **k: None)
    feedback.record_run(
        "run-a", "stranske/a#10", "implement", "codex", mode="local", ts=NOW - 3600, pr_number=10
    )
    feedback.record_outcome("run-a", merged=True, durability="durable")
    merged_at = "2026-12-07T00:00:00Z"
    artifact = tmp_path / "capability-program" / "codemod-campaign.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(
        json.dumps(
            {
                "repos": {
                    "stranske/a": {
                        "target": "stranske/a#9",
                        "merged": True,
                        "durable": None,
                        "delivery_prs": [{"number": 10, "state": "MERGED", "mergedAt": merged_at}],
                    },
                    # No PR number: the lane's measure raises KeyError for this row.
                    "stranske/b": {
                        "target": "stranske/b#9",
                        "merged": True,
                        "durable": True,
                        "delivery_prs": [{"state": "MERGED", "mergedAt": merged_at}],
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    reading = renewal_conditions.codemod_campaign_durable(
        {"durable_min": 2}, held_since=NOW - DAY, now=NOW
    )

    assert reading["state"] == "pass", reading
    assert "durable 2 of 2" in reading["line"], reading
    assert "Brain's measure failed for 1 row(s)" in reading["line"], reading
    assert "stranske/b#9 KeyError" in reading["line"], reading


@pytest.mark.parametrize(
    ("proposal_ts", "state"),
    [(NOW - DAY - 1, "waiting"), (NOW - DAY, "pass"), (None, "unmeasured")],
)
def test_stage2_deficit_must_move_during_the_hold(tmp_path, monkeypatch, proposal_ts, state):
    import redirect_shadow

    path = tmp_path / "redirect.jsonl"
    path.write_text(
        json.dumps({"kind": "redirect_proposal", "valid_proposal": True, "ts": proposal_ts}),
        encoding="utf-8",
    )
    monkeypatch.setattr(redirect_shadow, "CORPUS_PATH", path)

    reading = renewal_conditions.stage2_deficits_moved(
        {"baseline": {"valid_proposals": redirect_shadow.READINESS_TARGET}},
        held_since=NOW - DAY,
        now=NOW,
    )

    assert reading["state"] == state, reading


def test_direct_switch_review_requires_opt_in_to_settle_while_preserving_auto_renew(
    tmp_path, monkeypatch, _fixed_clock_and_stub_probe
):
    """Report-only direct `review()` does not settle holds, while outcome auto-renew stays independent."""
    import switch_review
    import value_chain_monitor

    path = _ledger(
        tmp_path,
        held=_plain("held", expiry=NOW + 40 * DAY),
        delivering=_plain("delivering", expiry=NOW + 3 * DAY),
    )
    capabilities.renew(
        "held",
        reason="hold",
        evidence_refs=["test#1"],
        path=path,
        timestamp=NOW - DAY,
        condition=_condition(),
    )
    _fixed_clock_and_stub_probe.update(state="pass", line="stub: completed")

    monkeypatch.setattr(switch_review, "stale_runners", lambda **_: [])
    monkeypatch.setattr(switch_review, "mirror_drift", lambda **_: {"status": "ok"})
    monkeypatch.setattr(switch_review, "fleet_gates", lambda **_: {"suspect": False})
    monkeypatch.setattr(switch_review, "_exploration_gate", lambda: {"suspect": False})
    monkeypatch.setattr(switch_review, "_capability_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(
        switch_review, "firing_regressions", lambda **_: {"status": "unknown", "rows": []}
    )
    monkeypatch.setattr(
        value_chain_monitor,
        "report",
        lambda **_: {
            "total": 1,
            "rows": [
                {
                    "capability": "delivering",
                    "situation_count": 5,
                    "invocation_count": 5,
                    "usable": 5,
                    "acted_on": 5,
                    "outcome": 5,
                    "outcome_success": 4,
                    "first_break": "works",
                }
            ],
            "errors": [],
        },
    )

    rep_default = switch_review.review(
        now=NOW,
        env={},
        path=path,
        feature_goals_fn=lambda _now: {"drifting": [], "errors": []},
    )
    assert _held(path, "held") is not None, "default direct review() must not settle conditions"
    assert [r["capability_id"] for r in rep_default["auto_renew"]["renewed"]] == ["delivering"]

    rep_opt_in = switch_review.review(
        now=NOW,
        env={},
        path=path,
        feature_goals_fn=lambda _now: {"drifting": [], "errors": []},
        settle_renewal_conditions=True,
    )
    assert _held(path, "held") is None
    assert [
        (s["capability_id"], s["action"]) for s in rep_opt_in["renewal_conditions"]["settled"]
    ] == [("held", "renewed")]


def _arms(inv: tuple[int, int, int], hold: tuple[int, int, int]) -> dict:
    """compare()'s shape: (judged, success, maturing) per arm."""

    def arm(row: tuple[int, int, int]) -> dict:
        return {
            "assigned": row[0] + row[2],
            "judged": row[0],
            "success": row[1],
            "maturing": row[2],
        }

    out = {"hook": "closer:stall", "capability": "cap", "invoke": arm(inv), "hold": arm(hold)}
    if inv[0] and hold[0]:  # compare() sets uplift only when both arms have a rate
        out["uplift"] = inv[1] / inv[0] - hold[1] / hold[0]
    return out


@pytest.mark.parametrize(
    "cmp, state, needle",
    [
        # The supervisor at the 2026-12-11 decision: the hold arm has judged nothing yet. The
        # waiting line still prints both arms, zeros included, so "waiting" is never silent.
        (_arms((6, 3, 5), (0, 0, 2)), "waiting", "hold 0/0 judged (no rate; 2 maturing)"),
        (_arms((30, 21, 0), (30, 12, 0)), "pass", "uplift +30%"),
        (_arms((30, 9, 0), (30, 12, 0)), "fail", "hold 12/30 judged (40%"),
        ({"unmeasured": "no outcome reader: x"}, "unmeasured", "no outcome reader"),
    ],
)
def test_a_lane_hook_hold_settles_on_its_invoke_arm_against_its_hold_arm(
    monkeypatch, cmp, state, needle
):
    """live-keepalive-supervisor's 2026-10-04 condition waited on role-redirect, retired by decision,
    so it could only print cannot_arrive. Its replacement reads the closer:stall arms through the
    lane hook's own compare/decide, so the hold and the hook share one MIN_PER_ARM."""
    import lane_hooks

    seen = {}

    def fake_compare(hook, capability, **kw):
        seen.update(hook=hook, capability=capability)
        return cmp

    monkeypatch.setattr(lane_hooks, "compare", fake_compare)
    reading = renewal_conditions.lane_hook_uplift(
        {"hook": "closer:stall", "capability": "live-keepalive-supervisor"},
        held_since=NOW - DAY,
        now=NOW,
    )
    assert reading["state"] == state, reading
    assert needle in reading["line"], reading["line"]
    assert seen == {"hook": "closer:stall", "capability": "live-keepalive-supervisor"}
    if state != "unmeasured":
        assert f"minimum {lane_hooks.MIN_PER_ARM} judged per arm" in reading["line"]


def test_the_lane_hook_condition_validates_and_names_its_params():
    stored = capabilities.validate_condition(
        {
            "probe": "lane_hook_uplift",
            "measure": "stalled-PR merge rate with its text vs without, >= 30 judged per arm",
            "source": "owner decision 2026-12-11",
            "params": {"hook": "closer:stall", "capability": "live-keepalive-supervisor"},
        }
    )
    assert stored["probe"] == "lane_hook_uplift"
    missing = renewal_conditions.lane_hook_uplift({}, held_since=NOW - DAY, now=NOW)
    assert missing["state"] == "unmeasured" and "needs params" in missing["line"]


def _review(tmp_path, monkeypatch, *, generated_at, row):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    chain = {"generated_at": generated_at, "window_days": 90, "rows": [row] if row else []}
    (tmp_path / renewal_conditions.SWITCH_REVIEW_ARTIFACT).write_text(
        json.dumps({"value_chain": chain}), encoding="utf-8"
    )


VCM = renewal_conditions.value_chain_measured
# Own names: a module-level NOW here would rebind the NOW every test above reads at call time.
VC_HELD = 1_797_800_000
VC_NOW = VC_HELD + 8 * 86400


def test_value_chain_measured_passes_on_a_measured_zero_and_waits_on_unknown(tmp_path, monkeypatch):
    """Owner decisions 2026-12-20: capability-propensity and research-usage-guard were revived
    because their chain was UNMEASURED. A measured zero completes the condition (the expiry judges
    it); None is unknown and only waits. One sentinel must never mean both."""
    params = {"capability": "research-usage-guard"}
    row = {"capability": "research-usage-guard", "usable": 0, "acted_on": 0}
    _review(tmp_path, monkeypatch, generated_at=VC_HELD + 86400, row=row)
    got = VCM(params, held_since=VC_HELD, now=VC_NOW)
    assert got["state"] == "pass", got
    assert "usable 0; acted_on 0" in got["line"], got

    _review(tmp_path, monkeypatch, generated_at=VC_HELD + 86400, row={**row, "acted_on": None})
    got = VCM(params, held_since=VC_HELD, now=VC_NOW)
    assert got["state"] == "waiting" and "acted_on unmeasured" in got["line"], got


def test_value_chain_measured_never_settles_on_a_review_from_before_the_hold(tmp_path, monkeypatch):
    row = {"capability": "capability-propensity", "usable": 5, "acted_on": 2}
    _review(tmp_path, monkeypatch, generated_at=VC_HELD - 1, row=row)
    got = VCM({"capability": "capability-propensity"}, held_since=VC_HELD, now=VC_NOW)
    assert got["state"] == "waiting" and "predates the hold" in got["line"], got


@pytest.mark.parametrize("case", ["no_file", "no_row", "no_time", "no_capability"])
def test_value_chain_measured_is_unmeasured_never_a_fail_when_it_cannot_read(
    tmp_path, monkeypatch, case
):
    params = {"capability": "capability-propensity"}
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    if case == "no_row":
        _review(tmp_path, monkeypatch, generated_at=VC_HELD + 1, row=None)
    if case == "no_time":
        _review(tmp_path, monkeypatch, generated_at=None, row={"capability": "x"})
    if case == "no_capability":
        params = {}
    got = VCM(params, held_since=VC_HELD, now=VC_NOW)
    assert got["state"] == "unmeasured", (case, got)


def test_switch_review_keeps_a_measured_expiry_retired_row_visible():
    """#1942: capability-propensity stays retired until value_chain_measured settles; the row must
    remain in switch-review.md once usable and acted_on are integers."""
    import switch_review as sr

    rows = [
        {"capability": "live-cap", "usable": 1, "acted_on": 1},
        {
            "capability": "capability-propensity",
            "retired_by_expiry": True,
            "usable": 0,
            "acted_on": 0,
        },
        {"capability": "ghost", "retired_by_expiry": True, "usable": None, "acted_on": None},
    ]
    assert [r["capability"] for r in sr._display_value_chain_rows(rows, set())] == [
        "live-cap",
        "capability-propensity",
    ]


def test_value_chain_measured_is_a_registered_probe_a_renewal_can_name():
    condition = capabilities.validate_condition(
        {
            "probe": "value_chain_measured",
            "measure": "the weekly monitor prints usable and acted_on for the row",
            "source": "owner decision 2026-12-20",
            "params": {"capability": "capability-propensity"},
            "on_fail": "report",
        }
    )
    assert condition["probe"] == "value_chain_measured", condition
