"""role-triage's gate criterion `role_disagreement`, counted (owner decision 2026-12-08).

The gate reads ready only when triage's flags are shown to predict worse outcomes at opener:start:
at least `role_disagreement_min_judged` judged starts on each side and the flagged starts' success
lower by at least `role_disagreement_min_gap`. Every rendering branch is reached here with exact
counts (never a truthiness check on a count), and live-keepalive-supervisor's identically named
requirement stays uncountable.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

import capabilities
import lane_hooks as lh

NOW = 2_000_000_000
DAY = 86400
CRIT = capabilities.ROLE_DISAGREEMENT_CRITERIA
MIN = CRIT["role_disagreement_min_judged"]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _round(ts: float, *items: dict) -> str:
    return json.dumps({"round": "r", "ts": _iso(ts), "items": list(items)})


def _start(
    target: str, flagged: bool | None, action: str = "start", *, arm: str | None = None
) -> dict:
    hook: dict = {"not_applicable": ["repo-playbook"]}
    if flagged is True:
        hook[arm or "invoke"] = ["role-triage"]
    elif flagged is False:
        hook["not_applicable"].append("role-triage")
    return {"action": action, "target": target, "lane_hook": hook}


def _triage_row(ts: float, verdicts: dict[str, str]) -> str:
    return json.dumps(
        {
            "ts": int(ts * 1e9),
            "triage_valid": True,
            "live_proposal": True,
            "recommendations": [{"target": t, "action": a} for t, a in verdicts.items()],
        }
    )


def _write_rounds(
    tmp_path, flagged_ok, flagged_bad, unflagged_ok, unflagged_bad, age_days=5, untriaged=0
):
    """Rounds with judged starts (older than JUDGE_AFTER_HOURS), a closer outcome log, and a triage
    corpus giving every not-flagged start a work_now/defer verdict an hour before it, except the
    `untriaged` ones, which have none (they all succeed, so counting them would move a rate)."""
    rounds, outcomes = [], []
    verdicts: dict[str, str] = {}
    ts = NOW - age_days * DAY
    n = 0
    for flagged, ok, count in (
        (True, True, flagged_ok),
        (True, False, flagged_bad),
        (False, True, unflagged_ok),
        (False, False, unflagged_bad),
        (None, True, untriaged),
    ):
        for _ in range(count):
            n += 1
            target = f"o/r#{n}"
            rounds.append(_round(ts, _start(target, False if flagged is None else flagged)))
            if flagged is False:
                verdicts[target] = "work_now" if n % 2 else "defer"
            outcomes.append(
                json.dumps(
                    {"issue": target, "disposition": "met" if ok else "followup", "ts": ts + 3600}
                )
            )
    corpus = tmp_path / "capability-program" / "triage-shadow.jsonl"
    corpus.parent.mkdir(parents=True, exist_ok=True)
    corpus.write_text(_triage_row(ts - 3600, verdicts) + "\n")
    rounds_path = tmp_path / "opener-core" / "rounds.jsonl"
    rounds_path.parent.mkdir(parents=True, exist_ok=True)
    rounds_path.write_text("\n".join(rounds) + "\n")
    outcomes_path = tmp_path / "closer-core" / "outcomes.jsonl"
    outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    outcomes_path.write_text("\n".join(outcomes) + "\n")
    return rounds_path, outcomes_path


def _measure(tmp_path, **kw):
    return lh.triage_disagreement(
        min_judged=MIN,
        min_gap=CRIT["role_disagreement_min_gap"],
        window_days=CRIT["role_disagreement_window_days"],
        now=NOW,
        path=tmp_path / "opener-core" / "rounds.jsonl",
        corpus=tmp_path / "capability-program" / "triage-shadow.jsonl",
        outcome=lh.closer_outcome(tmp_path / "closer-core" / "outcomes.jsonl"),
        **kw,
    )


def _triage_cap(**over) -> dict:
    gate = capabilities.KNOWN_GATES["role-triage"]
    return {
        "capability_id": "role-triage",
        "gate_reason": gate["gate_reason"],
        "gate_criteria": json.loads(json.dumps(gate["gate_criteria"])),
        "causal_evidence": {
            "readiness": {
                "durable_subjects": [f"s{i}" for i in range(81)],
                "scored_outcomes": 110,
                "failures": 0,
                "rework": 0,
                "latest_evidence_ts": NOW - DAY,
            }
        },
        **over,
    }


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    return tmp_path


# ---- the evaluator's four states ------------------------------------------------------------------


def test_short_reports_a_count_of_the_floor_never_cannot_supply(tmp_path):
    _write_rounds(tmp_path, flagged_ok=2, flagged_bad=1, unflagged_ok=8, unflagged_bad=4)
    got = _measure(tmp_path)
    assert got["state"] == "short" and got["met"] is False and got["measured"] is False
    assert got["flagged"]["judged"] == 3 and got["unflagged"]["judged"] == 12
    assert got["line"].startswith(
        f"unmet: 3 of {MIN} judged flagged starts (unflagged 12 of {MIN})"
    )
    assert "cannot supply" not in got["line"]


def test_zero_judged_prints_zero_of_the_floor(tmp_path):
    """The drained-to-nothing input: an empty log is a measured 0, not unmeasured."""
    _write_rounds(tmp_path, 0, 0, 0, 0)
    got = _measure(tmp_path)
    assert got["state"] == "short"
    assert got["flagged"]["judged"] == 0 and got["unflagged"]["judged"] == 0
    assert got["line"].startswith(f"unmet: 0 of {MIN} judged flagged starts (unflagged 0 of {MIN})")


def test_measured_and_predictive_is_met_with_both_rates(tmp_path):
    _write_rounds(tmp_path, flagged_ok=5, flagged_bad=5, unflagged_ok=16, unflagged_bad=4)
    got = _measure(tmp_path)
    assert got["state"] == "predictive" and got["met"] is True and got["measured"] is True
    assert got["gap"] == pytest.approx(0.30)
    assert "met: triage's flags predict worse outcomes" in got["line"]
    assert "flagged 5/10 = 50% vs unflagged 16/20 = 80%" in got["line"]


def test_measured_and_not_predictive_is_unmet_with_both_rates(tmp_path):
    _write_rounds(tmp_path, flagged_ok=9, flagged_bad=1, unflagged_ok=16, unflagged_bad=4)
    got = _measure(tmp_path)
    assert got["state"] == "not_predictive" and got["met"] is False and got["measured"] is True
    assert "unmet: triage's flags do not predict worse outcomes" in got["line"]
    assert "flagged 9/10 = 90% vs unflagged 16/20 = 80%" in got["line"]


def test_a_gap_exactly_at_the_minimum_counts_despite_float_rounding(tmp_path):
    # 0.9 - 0.8 is 0.0999... in floats; the rule is "lower by at least 10 points".
    _write_rounds(tmp_path, flagged_ok=8, flagged_bad=2, unflagged_ok=9, unflagged_bad=1)
    assert _measure(tmp_path)["state"] == "predictive"
    _write_rounds(tmp_path, flagged_ok=9, flagged_bad=1, unflagged_ok=9, unflagged_bad=1)
    assert _measure(tmp_path)["state"] == "not_predictive"  # equal rates: no prediction


def test_an_unreadable_log_is_unmeasured_never_a_zero(state):
    def measure():
        return lh.triage_disagreement(min_judged=MIN, min_gap=0.1, window_days=90, now=NOW)

    got = measure()  # nothing written: the opener's log is absent
    assert got["state"] == "unmeasured" and got["met"] is None
    assert got["line"].startswith("unmeasured: FileNotFoundError")
    rounds, outcomes = _write_rounds(state, 1, 0, 1, 0)
    outcomes.unlink()  # the opener's log reads, the closer's outcome log does not
    got = measure()
    assert got["state"] == "unmeasured" and got["met"] is None
    assert "outcomes.jsonl" in got["line"]


# ---- the population -------------------------------------------------------------------------------


def test_population_is_first_offer_per_target_inside_one_window_judged_after_maturing(tmp_path):
    rounds_path = tmp_path / "rounds.jsonl"
    rounds_path.write_text(
        "\n".join(
            [
                "{not json",
                # first offer flagged, a later retry unflagged: intention to treat keeps flagged
                _round(NOW - 10 * DAY, _start("o/r#1", True)),
                _round(NOW - 9 * DAY, _start("o/r#1", False, "retry-start")),
                _round(NOW - 10 * DAY, _start("o/r#2", False)),
                # role-triage not consulted (declined / unbound): not in either population
                _round(NOW - 10 * DAY, _start("o/r#3", None)),
                # outside the window: not counted on either side
                _round(NOW - 91 * DAY, _start("o/r#4", True)),
                # inside the window but younger than JUDGE_AFTER_HOURS: maturing, not judged
                _round(NOW - 3600, _start("o/r#5", True)),
            ]
        )
        + "\n"
    )
    corpus = tmp_path / "triage-shadow.jsonl"
    corpus.write_text(_triage_row(NOW - 11 * DAY, {"o/r#2": "work_now"}) + "\n")
    offers = lh.triage_offers(since=NOW - 90 * DAY, path=rounds_path, corpus=corpus)
    assert [(o["target"], o["side"]) for o in offers] == [
        ("o/r#1", "flagged"),
        ("o/r#2", "unflagged"),
        ("o/r#5", "flagged"),
    ]
    got = lh.triage_disagreement(
        min_judged=MIN,
        min_gap=0.1,
        window_days=90,
        now=NOW,
        path=rounds_path,
        corpus=corpus,
        outcome=lambda target, since: target in {"o/r#1", "o/r#2", "o/r#5"},
    )
    assert got["flagged"] == {
        "starts": 2,
        "judged": 1,
        "success": 1,
        "maturing": 1,
        "rate": 1.0,
    }
    assert got["unflagged"]["starts"] == 1 and got["unflagged"]["judged"] == 1


# ---- invoke vs hold pooling (#1635) ---------------------------------------------------------------


def _hold_pooling_disagreement_fixture(tmp_path):
    """Fixture from adversarial review #1635: invoke 7/8 met, hold 0/2 met, unflagged 16/20 met."""
    rounds, outcomes = [], []
    verdicts: dict[str, str] = {}
    ts = NOW - 5 * DAY
    n = 0
    for _ in range(20):
        n += 1
        target = f"o/r#{n}"
        rounds.append(_round(ts, _start(target, False)))
        verdicts[target] = "work_now"
        outcomes.append(
            json.dumps(
                {"issue": target, "disposition": "met" if n <= 16 else "followup", "ts": ts + 3600}
            )
        )
    for i in range(8):
        n += 1
        target = f"o/r#{n}"
        rounds.append(_round(ts, _start(target, True)))
        outcomes.append(
            json.dumps(
                {"issue": target, "disposition": "met" if i < 7 else "followup", "ts": ts + 3600}
            )
        )
    for _ in range(2):
        n += 1
        target = f"o/r#{n}7"
        rounds.append(_round(ts, _start(target, True, arm="hold")))
        outcomes.append(json.dumps({"issue": target, "disposition": "followup", "ts": ts + 3600}))
    corpus = tmp_path / "capability-program" / "triage-shadow.jsonl"
    corpus.parent.mkdir(parents=True, exist_ok=True)
    corpus.write_text(_triage_row(ts - 3600, verdicts) + "\n")
    rounds_path = tmp_path / "opener-core" / "rounds.jsonl"
    rounds_path.parent.mkdir(parents=True, exist_ok=True)
    rounds_path.write_text("\n".join(rounds) + "\n")
    outcomes_path = tmp_path / "closer-core" / "outcomes.jsonl"
    outcomes_path.parent.mkdir(parents=True, exist_ok=True)
    outcomes_path.write_text("\n".join(outcomes) + "\n")
    return rounds_path, corpus, outcomes_path


