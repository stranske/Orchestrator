"""A rail whose cadence declares no period is judged against its own rhythm.

The 2026-12-06 full test replayed 90 days of non-trial invocation events: 31 of 45 live rows had no
tolerance this monitor could parse, so none of their silences could ever be a finding. Every
silence on a declared-cadence row was flagged within a week; every one on an undeclared row was
missed (offload, agy-runtime-isolation and completion-event-lineage 9.8d from 2026-10-02,
role-triage 38.2d, testgen-lane 10.8d, ...). These tests pin the three ways a row now gets a
tolerance, and what still gets none:

1. a lane seat's "once per 15-minute tick" / "once per discovery pass" -> 1 day;
2. "cadence step <key>" -> twice the step's `cadence_days` in the registry the tick runs;
3. an explicit period beats a machine-trigger word ("weekly ... + workflow_dispatch");
4. otherwise, a machine-triggered row with >= 3 non-trial invocations in the 30 days before its
   newest one is overdue past max(7d, 3x its median gap), measured from that newest NON-TRIAL
   invocation, so a consult trial cannot hide a rail that stopped;
5. a human trigger gets nothing, ever, and neither does a row with too little history.
"""

from __future__ import annotations

import pytest

import capabilities
import capability_firing_monitor as monitor

NOW = 1_800_000_000
DAY = 86400
HOUR = 3600


def _row(cap_id: str, *, cadence: str, stamps=(), trials=(), **fields) -> dict:
    row = capabilities._blank_capability(cap_id)
    events = [{"type": "invocation", "timestamp": t, "ref": "tick"} for t in stamps]
    events += [
        {"type": "invocation", "timestamp": t, "ref": f"{capabilities.ADVICE_REF_PREFIX}abc"}
        for t in trials
    ]
    events.sort(key=lambda e: e["timestamp"])
    row.update(
        status="wired",
        trigger_cadence=cadence,
        matcher={"kind": "transport", "name": "t"},
        event_history=events,
        last_invocation=max([e["timestamp"] for e in events], default=0) or None,
    )
    row.update(fields)
    return row


@pytest.fixture
def review(tmp_path, monkeypatch):
    monkeypatch.setattr(monitor, "HISTORY", tmp_path / "firing-history.json")
    monkeypatch.delenv("ORCH_CAPABILITY_HEARTBEATS", raising=False)
    ledger = tmp_path / "capabilities.json"

    def run(rows, *, registry=(), now=NOW):
        capabilities.save({row["capability_id"]: row for row in rows}, ledger)
        return monitor.review(now=now, path=ledger, environ={}, registry=registry)

    return run


def _overdue(rep: dict) -> dict[str, dict]:
    return {r["capability_id"]: r for r in rep["overdue"]}


@pytest.mark.parametrize(
    "cadence",
    [
        "Luna controller start_closer_core(), once per 15-minute tick",
        "Luna controller start_sync_core(), once per discovery pass",
    ],
)
def test_lane_seat_cadences_get_a_day(cadence):
    assert monitor.declared_tolerance({"trigger_cadence": cadence}) == (1.0, "declared_cadence")


def test_a_cadence_step_reads_its_period_from_the_registry():
    registry = ({"key": "weekly-step", "cadence_days": 6}, {"key": "tick-step", "cadence_days": 0})
    assert monitor.declared_tolerance(
        {"trigger_cadence": "cadence step weekly-step"}, registry
    ) == (12.0, "cadence_registry_step")
    assert monitor.declared_tolerance({"trigger_cadence": "cadence step tick-step"}, registry) == (
        1.0,
        "cadence_registry_step",
    )
    # A step the registry does not know promises nothing rather than a guessed period.
    assert monitor.declared_tolerance({"trigger_cadence": "cadence step gone"}, registry) is None
    # The live registry carries switch-review at 6 days.
    assert monitor.expected_interval_days({"trigger_cadence": "cadence step switch-review"}) == 12.0


def test_an_explicit_period_beats_a_machine_trigger_word_but_not_a_human_one():
    weekly_cron = "weekly (cron '0 8 * * 1', Mondays 08:00 UTC) + workflow_dispatch"
    assert monitor.expected_interval_days({"trigger_cadence": weekly_cron}) == 10.0
    assert (
        monitor.expected_interval_days({"trigger_cadence": "supervised CLI, nominally weekly"})
        is None
    )
    assert monitor.expected_interval_days({"trigger_cadence": "per dispatch classified x"}) is None


def test_a_rail_that_stopped_is_overdue_against_its_own_rhythm(review):
    # Hourly for ten days, then nothing for eight: past max(7d, 3 x 1h).
    stamps = [NOW - 18 * DAY + i * HOUR for i in range(240)]
    # A consult trial yesterday moves last_invocation; it must not hide the stop.
    row = _row(
        "dispatch-rail", cadence="every dispatcher.offload call", stamps=stamps, trials=[NOW - DAY]
    )
    rep = review([row])
    found = _overdue(rep)
    assert "dispatch-rail" in found, rep["overdue"]
    entry = found["dispatch-rail"]
    assert entry["tolerance_source"] == "observed_rhythm"
    assert entry["tolerance_days"] == 7.0
    assert entry["silent_days"] == pytest.approx(8.0, abs=0.1)
    text = monitor.format_report(rep)
    assert "from its own observed rhythm" in text, text


def test_a_rail_inside_its_rhythm_is_not_overdue(review):
    stamps = [NOW - 10 * DAY + i * HOUR for i in range(240)]  # last firing ~0 days ago
    rep = review([_row("busy-rail", cadence="every dispatch", stamps=stamps)])
    assert "busy-rail" not in _overdue(rep)
    row = {r["capability_id"]: r for r in rep["rows"]}["busy-rail"]
    assert row["tolerance_source"] == "observed_rhythm"


def test_human_triggers_and_thin_history_get_no_rhythm(review):
    regular = [NOW - 40 * DAY + i * DAY for i in range(20)]  # daily, stopped 21 days ago
    human = _row("hand-run", cadence="supervised CLI", stamps=regular)
    thin = _row("thin", cadence="per route decision", stamps=[NOW - 30 * DAY, NOW - 29 * DAY])
    rep = review([human, thin])
    assert _overdue(rep) == {}, rep["overdue"]
    rows = {r["capability_id"]: r for r in rep["rows"]}
    assert rows["hand-run"]["tolerance_source"] is None
    assert rows["thin"]["tolerance_source"] is None


def test_the_population_declares_the_widened_rule():
    declared = monitor.finding_population()
    assert declared["tolerance_sources"] == [
        "declared_cadence",
        "cadence_registry_step",
        "observed_rhythm",
        "declared_widened_to_rhythm",
    ]
    assert declared["observed_rhythm"]["floor_days"] == monitor.RHYTHM_FLOOR_DAYS
