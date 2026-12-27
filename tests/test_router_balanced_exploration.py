"""`ORCH_EXPLORATION_MODE=balanced`: each exploration draw takes ONE arm (owner decision 2026-12-08).

The lanes' router explored under one mode at a time, so `exploration_review` (30 outcome-bearing
exploration runs per mode) could fill at most one arm. Under `balanced` every draw asks
`exploration_collection.choose_mode` for the arm, with each arm's distance to the leading arm in
recorded exploration runs as its deficit, and records the arm it used. `balanced` itself is a
policy, never a mode a run can have.
"""

from __future__ import annotations

import random

import exploration_review
import feedback
import router


def _neutral():
    return exploration_review._neutral_capacity()


def _evidence(eps: int, th: int) -> dict:
    rows = []
    if eps:
        rows.append({"mode": "epsilon-greedy", "runs": eps, "outcome_runs": 0})
    if th:
        rows.append({"mode": "thompson-hybrid", "runs": th, "outcome_runs": 0})
    return {"mode_counts": rows}


def _pick(seed: int, *, mode: str | None = "balanced", rate: float = 1.0):
    return router.select_agent(
        "implement",
        _neutral(),
        exploration_rate=rate,
        exploration_mode=mode,
        rng=random.Random(seed),
        simulate=True,
    )


def test_a_balanced_draw_takes_the_arm_that_is_behind(monkeypatch):
    monkeypatch.setattr(
        exploration_review, "_recorded_exploration_evidence", lambda: _evidence(3, 1)
    )
    pick = _pick(7)
    assert pick["exploration"] is True, pick
    assert pick["exploration_mode"] == "thompson-hybrid", pick
    monkeypatch.setattr(
        exploration_review, "_recorded_exploration_evidence", lambda: _evidence(1, 3)
    )
    pick = _pick(7)
    assert pick["exploration_mode"] == "epsilon-greedy", pick


def test_the_recorded_mode_is_the_arm_used_never_balanced(monkeypatch):
    monkeypatch.setattr(
        exploration_review, "_recorded_exploration_evidence", lambda: _evidence(1, 0)
    )
    monkeypatch.setenv("ORCH_EXPLORATION_MODE", "balanced")
    pick = _pick(3, mode=None)
    record = router.route_decision_record(pick)
    assert record["exploration"] is True
    assert record["exploration_mode"] == pick["exploration_mode"] == "thompson-hybrid", record


def test_balanced_draws_alternate_and_both_arms_accrue(monkeypatch):
    counts = {"epsilon-greedy": 0, "thompson-hybrid": 0}
    monkeypatch.setattr(
        exploration_review,
        "_recorded_exploration_evidence",
        lambda: _evidence(counts["epsilon-greedy"], counts["thompson-hybrid"]),
    )
    for seed in range(12):
        pick = _pick(seed)
        assert pick["exploration"] is True, pick
        counts[pick["exploration_mode"]] += 1
        assert abs(counts["epsilon-greedy"] - counts["thompson-hybrid"]) <= 1, counts
    assert counts == {"epsilon-greedy": 6, "thompson-hybrid": 6}, counts


def test_parity_falls_to_the_choosers_week_parity():
    week = 7 * 86400
    even, odd = 2 * week + 5, 3 * week + 5
    original = exploration_review._recorded_exploration_evidence
    try:
        exploration_review._recorded_exploration_evidence = lambda: _evidence(2, 2)
        assert router._balanced_draw_mode(now=even) == "epsilon-greedy"
        assert router._balanced_draw_mode(now=odd) == "thompson-hybrid"
    finally:
        exploration_review._recorded_exploration_evidence = original


def test_an_unreadable_brain_still_alternates_by_week_and_says_why(capsys, monkeypatch):
    def boom():
        raise RuntimeError("brain locked")

    monkeypatch.setattr(router, "_WARNED_EXPLORATION_MODES", set())
    monkeypatch.setattr(exploration_review, "_recorded_exploration_evidence", boom)
    week = 7 * 86400
    assert router._balanced_draw_mode(now=4 * week) == "epsilon-greedy"
    assert router._balanced_draw_mode(now=5 * week) == "thompson-hybrid"
    err = capsys.readouterr().err
    assert err.count("balanced exploration used week parity") == 1, err
    assert "RuntimeError: brain locked" in err, err


def test_a_reported_brain_error_is_named_and_parity_still_decides(capsys, monkeypatch):
    monkeypatch.setattr(router, "_WARNED_EXPLORATION_MODES", set())
    monkeypatch.setattr(
        exploration_review,
        "_recorded_exploration_evidence",
        lambda: {"mode_counts": [], "evidence_error": "OperationalError: database is locked"},
    )
    week = 7 * 86400
    assert router._balanced_draw_mode(now=6 * week) == "epsilon-greedy"
    assert router._balanced_draw_mode(now=7 * week) == "thompson-hybrid"
    err = capsys.readouterr().err
    assert err.count("Brain read failed (OperationalError: database is locked)") == 1, err


def test_exploitation_picks_are_unchanged_by_balanced(monkeypatch):
    monkeypatch.setattr(
        exploration_review, "_recorded_exploration_evidence", lambda: _evidence(0, 0)
    )
    unexplored = 0
    for seed in range(40):
        balanced = _pick(seed, rate=0.3)
        epsilon = _pick(seed, mode="epsilon-greedy", rate=0.3)
        assert balanced["exploration"] is epsilon["exploration"], seed
        if not balanced["exploration"]:
            unexplored += 1
            assert balanced["agent"] == epsilon["agent"], seed
            assert balanced["exploration_mode"] == epsilon["exploration_mode"] == "", seed
    assert unexplored > 0, "the seed range must include exploitation picks"
    pinned = _pick(1, rate=0.0)
    assert pinned["exploration"] is False and pinned["exploration_mode"] == ""