def _triage_offers_main_line_pooling(**kwargs) -> list[dict]:
    """origin/main `_first_offers`: invoke and hold both read as flagged before side assignment."""
    raw = lh._first_offers(
        since=kwargs["since"],
        path=kwargs.get("path"),
        capability=kwargs.get("capability", lh.TRIAGE_CAPABILITY),
    )
    pending = [r for r in raw if r["arm"] == "na" and r["recorded"] is None]
    index = (
        lh.triage_verdict_index(since=kwargs["since"], path=kwargs.get("corpus")) if pending else {}
    )
    out = []
    for r in raw:
        if r["arm"] in ("invoke", "hold"):
            side = "flagged"
        else:
            cls = r["recorded"] or lh.verdict_at(index, r["target"], r["at"])
            side = "unflagged" if cls in ("work_now", "defer") else "untriaged"
        out.append({"target": r["target"], "ts": r["ts"], "side": side})
    return out


def test_origin_main_invoke_hold_pooling_fabricates_predictive(monkeypatch, tmp_path):
    """Reproduce #1635 on origin/main's pooled flagged side before the invoke-only fix."""
    rounds_path, corpus, outcomes_path = _hold_pooling_disagreement_fixture(tmp_path)
    monkeypatch.setattr(lh, "triage_offers", _triage_offers_main_line_pooling)
    got = lh.triage_disagreement(
        min_judged=2,
        min_gap=CRIT["role_disagreement_min_gap"],
        window_days=CRIT["role_disagreement_window_days"],
        now=NOW,
        path=rounds_path,
        corpus=corpus,
        outcome=lh.closer_outcome(outcomes_path),
    )
    assert got["state"] == "predictive" and got["met"] is True
    assert got["flagged"]["judged"] == 10 and got["flagged"]["success"] == 7


