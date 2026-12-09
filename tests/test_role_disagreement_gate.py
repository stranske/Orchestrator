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


def _start(target: str, flagged: bool | None, action: str = "start") -> dict:
    hook: dict = {"not_applicable": ["repo-playbook"]}
    if flagged is True:
        hook["hold" if target.endswith("7") else "invoke"] = ["role-triage"]
    elif flagged is False:
        hook["not_applicable"].append("role-triage")
    return {"action": action, "target": target, "lane_hook": hook}


def _write_rounds(tmp_path, flagged_ok, flagged_bad, unflagged_ok, unflagged_bad, age_days=5):
    """Rounds with judged starts (older than JUDGE_AFTER_HOURS) and a closer outcome log."""
    rounds, outcomes = [], []
    ts = NOW - age_days * DAY
    n = 0
    for flagged, ok, count in (
        (True, True, flagged_ok),
        (True, False, flagged_bad),
        (False, True, unflagged_ok),
        (False, False, unflagged_bad),
    ):
        for _ in range(count):
            n += 1
            target = f"o/r#{n}"
            rounds.append(_round(ts, _start(target, flagged)))
            outcomes.append(
                json.dumps(
                    {"issue": target, "disposition": "met" if ok else "followup", "ts": ts + 3600}
                )
            )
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
    offers = lh.triage_offers(since=NOW - 90 * DAY, path=rounds_path)
    assert [(o["target"], o["flagged"]) for o in offers] == [
        ("o/r#1", True),
        ("o/r#2", False),
        ("o/r#5", True),
    ]
    got = lh.triage_disagreement(
        min_judged=MIN,
        min_gap=0.1,
        window_days=90,
        now=NOW,
        path=rounds_path,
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