def test_an_unknown_mode_keeps_epsilon_greedy_and_warns_once(capsys, monkeypatch):
    monkeypatch.setattr(router, "_WARNED_EXPLORATION_MODES", set())
    assert router._exploration_mode("balanced-ish") == "epsilon-greedy"
    assert router._exploration_mode("balanced-ish") == "epsilon-greedy"
    err = capsys.readouterr().err
    assert err.count("unknown exploration mode 'balanced-ish'") == 1, err
    pick = _pick(7, mode="balanced-ish")
    assert pick["exploration_mode"] == "epsilon-greedy", pick
    assert router._exploration_mode("balanced") == "balanced"


def test_exploration_review_counts_balanced_runs_by_concrete_arm(tmp_path, monkeypatch):
    """End to end: balanced picks recorded as lane starts land in the gate under their arm."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    for index in range(6):
        pick = _pick(index)
        decision = router.route_decision_record(pick)
        run_id = f"lane-{index}"
        feedback.record_run(
            run_id,
            f"o/r#{index}",
            "implement",
            pick["agent"],
            routing_metadata={"source": "caller_pinned", "route_decision": decision},
        )
        feedback.record_outcome(
            run_id, adjudicated_verdict="PASS", merged=True, durability="durable"
        )
    evidence = exploration_review._recorded_exploration_evidence()
    runs = {row["mode"]: row["runs"] for row in evidence["mode_counts"]}
    assert runs == {"epsilon-greedy": 3, "thompson-hybrid": 3}, runs


def test_the_thompson_check_reads_the_mode_the_tick_exports(monkeypatch):
    """A bare shell carries no ORCH_EXPLORATION_MODE; the tick exports `balanced`."""
    import capability_recurrence_check as recurrence

    monkeypatch.delenv("ORCH_EXPLORATION_MODE", raising=False)
    monkeypatch.setattr(recurrence, "as_the_tick_sees_it", lambda flag: ("balanced", "tick"))
    monkeypatch.setattr(exploration_review, "build_report", lambda: {"recommendation": "x"})
    out = recurrence._check_thompson()
    assert out["fires"] is True, out
    assert out["detail"]["mode"] == "balanced" and out["detail"]["value_source"] == "tick", out
    monkeypatch.setattr(
        recurrence, "as_the_tick_sees_it", lambda flag: (None, "tick-unresolved:timeout")
    )
    out = recurrence._check_thompson()
    assert out["fires"] is False, out
    assert out["detail"]["value_source"] == "tick-unresolved:timeout", out


def test_the_tick_defaults_to_epsilon_greedy_and_the_thompson_row_is_retired(tmp_path):
    """Owner decision 2026-12-22: the offline replay did not clear its bar. The policy and the row
    change together: a retired row whose policy still ran would read `retired_but_invoked`."""
    import capabilities
    import paths

    tick = (paths.REPO_ROOT / "orchestrate.sh").read_text()
    assert tick.count('ORCH_EXPLORATION_MODE="${ORCH_EXPLORATION_MODE:-epsilon-greedy}"') == 1
    ledger = tmp_path / "capabilities.json"
    name = "thompson-hybrid-routing"
    capabilities.register(name, {"status": "shadow"}, ledger)
    capabilities.sweep(ledger, now=1_798_000_000)
    assert capabilities.load_declared(ledger)[name]["status"] == "retired"


def test_the_recurrence_report_says_the_picker_is_retired_until_the_entry_is_removed(monkeypatch):
    """Under `balanced` the live check fires, so an unwrapped row would read as a pending switch."""
    import capabilities
    import capability_recurrence_check as recurrence

    name = "thompson-hybrid-routing"
    recurrence.tick_env()
    monkeypatch.setattr(recurrence, "_TICK_ENV", None)
    monkeypatch.setattr(recurrence, "_TICK_ENV_DIAG", None)
    monkeypatch.setenv("ORCH_EXPLORATION_MODE", "balanced")
    check = next(f["check"] for f in recurrence.PREDICATE_FIXTURES if f["capability"] == name)
    decided = check()
    assert decided["fires"] is False
    assert decided["detail"]["evidence_ref"].startswith("owner-decision:2026-12-22")
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, name)
    assert check()["fires"] is True


def test_the_ticks_default_mode_is_the_switch_held_off_never_an_idle_question(
    tmp_path, monkeypatch
):
    import re

    import capabilities
    import paths
    import switch_review

    flag, name = "ORCH_EXPLORATION_MODE", "thompson-hybrid-routing"
    tick = (paths.REPO_ROOT / "orchestrate.sh").read_text()
    default = re.search(flag + r":-([a-z-]+)", tick).group(1)

    def rows(value, status):
        ledger = tmp_path / f"{value}-{status}.json"
        capabilities.save(
            {name: {**capabilities._blank_capability(name), "status": status}}, ledger
        )
        states = switch_review.switch_states(now=1_798_000_000, env={flag: value}, path=ledger)
        return {k: [r for r in states[k] if r["flag"] == flag] for k in ("held_off", "on_but_idle")}

    # Retired and on the default: nothing to ask.
    assert rows(default, "retired") == {"held_off": [], "on_but_idle": []}
    # Restored (the entry removed) and on the default: held off.
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, name)
    assert [r["state"] for r in rows(default, "generated")["held_off"]] == ["off"]
    # The modes that do run it still read as on.
    for mode in ("balanced", "thompson-hybrid"):
        assert [r["state"] for r in rows(mode, "generated")["on_but_idle"]] == ["on"], mode