def test_first_offers_hold_arm_is_not_invoke_flagged(tmp_path):
    """Current `_first_offers` must not pool hold into invoke-flagged (#1635)."""
    rounds_path, corpus, _ = _hold_pooling_disagreement_fixture(tmp_path)
    offers = lh._first_offers(
        since=NOW - CRIT["role_disagreement_window_days"] * DAY,
        path=rounds_path,
        capability=lh.TRIAGE_CAPABILITY,
    )
    hold = [r for r in offers if r["arm"] == "hold"]
    assert len(hold) == 2 and all(not r["flagged"] for r in hold)
    invoke = [r for r in offers if r["arm"] == "invoke"]
    assert len(invoke) == 8 and all(r["flagged"] for r in invoke)


def test_hold_arm_must_not_pool_into_flagged_for_disagreement(tmp_path):
    """Pooling hold (no TRIAGE_BLOCK) into flagged can mark predictive from arm noise alone."""
    rounds_path, corpus, outcomes_path = _hold_pooling_disagreement_fixture(tmp_path)
    got = lh.triage_disagreement(
        min_judged=2,
        min_gap=CRIT["role_disagreement_min_gap"],
        window_days=CRIT["role_disagreement_window_days"],
        now=NOW,
        path=rounds_path,
        corpus=corpus,
        outcome=lh.closer_outcome(outcomes_path),
    )
    # invoke-only flagged rate 7/8 beats unflagged 80%; hold failures must not invent a gap
    assert got["state"] == "not_predictive" and got["met"] is False
    assert got["flagged"]["judged"] == 8 and got["flagged"]["success"] == 7


