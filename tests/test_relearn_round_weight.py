"""Local-loop rounds of one agent on one target weigh at most 1.0 observation (#1974).

A local loop launches one run per round on the same PR, and every round inherits that PR's
merged/durable verdict. Weighting local-loop outcome rows reciprocally per `(agent, target)` via
`research_subjects.reciprocal_evidence_weights` ensures 12 durable rounds on one PR produce the
same posterior as 1 row while preserving every row in the Brain and printing both the raw row
count and effective count in `route_weights.rationale`.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import feedback

NOW = 1_800_000_000  # well after feedback.DURABILITY_DETECTION_SINCE (2026-08-29)


def _cell(version: int, task_type: str, agent: str) -> dict:
    with feedback._conn() as c:
        row = c.execute(
            "SELECT prior, posterior, n_obs, score, rationale "
            "FROM route_weights WHERE version=? AND task_type=? AND agent=?",
            (version, task_type, agent),
        ).fetchone()
    assert row is not None, f"missing route_weights row for ({version}, {task_type}, {agent})"
    return {
        "prior": float(row[0]),
        "posterior": float(row[1]),
        "n_obs": int(row[2]),
        "score": float(row[3]),
        "rationale": str(row[4]),
    }


def _record_local_round(
    run_id: str,
    target: str,
    agent: str,
    *,
    task_type: str = "implement",
    mode: str = "local",
    ts: int = NOW,
    durability: str = "durable",
    adjudicated_verdict: str = "PASS",
    merged: bool = True,
    failure_class: str | None = None,
    model: str | None = None,
    round_num: int = 1,
) -> None:
    feedback.record_run(
        run_id,
        target,
        task_type,
        agent,
        mode=mode,
        ts=ts,
        model=model,
        rationale=f"local-loop round {round_num}/12: ci red",
    )
    feedback.record_outcome(
        run_id,
        adjudicated_verdict=adjudicated_verdict,
        merged=merged,
        durability=durability,
        failure_class=failure_class,
    )
    with feedback._conn() as c:
        c.execute(
            "UPDATE outcomes SET durability_checked_ts=? WHERE run_id=?",
            (ts, run_id),
        )


def test_twelve_rounds_on_one_pr_weigh_as_one_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """12 durable local-loop rows for one target and agent give the same posterior as 1 row."""
    monkeypatch.setattr(feedback.time, "time", lambda: NOW)
    monkeypatch.delenv("ORCH_RELEARN_HALF_LIFE_DAYS", raising=False)
    priors = {"implement": {"codex": 0.5}}

    # Baseline Brain: 1 durable local-loop row on o/r#42.
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "single.db")
    _record_local_round("o__r_42-codex-1", "o/r#42", "codex", ts=NOW, round_num=1)
    single_ver = feedback.relearn_quality(priors)
    single_cell = _cell(single_ver, "implement", "codex")

    # Multi-round Brain: 12 durable local-loop rows for the same target and agent.
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "twelve.db")
    for idx in range(1, 13):
        _record_local_round(
            f"o__r_42-codex-{idx}",
            "o/r#42",
            "codex",
            ts=NOW - (12 - idx) * 60,  # same day, sequential rounds
            round_num=idx,
        )
    twelve_ver = feedback.relearn_quality(priors)
    twelve_cell = _cell(twelve_ver, "implement", "codex")

    # Exact posterior match: 12 durable rounds weigh as 1 observation.
    assert twelve_cell["posterior"] == pytest.approx(single_cell["posterior"], abs=1e-12)
    assert twelve_cell["n_obs"] == 1
    assert single_cell["n_obs"] == 1

    # Rationale prints both the raw row count and effective count per cell.
    assert "raw_run_n=12" in twelve_cell["rationale"]
    assert "independent_subject_n=1.0" in twelve_cell["rationale"]
    assert "eff_n=1.0" in twelve_cell["rationale"]
    assert "local_loop_rows=12" in twelve_cell["rationale"]
    assert "local_loop_eff_n=1.0" in twelve_cell["rationale"]

    # Non-goal: rows are never dropped from the Brain.
    with feedback._conn() as c:
        row_count = c.execute("SELECT COUNT(*) FROM runs WHERE target='o/r#42'").fetchone()[0]
    assert row_count == 12


def test_multiple_targets_and_agents_weigh_independently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distinct targets and distinct agents each contribute their own 1.0 observation."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "multi.db")
    monkeypatch.setattr(feedback.time, "time", lambda: NOW)
    monkeypatch.delenv("ORCH_RELEARN_HALF_LIFE_DAYS", raising=False)

    # codex: 12 rounds on o/r#1 (including mixed case) + 4 rounds on o/r#2 => 16 rows, 2.0 eff.
    for idx in range(1, 13):
        target = "O/R#1" if idx % 2 == 0 else "o/r#1"
        _record_local_round(f"c1-{idx}", target, "codex", round_num=idx)
    for idx in range(1, 5):
        _record_local_round(f"c2-{idx}", "o/r#2", "codex", round_num=idx)

    # claude: 3 rounds on o/r#1 (same PR, different agent) => 3 rows, 1.0 eff.
    for idx in range(1, 4):
        _record_local_round(f"cl1-{idx}", "o/r#1", "claude", round_num=idx)

    ver = feedback.relearn_quality({"implement": {"codex": 0.5, "claude": 0.5}})
    codex = _cell(ver, "implement", "codex")
    claude = _cell(ver, "implement", "claude")

    expected_two = (feedback.PRIOR_STRENGTH * 0.5 + 2.0) / (feedback.PRIOR_STRENGTH + 2.0)
    expected_one = (feedback.PRIOR_STRENGTH * 0.5 + 1.0) / (feedback.PRIOR_STRENGTH + 1.0)
    assert codex["posterior"] == pytest.approx(expected_two, abs=1e-12)
    assert codex["n_obs"] == 2
    assert "raw_run_n=16" in codex["rationale"]
    assert "eff_n=2.0" in codex["rationale"]
    assert "local_loop_rows=16" in codex["rationale"]
    assert "local_loop_eff_n=2.0" in codex["rationale"]

    assert claude["posterior"] == pytest.approx(expected_one, abs=1e-12)
    assert claude["n_obs"] == 1
    assert "raw_run_n=3" in claude["rationale"]
    assert "eff_n=1.0" in claude["rationale"]
    assert "local_loop_rows=3" in claude["rationale"]
    assert "local_loop_eff_n=1.0" in claude["rationale"]


def test_excluded_rounds_do_not_dilute_productive_round(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unproductive or infra-excluded rounds on the same PR must not dilute the productive round."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "excluded.db")
    monkeypatch.setattr(feedback.time, "time", lambda: NOW)
    monkeypatch.delenv("ORCH_RELEARN_HALF_LIFE_DAYS", raising=False)

    _record_local_round(
        "r-unprod",
        "o/r#99",
        "codex",
        durability="abandoned",
        adjudicated_verdict="",
        merged=False,
        failure_class=feedback.UNPRODUCTIVE_LOCAL_ROUND,
        round_num=1,
    )
    _record_local_round(
        "r-infra",
        "o/r#99",
        "codex",
        durability="abandoned",
        adjudicated_verdict="FAIL",
        merged=False,
        failure_class="transient_infra",
        round_num=2,
    )
    _record_local_round("r-prod", "o/r#99", "codex", durability="durable", round_num=3)

    ver = feedback.relearn_quality({"implement": {"codex": 0.5}})
    cell = _cell(ver, "implement", "codex")
    expected_one = (feedback.PRIOR_STRENGTH * 0.5 + 1.0) / (feedback.PRIOR_STRENGTH + 1.0)
    assert cell["posterior"] == pytest.approx(expected_one, abs=1e-12)
    assert cell["n_obs"] == 1
    assert "raw_run_n=1" in cell["rationale"]
    assert "eff_n=1.0" in cell["rationale"]
    assert "local_loop_rows=1" in cell["rationale"]
    assert "local_loop_eff_n=1.0" in cell["rationale"]


def test_experiment_and_eval_scoring_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-goal: experiment and cross-evaluation scoring is unaffected by local-loop weighting."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "eval.db")
    monkeypatch.setattr(feedback.time, "time", lambda: NOW)
    monkeypatch.delenv("ORCH_RELEARN_HALF_LIFE_DAYS", raising=False)

    for idx in range(3):
        feedback.record_run(
            f"exp-{idx}",
            "o/r#55",
            "implement",
            "codex",
            mode="local",
            experiment_id=f"EXP-{idx}",
            ts=NOW,
        )
        feedback.record_evaluation(f"EXP-{idx}", "codex", f"judge-{idx}", 8.0)

    ver = feedback.relearn_quality({"implement": {"codex": 0.5}})
    cell = _cell(ver, "implement", "codex")
    expected = (feedback.PRIOR_STRENGTH * 0.5 + 3 * 0.8) / (feedback.PRIOR_STRENGTH + 3.0)
    assert cell["posterior"] == pytest.approx(expected, abs=1e-12)
    assert cell["n_obs"] == 3
    assert "raw_run_n=3" in cell["rationale"]
    assert "local_loop_rows=0" in cell["rationale"]
    assert "local_loop_eff_n=0.0" in cell["rationale"]


def test_local_loop_weights_compose_with_supersession_and_recency_decay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With supersession and recency decay, local-loop rounds on one target sum to <= 1.0."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "decay.db")
    monkeypatch.setattr(feedback.time, "time", lambda: NOW)
    monkeypatch.setenv("ORCH_RELEARN_HALF_LIFE_DAYS", "30")

    # 6 rounds 30 days ago (decay 0.5) + 6 rounds today (decay 1.0) on one PR:
    # sum of weights = 6*(1/12)*0.5 + 6*(1/12)*1.0 = 0.75 <= 1.0.
    for idx in range(1, 7):
        _record_local_round(
            f"old-{idx}", "o/r#77", "codex", ts=NOW - 30 * 86400, mode="full", round_num=idx
        )
    for idx in range(7, 13):
        _record_local_round(f"new-{idx}", "o/r#77", "codex", ts=NOW, mode="local", round_num=idx)

    ver = feedback.relearn_quality({"implement": {"codex": 0.5}})
    cell = _cell(ver, "implement", "codex")
    expected = (feedback.PRIOR_STRENGTH * 0.5 + 0.75) / (feedback.PRIOR_STRENGTH + 0.75)
    assert cell["posterior"] == pytest.approx(expected, abs=1e-12)
    assert cell["n_obs"] == 1
    assert "raw_run_n=12" in cell["rationale"]
    assert "independent_subject_n=1.0" in cell["rationale"]
    assert "eff_n=0.8" in cell["rationale"]
    assert "local_loop_rows=12" in cell["rationale"]
    assert "local_loop_eff_n=0.8" in cell["rationale"]