def test_hold_with_recorded_flagged_verdict_counts_withheld_not_untriaged(tmp_path):
    """Hold arm triage_class=flagged must not read as 'no verdict at the start' (#1635)."""
    ts = NOW - 5 * DAY
    hook = {"hold": ["role-triage"], "triage_class": "flagged"}
    rounds_path = tmp_path / "opener-core" / "rounds.jsonl"
    rounds_path.parent.mkdir(parents=True, exist_ok=True)
    rounds_path.write_text(
        _round(ts, {"action": "start", "target": "o/r#1", "lane_hook": hook}) + "\n"
    )
    corpus = tmp_path / "capability-program" / "triage-shadow.jsonl"
    corpus.parent.mkdir(parents=True, exist_ok=True)
    corpus.write_text(_triage_row(ts - 3600, {"o/r#1": "needs_scope"}) + "\n")
    sides = {
        o["target"]: o["side"]
        for o in lh.triage_offers(since=NOW - 90 * DAY, path=rounds_path, corpus=corpus)
    }
    assert sides == {"o/r#1": "withheld"}
    got = lh.triage_disagreement(
        min_judged=MIN,
        min_gap=CRIT["role_disagreement_min_gap"],
        window_days=CRIT["role_disagreement_window_days"],
        now=NOW,
        path=rounds_path,
        corpus=corpus,
        outcome=lambda target, since: True,
    )
    assert got["state"] == "short"
    assert got["withheld"] == {"starts": 1}
    assert got["untriaged"] == {"starts": 0}
    assert "0 flagged / 0 triaged-unflagged / 0 untriaged / 1 withheld starts" in got["line"]
    assert "no start had" not in got["line"]


# ---- untriaged is not unflagged (2026-12-09) -------------------------------------------------------


def test_untriaged_starts_are_excluded_from_both_rates_and_counted(tmp_path):
    # 10 flagged (5 ok), 10 triaged-unflagged (8 ok), 30 untriaged that all succeed: counting them
    # as unflagged would read 38/40 = 95%; excluded, the unflagged rate stays 8/10 = 80%.
    _write_rounds(tmp_path, 5, 5, 8, 2, untriaged=30)
    got = _measure(tmp_path)
    assert got["unflagged"]["judged"] == 10 and got["unflagged"]["success"] == 8
    assert got["untriaged"] == {"starts": 30}
    assert got["state"] == "predictive"
    assert "10 flagged / 10 triaged-unflagged / 30 untriaged / 0 withheld starts" in got["line"]


def test_untriaged_only_says_so_and_never_fills_the_unflagged_side(tmp_path):
    _write_rounds(tmp_path, 0, 0, 0, 0, untriaged=12)
    got = _measure(tmp_path)
    assert got["state"] == "short"
    assert got["unflagged"]["judged"] == 0 and got["untriaged"]["starts"] == 12
    assert got["line"].startswith(f"unmet: 0 of {MIN} judged flagged starts (unflagged 0 of {MIN})")
    assert "0 flagged / 0 triaged-unflagged / 12 untriaged / 0 withheld starts" in got["line"]
    assert got["line"].endswith("no start had a work_now/defer or flagged verdict yet")


def test_short_with_some_triaged_starts_does_not_claim_untriaged_only(tmp_path):
    _write_rounds(tmp_path, 1, 0, 1, 0, untriaged=3)
    got = _measure(tmp_path)
    assert got["state"] == "short"
    assert "1 flagged / 1 triaged-unflagged / 3 untriaged / 0 withheld starts" in got["line"]
    assert "no start had" not in got["line"]


def test_the_class_is_the_verdict_the_start_saw(tmp_path):
    """A verdict written after the round started, or older than TRIAGE_MAX_AGE_S, is not what the
    start saw; a class the lane recorded wins over the corpus; a flagged verdict that the preparer
    did not see (it reads not_applicable) is not a triaged-unflagged start."""
    start = NOW - 10 * DAY
    round_id = datetime.fromtimestamp(start, timezone.utc).strftime("%Y%m%dT%H%M%SZ")

    def item(target, **extra):
        hook = {"not_applicable": ["role-triage"], **extra}
        return {"action": "start", "target": target, "lane_hook": hook}

    rounds = tmp_path / "rounds.jsonl"
    rounds.write_text(
        json.dumps(
            {
                "round": round_id,
                "ts": _iso(start + 600),  # the round ENDS 10 min after it starts
                "items": [
                    item("o/r#1"),  # verdict written mid-round: after the start
                    item("o/r#2"),  # verdict 8 days before the start: stale
                    item("o/r#3"),  # defer an hour before: triaged-unflagged
                    item("o/r#4", triage_class="none"),  # the lane saw none; corpus says work_now
                    item("o/r#5", triage_class="work_now"),  # recorded, no corpus row
                    item("o/r#6"),  # corpus says needs_scope: the preparer did not flag it
                ],
            }
        )
        + "\n"
    )
    corpus = tmp_path / "triage-shadow.jsonl"
    corpus.write_text(
        "\n".join(
            [
                _triage_row(start + 300, {"o/r#1": "work_now"}),
                _triage_row(start - 8 * DAY, {"o/r#2": "work_now"}),
                _triage_row(start - 3600, {"o/r#3": "defer", "o/r#4": "work_now"}),
                _triage_row(start - 60, {"o/r#6": "needs_scope"}),
            ]
        )
        + "\n"
    )
    sides = {
        o["target"]: o["side"]
        for o in lh.triage_offers(since=NOW - 90 * DAY, path=rounds, corpus=corpus)
    }
    assert sides == {
        "o/r#1": "untriaged",
        "o/r#2": "untriaged",
        "o/r#3": "unflagged",
        "o/r#4": "untriaged",
        "o/r#5": "unflagged",
        "o/r#6": "untriaged",
    }


def test_a_missing_corpus_is_unmeasured_not_all_untriaged(tmp_path):
    _write_rounds(tmp_path, 1, 0, 1, 0)
    (tmp_path / "capability-program" / "triage-shadow.jsonl").unlink()
    got = _measure(tmp_path)
    assert got["state"] == "unmeasured" and got["met"] is None
    assert "triage-shadow.jsonl" in got["line"]


def test_at_decision_returns_the_class_the_preparer_saw(tmp_path, monkeypatch):
    import triage_shadow

    corpus = tmp_path / "triage-shadow.jsonl"
    corpus.write_text(_triage_row(NOW - 3600, {"o/r#1": "defer", "o/r#2": "skip"}) + "\n")
    monkeypatch.setattr(triage_shadow, "corpus_path", lambda: corpus)
    monkeypatch.setattr(lh.time, "time", lambda: float(NOW))

    def advise(*_a, **_k):
        return {
            "experiment_id": "advice:t",
            "capabilities": [{"capability_id": "role-triage", "bound": True}],
        }

    def at(target):
        return lh.at_decision(
            "opener:start",
            target=target,
            repository="o/r",
            text="x",
            advise=advise,
            record=False,
            state={},
        )

    assert at("o/r#1")["triage_class"] == "defer"
    assert at("o/r#2")["triage_class"] == "flagged"
    assert at("o/r#3")["triage_class"] == "none"
    assert lh.triage_class(None) == "none" and lh.triage_class("monitor") == "flagged"


# ---- the gate -------------------------------------------------------------------------------------


def test_the_gate_reads_the_count_while_short(state):
    _write_rounds(state, flagged_ok=2, flagged_bad=1, unflagged_ok=8, unflagged_bad=4)
    gate = capabilities.gate_readiness(_triage_cap(), now=NOW)
    assert gate["ready"] is False
    assert gate["criteria"]["role_disagreement"] is False
    assert gate["unevaluated"] == []
    assert gate["reason"].startswith("unmet: role_disagreement — unmet: 3 of 10 judged")
    assert gate["observed"]["role_disagreement"].startswith("unmet: 3 of 10 judged")
    assert gate["required"]["role_disagreement_min_judged"] == MIN
    verdict = capabilities.unblock(_triage_cap(), liveness="deliberately_gated", now=NOW)
    assert verdict["feed"] is False
    assert verdict["blocker"].startswith("role_disagreement: unmet: 3 of 10 judged")
    assert verdict["action"].startswith("none: the count drains")


def test_the_gate_is_ready_when_flags_predict_worse_outcomes(state):
    _write_rounds(state, flagged_ok=5, flagged_bad=5, unflagged_ok=16, unflagged_bad=4)
    gate = capabilities.gate_readiness(_triage_cap(), now=NOW)
    assert gate["criteria"]["role_disagreement"] is True
    assert gate["ready"] is True, gate
    assert gate["reason"] == "all encoded criteria satisfied"
    assert "flagged 5/10 = 50% vs unflagged 16/20 = 80%" in gate["observed"]["role_disagreement"]


def test_the_gate_names_both_rates_when_flags_do_not_predict(state):
    _write_rounds(state, flagged_ok=9, flagged_bad=1, unflagged_ok=16, unflagged_bad=4)
    gate = capabilities.gate_readiness(_triage_cap(), now=NOW)
    assert gate["ready"] is False and gate["unmet"] == ["role_disagreement"]
    assert "flagged 9/10 = 90% vs unflagged 16/20 = 80%" in gate["reason"]
    verdict = capabilities.unblock(_triage_cap(), liveness="deliberately_gated", now=NOW)
    assert verdict["action"].startswith("measured and unmet")


def test_an_unmeasured_source_keeps_the_gate_unevaluated(state):
    gate = capabilities.gate_readiness(_triage_cap(), now=NOW)  # no logs in the state dir
    assert gate["ready"] is False
    assert "role_disagreement" not in gate["criteria"]
    assert len(gate["unevaluated"]) == 1
    assert gate["unevaluated"][0].startswith("role_disagreement unmeasured: ")


def test_the_thresholds_are_data_the_ledger_row_carries(state):
    """A row's declared bound wins over the code fallback, so check and line read one value."""
    _write_rounds(state, flagged_ok=2, flagged_bad=1, unflagged_ok=2, unflagged_bad=1)
    cap = _triage_cap()
    cap["gate_criteria"]["role_disagreement_min_judged"] = 3
    cap["gate_criteria"]["role_disagreement_min_gap"] = 0.0
    gate = capabilities.gate_readiness(cap, now=NOW)
    assert gate["required"]["role_disagreement_min_judged"] == 3
    assert gate["counted"]["role_disagreement"]["state"] == "not_predictive"
    assert "needs > 0 lower" in gate["reason"]  # equal rates never predict


def test_role_triage_declares_the_countable_criterion_and_its_bounds():
    declared = capabilities.KNOWN_GATES["role-triage"]["gate_criteria"]
    assert declared["requires"] == ["role_disagreement"]
    assert {k: declared[k] for k in CRIT} == CRIT
    assert "gate_criteria" in capabilities.DECLARATION_FIELDS
    spec = capabilities.gate_policy(_triage_cap())
    assert spec["countable"] == ["role_disagreement"] and spec["requires"] == []
    assert spec["unknown_criteria"] == []


def test_live_keepalive_supervisors_role_disagreement_stays_uncountable(state):
    _write_rounds(state, flagged_ok=5, flagged_bad=5, unflagged_ok=16, unflagged_bad=4)
    cap = _triage_cap(
        capability_id="live-keepalive-supervisor",
        gate_criteria={"min_linked_outcomes": 5, "requires": ["role_disagreement"]},
    )
    spec = capabilities.gate_policy(cap)
    assert spec["requires"] == ["role_disagreement"] and spec["countable"] == []
    gate = capabilities.gate_readiness(cap, now=NOW)
    assert gate["ready"] is False
    assert "role_disagreement" not in gate["criteria"]
    assert gate["reason"] == (
        "requires an observation the causal record cannot supply: role_disagreement"
    )
