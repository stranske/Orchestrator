import json
import os
from dataclasses import asdict
from pathlib import Path

import pytest

import capacity
import pacing
import pacing_usage

NOW = 1_800_000_000.0


def _snapshot(ts, pool, **pacing_fields):
    if "period_end" in pacing_fields and "period_start" not in pacing_fields:
        pacing_fields = dict(pacing_fields)
        pacing_fields["period_start"] = pacing_fields["period_end"] - pacing.PERIOD_SECONDS
    return {"event": "pacing_snapshot", "ts": ts, "agents": {pool: {"pacing": pacing_fields}}}


def _write(handoff, rows):
    handoff.mkdir(parents=True, exist_ok=True)
    (handoff / "capacity-ledger.ndjson").write_text("\n".join(json.dumps(r) for r in rows) + "\n")


def test_final_usage_accepts_snapshot_one_hour_before_completed_t1():
    """#1045: pass 1 must accept the last hourly snapshot up to one tick before period_end."""
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    end = NOW - 60
    snap_ts = end - pacing.SNAPSHOT_TICK_SECONDS
    in_band = (lo + hi) / 2
    snapshots = [
        _snapshot(
            snap_ts,
            "codex",
            period_end=end,
            used_fraction=in_band,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    result = pacing_usage.final_usage(snapshots, "codex", NOW)
    assert result is not None, "hourly snapshot one tick before T1 must be measured"
    assert result["passed"] is True


def test_final_usage_rejects_snapshot_older_than_t1_max_age():
    """Deliberate break: a snapshot more than one hourly tick before T1 stays unmeasured."""
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    end = NOW - 60
    too_old = end - pacing.SNAPSHOT_STALE_AFTER_SECONDS - 1
    in_band = (lo + hi) / 2
    snapshots = [
        _snapshot(
            too_old,
            "codex",
            period_end=end,
            used_fraction=in_band,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    assert pacing_usage.final_usage(snapshots, "codex", NOW) is None


def test_final_usage_reads_an_exhausted_pool_from_an_earlier_in_period_snapshot():
    """u cannot fall inside a period and is capped at 1.0: an exhausted reading fixes u(T1).

    2026-12-10: codex sat at 1.0 from 19h before T1, its last two polls were stale, and pass 1
    read the period as unmeasured. Below the cap the same old reading stays unmeasured.
    """
    reserve = 0.075
    end = NOW - 60
    too_old = end - pacing.SNAPSHOT_STALE_AFTER_SECONDS - 3600
    rows = [
        _snapshot(
            too_old,
            "codex",
            period_end=end,
            used_fraction=1.0,
            effective_reserve=reserve,
            stale=False,
        ),
        _snapshot(
            end - 600,
            "codex",
            period_end=end,
            used_fraction=1.0,
            effective_reserve=reserve,
            stale=True,
        ),
    ]
    result = pacing_usage.final_usage(rows, "codex", NOW)
    assert result is not None and result["u"] == 1.0
    assert result["observation_ts"] == too_old
    lo, hi = pacing.pass_bounds(reserve)
    assert result["passed"] is (lo <= 1.0 <= hi)
    rows[0]["agents"]["codex"]["pacing"]["used_fraction"] = 0.99
    assert pacing_usage.final_usage(rows, "codex", NOW) is None


def test_final_usage_accepts_snapshot_at_t1_max_age_boundary():
    """Pass 1 accepts the oldest snapshot still within t1_max_age (hourly cadence ceiling)."""
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    end = NOW - 60
    t1_max_age = max(pacing.usage_max_age("codex"), pacing.SNAPSHOT_STALE_AFTER_SECONDS)
    snap_ts = end - t1_max_age
    in_band = (lo + hi) / 2
    snapshots = [
        _snapshot(
            snap_ts,
            "codex",
            period_end=end,
            used_fraction=in_band,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    result = pacing_usage.final_usage(snapshots, "codex", NOW)
    assert result is not None and result["passed"] is True


def test_final_usage_picks_freshest_eligible_row_for_same_t1():
    """When two pre-T1 rows qualify for the same completed period, the latest snapshot wins."""
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    end = NOW - 60
    older_ts = end - pacing.SNAPSHOT_TICK_SECONDS
    newer_ts = end - 30
    u_older = lo + 0.01
    u_newer = hi - 0.01
    snapshots = [
        _snapshot(
            older_ts,
            "codex",
            period_end=end,
            used_fraction=u_older,
            effective_reserve=reserve,
            stale=False,
        ),
        _snapshot(
            newer_ts,
            "codex",
            period_end=end,
            used_fraction=u_newer,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    result = pacing_usage.final_usage(snapshots, "codex", NOW)
    assert result is not None
    assert result["u"] == u_newer
    assert result["observation_ts"] == newer_ts


def test_final_usage_unmeasured_when_latest_period_lacks_eligible_data():
    """A newer completed period without a valid pre-T1 row stays unmeasured; older periods are not reused."""
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    in_band = (lo + hi) / 2
    old_end = NOW - 8 * pacing.PERIOD_SECONDS
    new_end = NOW - 60
    t1_max_age = max(pacing.usage_max_age("codex"), pacing.SNAPSHOT_STALE_AFTER_SECONDS)
    too_old_for_new = new_end - t1_max_age - 1
    snapshots = [
        _snapshot(
            old_end - 30,
            "codex",
            period_end=old_end,
            used_fraction=in_band,
            effective_reserve=reserve,
            stale=False,
        ),
        _snapshot(
            too_old_for_new,
            "codex",
            period_end=new_end,
            used_fraction=in_band,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    assert pacing_usage.final_usage(snapshots, "codex", NOW) is None


def test_final_usage_ignores_fresher_next_period_row_rollover():
    """Rollover: a fresher next-period row near T1 must not override the same-period reading.

    Selected period ends at NOW-60 with band [0.75, 0.90] (reserve 0.15). The same-period
    row reads 0.50 (out of band); the fresher next-period row reads 0.80 (in band) and would
    falsely pass if period identity were ignored.
    """
    reserve = 0.15
    end = NOW - 60
    start = end - pacing.PERIOD_SECONDS
    same_ts = end - 1800
    next_ts = end - 30
    snapshots = [
        _snapshot(
            same_ts,
            "codex",
            period_start=start,
            period_end=end,
            used_fraction=0.50,
            effective_reserve=reserve,
            stale=False,
        ),
        _snapshot(
            next_ts,
            "codex",
            period_start=end,
            period_end=end + pacing.PERIOD_SECONDS,
            used_fraction=0.80,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    result = pacing_usage.final_usage(snapshots, "codex", NOW)
    assert result is not None
    assert result["u"] == 0.50
    assert (result["lo"], result["hi"]) == (0.75, 0.90)
    assert result["passed"] is False
    assert result["observation_ts"] == same_ts
    assert result["period_end"] == end


def test_final_usage_unmeasured_when_only_next_period_row_near_t1():
    """Rollover absence: only a fresher next-period row near T1 is unmeasured, never a false pass.

    The completed period is defined by a too-old same-period row (outside the freshness
    allowance); the only fresh row belongs to the next period and reads 0.80 (in band).
    """
    reserve = 0.15
    end = NOW - 60
    start = end - pacing.PERIOD_SECONDS
    t1_max_age = max(pacing.usage_max_age("codex"), pacing.SNAPSHOT_STALE_AFTER_SECONDS)
    snapshots = [
        _snapshot(
            end - t1_max_age - 1,
            "codex",
            period_start=start,
            period_end=end,
            used_fraction=0.80,
            effective_reserve=reserve,
            stale=False,
        ),
        _snapshot(
            end - 30,
            "codex",
            period_start=end,
            period_end=end + pacing.PERIOD_SECONDS,
            used_fraction=0.80,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    assert pacing_usage.final_usage(snapshots, "codex", NOW) is None


def test_final_usage_tolerates_codex_one_second_boundary_jitter():
    """#1045: Codex app-server/rollout period boundaries jitter by ±1s within one week."""
    reserve = 0.075
    lo, hi = pacing.pass_bounds(reserve)
    in_band = (lo + hi) / 2
    end = NOW - 60
    start = end - pacing.PERIOD_SECONDS
    snapshots = [
        _snapshot(
            end - 86400,
            "codex",
            period_start=start + 1,
            period_end=end + 1,
            used_fraction=0.40,
            effective_reserve=reserve,
            stale=False,
        ),
        _snapshot(
            end - 53,
            "codex",
            period_start=start,
            period_end=end,
            used_fraction=in_band,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    result = pacing_usage.final_usage(snapshots, "codex", NOW)
    assert result is not None
    assert result["u"] == in_band
    assert result["passed"] is True
    assert result["observation_ts"] == end - 53
    assert result["period_end"] == end


def test_final_usage_tolerates_claude_minute_boundary_jitter():
    """#1045: Claude poll/fallback boundaries jitter by 60s (04:59 vs 05:00 UTC) within one week."""
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    in_band = (lo + hi) / 2
    end = NOW - 120
    start = end - pacing.PERIOD_SECONDS
    snapshots = [
        _snapshot(
            end - 20000,
            "claude",
            period_start=start + 60,
            period_end=end + 60,
            used_fraction=0.50,
            effective_reserve=reserve,
            stale=False,
        ),
        _snapshot(
            end - 1127,
            "claude",
            period_start=start,
            period_end=end,
            used_fraction=in_band,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    result = pacing_usage.final_usage(snapshots, "claude", NOW)
    assert result is not None
    assert result["u"] == in_band
    assert result["passed"] is True
    assert result["observation_ts"] == end - 1127
    assert result["period_end"] == end


def test_final_usage_rejects_period_shift_beyond_jitter_tolerance():
    """Deliberate break: a completed period shifted beyond PERIOD_BOUNDARY_JITTER_SECONDS is not matched."""
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    in_band = (lo + hi) / 2
    shift = pacing_usage.PERIOD_BOUNDARY_JITTER_SECONDS + 1
    end = NOW - shift - 60
    start = end - pacing.PERIOD_SECONDS
    t1_max_age = max(pacing.usage_max_age("codex"), pacing.SNAPSHOT_STALE_AFTER_SECONDS)
    snapshots = [
        _snapshot(
            end - 30,
            "codex",
            period_start=start,
            period_end=end,
            used_fraction=in_band,
            effective_reserve=reserve,
            stale=False,
        ),
        _snapshot(
            end + shift - t1_max_age - 1,
            "codex",
            period_start=start + shift,
            period_end=end + shift,
            used_fraction=0.40,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    assert pacing_usage.final_usage(snapshots, "codex", NOW) is None


def test_usage_in_band_is_the_share_of_measured_pools(tmp_path):
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    end = NOW - 60
    rows = [
        _snapshot(
            end - 30,
            "claude",
            period_end=end,
            used_fraction=(lo + hi) / 2,
            effective_reserve=reserve,
            stale=False,
        ),
        _snapshot(
            end - 30,
            "codex",
            period_end=end,
            used_fraction=0.99,
            effective_reserve=reserve,
            stale=False,
        ),
    ]
    _write(tmp_path, rows)
    usage = pacing_usage.pass_numbers(tmp_path, NOW)["usage_in_target_band"]
    assert usage["value"] == 0.5
    assert "claude" in usage["reason"] and "codex" in usage["reason"]


def test_unmeasured_pass_numbers_are_none_never_zero(tmp_path):
    _write(tmp_path, [])
    result = pacing_usage.pass_numbers(tmp_path, NOW)
    assert result["usage_in_target_band"]["value"] is None
    assert result["quota_incidents_while_other_ok"]["value"] is None
    assert result["constrained_pool_share_halved"]["value"] is None
    assert result["quota_incidents_while_other_ok"]["reason"].startswith("2: unmeasured")


def test_pacing_report_is_read_only(tmp_path, monkeypatch):
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    _write(tmp_path, [])
    before = sorted(p.name for p in tmp_path.iterdir())
    data = capacity.pacing_report(NOW)
    assert set(data) == {
        "usage_in_target_band",
        "quota_incidents_while_other_ok",
        "constrained_pool_share_halved",
    }
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_text_report_lines_come_from_the_same_computation(tmp_path):
    _write(tmp_path, [])
    text = pacing_usage.report(tmp_path, now=NOW, current={}, previous={})
    for line in pacing_usage.period_results(tmp_path, [], NOW)["lines"]:
        assert line in text


def test_one_pool_in_band_and_one_unmeasured_reads_half(tmp_path):
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    end = NOW - 60
    _write(
        tmp_path,
        [
            _snapshot(
                end - 30,
                "claude",
                period_end=end,
                used_fraction=(lo + hi) / 2,
                effective_reserve=reserve,
                stale=False,
            )
        ],
    )
    usage = pacing_usage.pass_numbers(tmp_path, NOW)["usage_in_target_band"]
    assert usage["value"] == 0.5
    assert "codex unmeasured" in usage["reason"]


def _poll_row(pool, ts, used_percent, resets_at):
    window = {"used_percent": used_percent, "resets_at": resets_at}
    if pool == "codex":
        return {"ts": ts, "primary": {**window, "window_minutes": 10080}}
    return {"ts": ts, "weekly": {**window, "label": "All models"}}


def _judging_world(tmp_path, monkeypatch, codex_polls, incidents, codex_state="shed"):
    """A completed 4-hour period; claude polled every 10 min; codex polls as given; one snapshot per tick."""
    polls = tmp_path / "polls"
    polls.mkdir()
    monkeypatch.setattr(pacing_usage, "POLL_DIR", polls)
    start, end = NOW - 5 * 3600, NOW - 3600
    tick = pacing.POLL_TICK_SECONDS
    claude = [_poll_row("claude", t, 40, NOW + 86400) for t in range(int(start), int(end), tick)]
    (polls / "claude-usage.ndjson").write_text("\n".join(json.dumps(r) for r in claude) + "\n")
    (polls / "codex-usage.ndjson").write_text(
        "\n".join(json.dumps(_poll_row("codex", *p)) for p in codex_polls) + "\n"
    )
    snaps = [
        {
            "event": "pacing_snapshot",
            "ts": t,
            "agents": {
                "claude": {
                    "state": "warn",
                    "pacing": {"period_start": start, "period_end": end},
                },
                "codex": {"state": codex_state},
            },
        }
        for t in range(int(start), int(end), tick)
    ]
    _write(tmp_path, snaps)
    (tmp_path / "rate-limit-incidents.ndjson").write_text(
        "".join(json.dumps({"ts": t, "agent": "claude"}) + "\n" for t in incidents)
    )
    return start, end


def test_an_incident_while_the_other_pool_is_exhausted_is_judged_through_its_poll_gap(
    tmp_path, monkeypatch
):
    """Owner 2026-11-18: an exhausted account is often closed until it resets, so its poll stops.
    The last poll said 'at capacity until reset', so the gap hides nothing."""
    start = NOW - 5 * 3600
    codex = [(start + 60, 100, NOW + 86400)]  # exhausted, then no poll for the rest of the period
    _judging_world(tmp_path, monkeypatch, codex, incidents=[start + 2 * 3600])
    result = pacing_usage.pass_numbers(tmp_path, NOW)["quota_incidents_while_other_ok"]
    assert result["value"] == 0
    assert (
        result["reason"].count("incidents judged 1/1 (other pool carried as exhausted in 1)") == 1
    )


def test_an_incident_in_a_gap_while_the_other_pool_was_not_exhausted_stays_unmeasured(
    tmp_path, monkeypatch
):
    """11-09: the codex poll failed for 22 h at 63% used; an incident there cannot be judged."""
    start = NOW - 5 * 3600
    codex = [(start + 60, 63, NOW + 86400)]
    _judging_world(tmp_path, monkeypatch, codex, incidents=[start + 2 * 3600])
    result = pacing_usage.pass_numbers(tmp_path, NOW)["quota_incidents_while_other_ok"]
    assert result["value"] is None
    assert result["reason"].count("1 incident(s) fell where another pool's state is unknown") == 1


def test_an_incident_while_the_other_pool_is_measured_ok_is_a_violation(tmp_path, monkeypatch):
    start, end = NOW - 5 * 3600, NOW - 3600
    tick = pacing.POLL_TICK_SECONDS
    codex = [(t, 30, NOW + 86400) for t in range(int(start), int(end), tick)]
    _judging_world(
        tmp_path, monkeypatch, codex, incidents=[start + 2 * 3600 + 30], codex_state="ok"
    )
    result = pacing_usage.pass_numbers(tmp_path, NOW)["quota_incidents_while_other_ok"]
    assert result["value"] == 1


def test_a_period_with_gaps_but_no_incidents_is_measured_zero(tmp_path, monkeypatch):
    start = NOW - 5 * 3600
    _judging_world(tmp_path, monkeypatch, [(start + 60, 63, NOW + 86400)], incidents=[])
    result = pacing_usage.pass_numbers(tmp_path, NOW)["quota_incidents_while_other_ok"]
    assert result["value"] == 0


def test_judged_violations_fail_the_zero_target_even_with_unjudged_incidents(tmp_path, monkeypatch):
    """A zero target fails on the first judged violation; unjudged incidents cannot rescue it."""
    start = NOW - 5 * 3600
    tick = pacing.POLL_TICK_SECONDS
    codex = [(t, 30, NOW + 86400) for t in range(int(start), int(start + 7200), tick)]
    _judging_world(
        tmp_path, monkeypatch, codex, incidents=[start + 1830, start + 3 * 3600], codex_state="ok"
    )
    result = pacing_usage.pass_numbers(tmp_path, NOW)["quota_incidents_while_other_ok"]
    assert result["value"] == 1
    assert (
        result["reason"].count("2: at least 1 incidents while another pool ok (1 more could not")
        == 1
    )


OWNER_MEASUREMENT_AS_OF = 1_795_532_127
PACING_G1_RECORDED_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "pacing_g1_measurement_recorded.json"
)
PACING_G3_RECORDED_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "pacing_g3_measurement_recorded.json"
)


def test_pass3_pool_shares_from_reason_parses_fixture_reason():
    recorded = json.loads(PACING_G3_RECORDED_FIXTURE.read_text())
    graded = pass3_pool_shares_from_reason(recorded["reason"])
    assert graded["codex"] == {"ok": 1.0, "warn": None, "shed": 0.0}
    assert graded["claude"]["ok"] == 0.5


def pass3_pool_shares_from_reason(reason: str) -> dict[str, dict[str, float | None]]:
    """Parse per-pool ok/warn/shed dispatch shares from pass 3's constrained_pool_share_halved line."""
    target = "): "
    start = reason.find(target)
    body = reason[start + len(target) :] if start != -1 else reason
    # Drop trailing coverage/drain tail so pool segments are one clause each.
    if "; coverage=" in body:
        body = body.split("; coverage=", 1)[0]
    out: dict[str, dict[str, float | None]] = {}
    for chunk in body.split(" | "):
        chunk = chunk.split(" [over", 1)[0].strip()
        pool, rest = chunk.split(" ok ", 1)
        ok_counts, rest = rest.split("; warn ", 1)
        warn_part, shed_part = rest.split("; shed ", 1)

        def _ratio(part: str) -> float | None:
            part = part.strip()
            if part == "none" or "unmeasured" in part:
                return None
            counts, _, _ = part.partition("=")
            num, den = (int(x) for x in counts.split("/", 1))
            return num / den if den else None

        ok_num, ok_den = (int(x) for x in ok_counts.split("=", 1)[0].split("/", 1))
        out[pool] = {
            "ok": ok_num / ok_den if ok_den else None,
            "warn": _ratio(warn_part),
            "shed": _ratio(shed_part),
        }
    return out


def assert_pass3_warn_and_shed_halved_against_own_ok(handoff, as_of):
    """Warn and shed cells must each PASS (share <= half own-ok) in period_results share."""
    import pacing_usage

    snapshots = pacing_usage.pacing_snapshots(handoff, as_of)
    share = pacing_usage.period_results(handoff, snapshots, as_of)["share"]
    assert share is not None and share["passed"], share
    for cell, passed in share["pools"].items():
        pool, state = cell.split("/", 1)
        assert state in pacing_usage.SHARE_CONSTRAINED_STATES, cell
        assert passed, f"{pool} {state} hour share must be at most half its own ok share"

    line = pacing_usage.pass_numbers(handoff, as_of)["constrained_pool_share_halved"]["reason"]
    max_constrained = 1 / pacing.PASS_SHARE_MULTIPLIER
    for pool, states in pass3_pool_shares_from_reason(line).items():
        ok = states.get("ok")
        if ok is None:
            continue
        for state in pacing_usage.SHARE_CONSTRAINED_STATES:
            constrained = states.get(state)
            if constrained is None:
                continue
            assert constrained <= ok * max_constrained + 1e-9, (
                f"{pool} {state} dispatch share {constrained:.3f} must be at most half "
                f"its own ok share {ok:.3f}"
            )


def pacing_g3_measurement_record(handoff, as_of, goal, measure):
    """Build recorded usage-store + rate-limit ledger output for capacity-pacing/G3 (#1045)."""
    import feature_goals as fg
    import pacing_usage

    polls = pacing_usage.POLL_DIR
    assert (polls / "codex-usage.ndjson").exists() and (polls / "claude-usage.ndjson").exists()
    assert (handoff / "rate-limit-incidents.ndjson").exists()
    assert (handoff / "capacity-ledger.ndjson").exists()

    measured = measure(goal, as_of)
    assert fg.pacing_share(as_of) == measured
    direct = pacing_usage.pass_numbers(handoff, as_of)["constrained_pool_share_halved"]
    snapshots = pacing_usage.pacing_snapshots(handoff, as_of)
    graded_share = pacing_usage.period_results(handoff, snapshots, as_of)["share"]
    assert graded_share is not None
    # Independent grade from usage-store dispatches + ledger pacing snapshots.
    assert_pass3_warn_and_shed_halved_against_own_ok(handoff, as_of)
    independent_value = 1.0 if graded_share["passed"] else 0.0
    assert measured.value == independent_value == direct["value"]
    recorded = {
        "goal": f"{goal.feature}/{goal.goal_id}",
        "measure": goal.measure,
        "as_of": as_of,
        "value": measured.value,
        "evidence_class": measured.evidence_class,
        "reason": measured.reason,
        "pass_numbers_value": direct["value"],
        "graded_cells": graded_share["pools"],
    }
    return recorded, measured, direct


def pacing_g1_measurement_record(handoff, as_of, goal, measure):
    """Build the recorded usage-store + rate-limit ledger output for capacity-pacing/G1 (#1045)."""
    import feature_goals as fg

    replay = _reconcile_pacing_g1_replay(handoff, as_of)
    measured = measure(goal, as_of)
    assert fg.pacing_usage(as_of) == measured
    direct = pacing_usage.pass_numbers(handoff, as_of)["usage_in_target_band"]
    recorded = {
        "goal": f"{goal.feature}/{goal.goal_id}",
        "measure": goal.measure,
        "as_of": as_of,
        "value": measured.value,
        "evidence_class": measured.evidence_class,
        "reason": measured.reason,
        "pass_numbers_value": direct["value"],
        "ledger_replay_value": replay["replay_value"],
    }
    return recorded, replay, measured, direct


def _reconcile_pacing_g1_replay(handoff, as_of):
    """Independently replay G1 from ledger rows (not a fixed owner-pin table)."""
    snapshots = pacing_usage.pacing_snapshots(handoff, as_of)
    pools = {}
    for pool in ("codex", "claude"):
        final = pacing_usage.final_usage(snapshots, pool, as_of)
        t1 = pacing_usage.latest_completed_period_end(snapshots, pool, as_of)
        if final is None:
            pools[pool] = {
                "period_end": t1,
                "measured": False,
            }
            continue
        pools[pool] = {
            "period_end": final["period_end"],
            "observation_ts": final["observation_ts"],
            "used_fraction": final["u"],
            "effective_reserve": final["effective_reserve"],
            "bounds": (final["lo"], final["hi"]),
            "passed": final["passed"],
            "measured": True,
        }
    direct = pacing_usage.pass_numbers(handoff, as_of)["usage_in_target_band"]
    measured_pools = [p for p in pools.values() if p.get("measured")]
    replay_value = sum(p["passed"] for p in measured_pools) / len(pools) if measured_pools else None
    return {
        "as_of": as_of,
        "pools": pools,
        "g1_value": direct["value"],
        "replay_value": replay_value,
    }


def _hourly_world(tmp_path, monkeypatch, *, poll_gap=None, now=None):
    """Production's shape (Orchestrator#1045): 600-second polls, ONE pacing snapshot per hourly tick.

    A 4-hour completed period; codex is ok in hours 0-1 and shed in hours 2-3; one dispatch 50 minutes
    after each snapshot (past the 30-minute poll allowance, inside the tick), codex in ok hours and
    claude in constrained hours. `poll_gap` drops codex polls over that (start, end) offset window.
    """
    polls = tmp_path / "polls"
    polls.mkdir()
    monkeypatch.setattr(pacing_usage, "POLL_DIR", polls)
    clock = NOW if now is None else float(now)
    start, end = clock - 5 * 3600, clock - 3600
    tick = pacing.POLL_TICK_SECONDS
    slots = range(int(start), int(end), tick)
    gap = poll_gap or (0, 0)
    codex = [t for t in slots if not start + gap[0] <= t < start + gap[1]]
    (polls / "claude-usage.ndjson").write_text(
        "\n".join(json.dumps(_poll_row("claude", t, 40, clock + 86400)) for t in slots) + "\n"
    )
    (polls / "codex-usage.ndjson").write_text(
        "\n".join(json.dumps(_poll_row("codex", t, 40, clock + 86400)) for t in codex) + "\n"
    )
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    in_band = (lo + hi) / 2
    pacing_at_t1 = dict(
        period_start=start,
        period_end=end,
        used_fraction=in_band,
        effective_reserve=reserve,
        stale=False,
    )
    rows = []
    for hour, t in enumerate(range(int(start), int(end), pacing.SNAPSHOT_TICK_SECONDS)):
        codex_state = "ok" if hour < 2 else "shed"
        rows.append(
            {
                "event": "pacing_snapshot",
                "ts": t,
                "agents": {
                    "claude": {"state": "ok", "pacing": dict(pacing_at_t1)},
                    "codex": {"state": codex_state, "pacing": dict(pacing_at_t1)},
                },
            }
        )
        agent = "codex" if codex_state == "ok" else "claude"
        # 60 a tick so each side clears pacing.SHARE_MIN_DISPATCHES (two ticks a side)
        rows += [
            {"event": "start", "agent": agent, "count": 1, "ts": t + 50 * 60 + n} for n in range(60)
        ]
    _write(tmp_path, rows)
    (tmp_path / "rate-limit-incidents.ndjson").write_text("")
    return start, end


def test_hourly_snapshots_measure_both_pools_at_completed_t1(tmp_path, monkeypatch):
    """#1045: hourly pacing_snapshot rows must still satisfy pass 1 for codex (1800 s poll age < 3600 s tick)."""
    _hourly_world(tmp_path, monkeypatch)
    usage = pacing_usage.pass_numbers(tmp_path, NOW)["usage_in_target_band"]
    assert usage["value"] == 1.0, usage["reason"]
    assert "codex" in usage["reason"] and "claude" in usage["reason"]
    assert "unmeasured" not in usage["reason"]


def test_hourly_snapshots_classify_every_dispatch_of_the_tick(tmp_path, monkeypatch):
    """#1045: snapshots are hourly; a dispatch 50 min after one is classified by it, so G3 is measured."""
    _hourly_world(tmp_path, monkeypatch)
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert result["value"] == 1.0, result["reason"]
    assert "unclassified" not in result["reason"]
    assert "codex ok 120/120=1.000; warn none; shed 0/120=0.000 PASS" in result["reason"]
    assert (
        "claude ok 120/240=0.500; warn none; shed none" in result["reason"]
    )  # never constrained: nothing to grade


def test_share_is_measured_through_a_poll_gap_when_every_dispatch_is_classified(
    tmp_path, monkeypatch
):
    """A poll gap leaves slots uncovered, but G3 is a ratio over dispatches: all classified, so measured."""
    _hourly_world(tmp_path, monkeypatch, poll_gap=(600, 3000))
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert "longest poll gap=3000s" in result["reason"]
    assert result["value"] == 1.0, result["reason"]


def test_pass_two_counts_only_the_pacing_pools(tmp_path, monkeypatch):
    """Owner 2026-11-24 (#1045): all 23 incidents of 11-15..22 were vibe's 402 billing outage, none a pacing failure."""
    start, _ = _hourly_world(tmp_path, monkeypatch)
    (tmp_path / "rate-limit-incidents.ndjson").write_text(
        "".join(json.dumps({"ts": start + 1800 + n, "agent": "vibe"}) + "\n" for n in range(3))
    )
    result = pacing_usage.pass_numbers(tmp_path, NOW)["quota_incidents_while_other_ok"]
    assert result["value"] == 0, result["reason"]
    assert "non-pacing incidents not counted: vibe 3" in result["reason"]


def test_a_pool_whose_share_does_not_fall_when_it_is_constrained_fails(tmp_path, monkeypatch):
    """Symmetric pass 3: a constrained pool must lose at least half its share; claude keeping it fails."""
    start, end = _hourly_world(tmp_path, monkeypatch)
    rows = [
        json.loads(line) for line in (tmp_path / "capacity-ledger.ndjson").read_text().splitlines()
    ]
    for row in rows:
        if row["event"] == "pacing_snapshot":
            row["agents"]["claude"]["state"], row["agents"]["codex"]["state"] = (
                row["agents"]["codex"]["state"],
                "ok",
            )
        elif row["event"] == "start":
            row["agent"] = "claude"  # claude keeps every dispatch whether or not it is shed
    _write(tmp_path, rows)
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert result["value"] == 0.0, result["reason"]
    assert "claude ok 120/120=1.000; warn none; shed 120/120=1.000 FAIL" in result["reason"]


def test_a_pool_with_zero_share_on_both_sides_is_unmeasured_not_a_vacuous_pass(
    tmp_path, monkeypatch
):
    """Review on #1487: claude 0/n beside 0/m must not record PASS; with no other measured pool, G3 is unmeasured."""
    _hourly_world(tmp_path, monkeypatch)
    rows = [
        json.loads(line) for line in (tmp_path / "capacity-ledger.ndjson").read_text().splitlines()
    ]
    for row in rows:
        if row["event"] == "pacing_snapshot":
            row["agents"]["claude"]["state"], row["agents"]["codex"]["state"] = (
                row["agents"]["codex"]["state"],
                "ok",
            )
        elif row["event"] == "start":
            row["agent"] = "codex"  # claude never dispatched, constrained or not
    _write(tmp_path, rows)
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert result["value"] is None, result["reason"]
    assert "claude ok 0/120=0.000; warn none; shed 0/120 unmeasured (zero share on both sides)" in (
        result["reason"]
    )
    assert "PASS" not in result["reason"]


def test_pacing_goals_measurement_verification_at_owner_pin(tmp_path, monkeypatch):
    """Synthetic fixture at the owner as_of: reconcile G1–G3 from ledger rows, not a pinned score table."""
    import capacity
    import feature_goals as fg

    as_of = OWNER_MEASUREMENT_AS_OF
    assert as_of == 1_795_532_127
    _hourly_world(tmp_path, monkeypatch, now=as_of)
    polls = tmp_path / "polls"
    assert (polls / "codex-usage.ndjson").exists() and (polls / "claude-usage.ndjson").exists()
    assert (tmp_path / "rate-limit-incidents.ndjson").exists()
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    replay = _reconcile_pacing_g1_replay(tmp_path, as_of)
    assert all(replay["pools"][pool]["measured"] for pool in ("codex", "claude"))
    for pool in ("codex", "claude"):
        row = replay["pools"][pool]
        assert row["passed"] is True
        assert row["bounds"][0] <= row["used_fraction"] <= row["bounds"][1]
        assert row["period_end"] is not None and row["observation_ts"] < row["period_end"]
    assert replay["g1_value"] == replay["replay_value"]
    direct = pacing_usage.pass_numbers(tmp_path, as_of)
    usage = fg.pacing_usage(as_of)
    incidents = fg.pacing_incidents(as_of)
    share = fg.pacing_share(as_of)
    assert direct["usage_in_target_band"]["value"] == usage.value
    assert direct["quota_incidents_while_other_ok"]["value"] == incidents.value
    assert direct["constrained_pool_share_halved"]["value"] == share.value
    for measured in (usage, incidents, share):
        assert measured.evidence_class == pacing_usage.PASS_EVIDENCE
        assert measured.as_of == as_of
    goals = (fg.FEATURES[3], fg.FEATURES[4], fg.FEATURES[5])
    measurements = (usage, incidents, share)
    history = []
    for goal, measured in zip(goals, measurements, strict=True):
        result = fg.measure(goal, as_of)
        assert result.value is not None and result.as_of == as_of
        assert fg._state(goal, asdict(measured), [], as_of) == "ok"
        history.append(
            {
                "feature": goal.feature,
                "goal_id": goal.goal_id,
                "as_of": as_of,
                "measurement": asdict(measured),
            }
        )
    drifted = fg.drift(history, as_of, goals=goals)
    assert drifted["drifting"] == 0
    assert {row["state"] for row in drifted["goals"]} == {"ok"}


def test_pacing_usage_end_of_period_in_target_band_at_owner_pin(tmp_path, monkeypatch):
    """G1 at the owner as_of on the synthetic fixture: reconciled replay matches feature_goals."""
    import capacity
    import feature_goals as fg

    as_of = OWNER_MEASUREMENT_AS_OF
    _hourly_world(tmp_path, monkeypatch, now=as_of)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G1")
    recorded, replay, measured, direct = pacing_g1_measurement_record(
        tmp_path, as_of, goal, fg.measure
    )
    assert recorded == json.loads(PACING_G1_RECORDED_FIXTURE.read_text())
    assert measured.value is not None and measured.value > 0
    assert measured.value == direct["value"] == replay["g1_value"] == replay["replay_value"]
    assert "codex" in measured.reason and "claude" in measured.reason
    assert fg._state(goal, asdict(measured), [], as_of) == "ok"


def test_pacing_incidents_zero_while_other_pool_ok_at_owner_pin(tmp_path, monkeypatch):
    """G2 at the owner pin: measured zero, and a judged violation fails the zero-direction goal."""
    import capacity
    import feature_goals as fg

    as_of = OWNER_MEASUREMENT_AS_OF
    start, _ = _hourly_world(tmp_path, monkeypatch, now=as_of)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    goal = fg.FEATURES[4]
    measured = fg.pacing_incidents(as_of)
    assert measured.value == 0.0, measured.reason
    assert fg._state(goal, asdict(measured), [], as_of) == "ok"
    # Incident while codex is still ok in hour 1 → judged violation (revert by restoring empty ledger).
    incidents = tmp_path / "rate-limit-incidents.ndjson"
    incidents.write_text(
        incidents.read_text() + json.dumps({"ts": start + 3600 + 1800, "agent": "claude"}) + "\n"
    )
    broken = fg.pacing_incidents(as_of)
    assert broken.value == 1.0, broken.reason
    assert fg._state(goal, asdict(broken), [], as_of) == "wrong_direction"


def test_pacing_share_constrained_pool_halved_at_owner_pin(tmp_path, monkeypatch):
    """G3 at the owner pin: constrained share falls when shed; keeping share when constrained fails."""
    import capacity
    import feature_goals as fg

    as_of = OWNER_MEASUREMENT_AS_OF
    _hourly_world(tmp_path, monkeypatch, now=as_of)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    goal = fg.FEATURES[5]
    recorded, measured, direct = pacing_g3_measurement_record(tmp_path, as_of, goal, fg.measure)
    assert recorded == json.loads(PACING_G3_RECORDED_FIXTURE.read_text())
    assert measured.value == 1.0, measured.reason
    assert "codex ok 120/120=1.000; warn none; shed 0/120=0.000 PASS" in measured.reason
    assert fg._state(goal, asdict(measured), [], as_of) == "ok"
    # Claude keeps every dispatch when shed → share does not halve (revert by restoring codex routing).
    rows = [
        json.loads(line) for line in (tmp_path / "capacity-ledger.ndjson").read_text().splitlines()
    ]
    for row in rows:
        if row["event"] == "pacing_snapshot":
            row["agents"]["claude"]["state"], row["agents"]["codex"]["state"] = (
                row["agents"]["codex"]["state"],
                "ok",
            )
        elif row["event"] == "start":
            row["agent"] = "claude"
    _write(tmp_path, rows)
    broken = fg.pacing_share(as_of)
    assert broken.value == 0.0, broken.reason
    assert "claude ok 120/120=1.000; warn none; shed 120/120=1.000 FAIL" in broken.reason
    assert fg._state(goal, asdict(broken), [], as_of) == "measured_zero"


def test_feature_goals_pacing_share_against_usage_store_and_rate_limit_ledger(
    tmp_path, monkeypatch
):
    """Check the inclusive half-share limit for each state within the same completed period."""
    import feature_goals as fg

    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G3")
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    as_of = int(NOW)
    # All cases have the same combined share, so only the separate state checks distinguish them.
    for warn, shed, expected in [(20, 20, 1.0), (21, 19, 0.0), (19, 21, 0.0)]:
        _pass3_warn_and_shed_world(
            tmp_path, monkeypatch, codex_starts=(40, warn, shed), claude_state="ok"
        )
        measured = fg.pacing_share(as_of)
        assert measured == fg.measure(goal, as_of)
        assert measured.evidence_class == pacing_usage.PASS_EVIDENCE
        assert measured.value == expected, measured.reason
        direct = pacing_usage.pass_numbers(tmp_path, as_of)[pacing_usage.PASS3_SHARE_REPORT_KEY]
        assert measured.value == direct["value"]
        shares = pass3_pool_shares_from_reason(measured.reason)
        assert shares["codex"] == {
            "ok": 40 / 60,
            "warn": warn / 60,
            "shed": shed / 60,
        }
        graded = pacing_usage.period_results(
            tmp_path, pacing_usage.pacing_snapshots(tmp_path, as_of), as_of
        )["share"]
        assert graded["pools"] == {"codex/warn": warn <= 20, "codex/shed": shed <= 20}
        assert graded["passed"] is (expected == 1.0)
        if expected == 1.0:
            assert_pass3_warn_and_shed_halved_against_own_ok(tmp_path, as_of)
        else:
            ok_share = shares["codex"]["ok"]
            max_constrained = ok_share / pacing.PASS_SHARE_MULTIPLIER
            assert (
                shares["codex"]["warn"] > max_constrained + 1e-9
                or shares["codex"]["shed"] > max_constrained + 1e-9
            )


@pytest.mark.parametrize("early_reset", [False, True])
def test_pacing_share_uses_each_pools_completed_period(tmp_path, monkeypatch, early_reset):
    import feature_goals as fg

    _pass3_warn_and_shed_world(tmp_path, monkeypatch, codex_starts=(40, 20, 20), claude_state="ok")
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    ledger = tmp_path / "capacity-ledger.ndjson"
    rows = pacing_usage.read_rows(ledger)
    codex_reset = NOW - 3600
    claude_reset = NOW - 60
    snapshots = [row for row in rows if row["event"] == "pacing_snapshot"]
    for snapshot in snapshots:
        snapshot["agents"]["claude"]["pacing"]["period_end"] = claude_reset
        if early_reset:
            snapshot["agents"]["codex"]["pacing"]["period_end"] = codex_reset + 1800
    rows.append(
        {
            "event": "pacing_snapshot",
            "ts": codex_reset + 600,
            "agents": {
                "claude": snapshots[-1]["agents"]["claude"],
                "codex": {
                    "state": "warn",
                    "pacing": {
                        "state": "warn",
                        "period_start": codex_reset,
                        "period_end": codex_reset + pacing.PERIOD_SECONDS,
                    },
                },
            },
        }
    )
    # These starts belong to Claude's completed period and Codex's active period,
    # even though they precede the first snapshot of the new Codex period.
    rows.extend(
        {"event": "start", "agent": "codex", "count": 1, "ts": codex_reset + offset}
        for offset in range(1, 121)
    )
    _write(tmp_path, rows)

    as_of = int(NOW)
    measured = fg.pacing_share(as_of)
    assert measured.value == 1.0, measured.reason
    assert (
        "codex ok 80/120=0.667; warn 40/120=0.333 PASS; shed 40/120=0.333 PASS" in measured.reason
    )
    assert "claude ok 0/480" in measured.reason
    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G3")
    assert fg._state(goal, asdict(measured), [], as_of) == "ok"


def test_pacing_share_includes_early_reset_period_with_future_nominal_end(tmp_path, monkeypatch):
    import feature_goals as fg

    _pass3_warn_and_shed_world(tmp_path, monkeypatch, codex_starts=(40, 20, 20), claude_state="ok")
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    rows = pacing_usage.read_rows(tmp_path / "capacity-ledger.ndjson")
    codex_reset = NOW - 3600
    claude_reset = NOW - 60
    snapshots = [row for row in rows if row["event"] == "pacing_snapshot"]
    for snapshot in snapshots:
        snapshot["agents"]["claude"]["pacing"]["period_end"] = claude_reset
        # Codex's completed period nominally ends after NOW but actually reset at codex_reset.
        snapshot["agents"]["codex"]["pacing"]["period_end"] = NOW + 3600
    rows.append(
        {
            "event": "pacing_snapshot",
            "ts": codex_reset + 600,
            "agents": {
                "claude": snapshots[-1]["agents"]["claude"],
                "codex": {
                    "state": "warn",
                    "pacing": {
                        "state": "warn",
                        "period_start": codex_reset,
                        "period_end": codex_reset + pacing.PERIOD_SECONDS,
                    },
                },
            },
        }
    )
    _write(tmp_path, rows)

    as_of = int(NOW)
    measured = fg.pacing_share(as_of)
    assert measured.value == 1.0, measured.reason
    assert "codex ok 80/120=0.667; warn 40/120=0.333 PASS; shed 40/120=0.333 PASS" in (
        measured.reason
    )


def test_pacing_share_leaves_missing_pacing_states_unclassified(tmp_path, monkeypatch):
    import feature_goals as fg

    _pass3_warn_and_shed_world(tmp_path, monkeypatch, codex_starts=(40, 21, 20), claude_state="ok")
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    rows = pacing_usage.read_rows(tmp_path / "capacity-ledger.ndjson")
    for row in rows:
        if row["event"] == "pacing_snapshot" and row["agents"]["codex"]["state"] == "warn":
            row["agents"]["codex"] = {"state": "shed", "pacing": None}
    _write(tmp_path, rows)

    measured = fg.pacing_share(int(NOW))
    assert measured.value is None, measured.reason
    assert "120/360 unclassified excluded" in measured.reason


def test_pacing_share_excludes_dispatches_after_pool_reset(tmp_path, monkeypatch):
    import feature_goals as fg

    _pass3_warn_and_shed_world(tmp_path, monkeypatch, codex_starts=(40, 20, 20), claude_state="ok")
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    rows = pacing_usage.read_rows(tmp_path / "capacity-ledger.ndjson")
    snapshots = [row for row in rows if row["event"] == "pacing_snapshot"]
    # Codex's period ends after the last snapshot's dispatches, while that snapshot is still fresh.
    reset = snapshots[-1]["ts"] + 55 * 60
    for row in snapshots:
        row["agents"]["codex"]["pacing"]["period_end"] = reset
    rows.append({"event": "start", "agent": "codex", "count": 1, "ts": reset})
    _write(tmp_path, rows)

    measured = fg.pacing_share(int(NOW))
    assert measured.value == 1.0, measured.reason
    assert "warn 40/120=0.333 PASS; shed 40/120=0.333 PASS" in measured.reason
    assert pacing_usage.pass3_pool_state(snapshots[-1]["agents"], "codex", reset) is None
    assert "unclassified" not in measured.reason
    assert "claude ok 0/361" in measured.reason


def test_a_side_short_of_the_floor_prints_its_drain():
    """2026-12-10: both-ok had ~23 dispatches a period vs a floor of 100; the reason must say so."""
    floor = pacing.SHARE_MIN_DISPATCHES
    assert pacing_usage.share_drain(23, 159, 100, 1) == (
        "at this rate the floor needs 5 periods, within the 5-period pool"
    )
    assert pacing_usage.share_drain(60, 400, 100, 5) == (
        "at this rate the short side needs 9 periods to reach the floor and the pool is 5: unreachable"
    )
    assert "had 0 dispatches" in pacing_usage.share_drain(0, 500, floor, 5)


def test_an_unmeasured_side_names_its_drain_in_the_reason(tmp_path, monkeypatch):
    _pooled_world(tmp_path, monkeypatch, periods=1, per_tick=30)  # 60 a side, one period
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert result["value"] is None, result["reason"]
    assert (
        f"shed 0/60 unmeasured (fewer than {pacing.SHARE_MIN_DISPATCHES} on a side; "
        "at this rate the floor needs 2 periods, within the 5-period pool)"
    ) in result["reason"]
    assert "3: unmeasured — 1 cell(s) unmeasured (codex/shed)" in result["reason"]


def _pooled_world(tmp_path, monkeypatch, *, periods=2, per_tick=30, unknown=0):
    """`periods` consecutive completed 4-hour periods; codex ok in hours 0-1 and shed in 2-3 of each.

    `per_tick` dispatches after each snapshot, codex when ok and claude when codex is constrained, so
    one period gives 2*per_tick a side. `unknown` more dispatches in the last period follow a snapshot
    with no claude state, so they are unclassified.
    """
    polls = tmp_path / "polls"
    polls.mkdir(parents=True)
    monkeypatch.setattr(pacing_usage, "POLL_DIR", polls)
    span = 4 * 3600
    first = NOW - 3600 - periods * span
    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    rows, tick = [], 0
    for index in range(periods):
        start, end = first + index * span, first + (index + 1) * span
        p = dict(
            period_start=start,
            period_end=end,
            used_fraction=(lo + hi) / 2,
            effective_reserve=reserve,
            stale=False,
        )
        for hour, t in enumerate(range(int(start), int(end), pacing.SNAPSHOT_TICK_SECONDS)):
            codex_state = "ok" if hour < 2 else "shed"
            claude = {"state": "ok", "pacing": dict(p)}
            rows.append(
                {
                    "event": "pacing_snapshot",
                    "ts": t,
                    "agents": {
                        "claude": claude,
                        "codex": {"state": codex_state, "pacing": dict(p)},
                    },
                }
            )
            agent = "codex" if codex_state == "ok" else "claude"
            rows += [
                {"event": "start", "agent": agent, "count": 1, "ts": t + 50 * 60 + n}
                for n in range(per_tick)
            ]
            tick += 1
    if unknown:
        t = int(end) - 300  # after the last tick's dispatches (end-600 .. end-571)
        rows.append(
            {
                "event": "pacing_snapshot",
                "ts": t,
                "agents": {
                    "claude": {"pacing": dict(p)},
                    "codex": {"state": "ok", "pacing": dict(p)},
                },
            }
        )
        rows += [
            {"event": "start", "agent": "codex", "count": 1, "ts": t + 1 + n}
            for n in range(unknown)
        ]
    _write(tmp_path, rows)
    (tmp_path / "rate-limit-incidents.ndjson").write_text("")


def test_share_pools_periods_until_the_floor_is_reached(tmp_path, monkeypatch):
    """Owner 2026-12-10: one period gives 60 a side (< 100); pooling two gives 120 and a verdict."""
    _pooled_world(tmp_path, monkeypatch, periods=2, per_tick=30)
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert result["value"] == 1.0, result["reason"]
    assert "codex ok 120/120=1.000; warn none; shed 0/120=0.000 PASS [over 2 periods]" in (
        result["reason"]
    )


def test_share_pooling_stops_at_the_owner_horizon(tmp_path, monkeypatch):
    """Six periods of 10 a side: five pooled give 100 a side; the sixth is never read."""
    _pooled_world(tmp_path, monkeypatch, periods=6, per_tick=5)
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert "codex ok 50/50=1.000; warn none; shed 0/50 unmeasured" in result["reason"]
    assert f"[over {pacing.SHARE_POOL_PERIODS} periods]" in result["reason"]
    assert result["value"] is None


def test_a_small_unclassified_share_is_excluded_not_blocking(tmp_path, monkeypatch):
    """Owner 2026-12-10: up to 10% unclassified is printed and excluded; above it the pool is unmeasured."""
    _pooled_world(tmp_path, monkeypatch, periods=2, per_tick=30, unknown=24)  # 24/264 = 9.1%
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert result["value"] == 1.0, result["reason"]
    assert "24/264 unclassified excluded" in result["reason"]
    _pooled_world(tmp_path / "over", monkeypatch, periods=2, per_tick=30, unknown=30)  # 11.1%
    result = pacing_usage.pass_numbers(tmp_path / "over", NOW)["constrained_pool_share_halved"]
    assert result["value"] is None, result["reason"]
    assert "unmeasured (unclassified over 10%)" in result["reason"]


def _pass3_warn_snapshots_only(tmp_path, monkeypatch, *, infra_shed=True):
    """Hourly pacing_snapshot rows for pacing warn; no starts.

    `infra_shed` also sheds the merged capacity state in the warn hours (production #1045 shape), which
    pass 3 reads as held by infrastructure, not as pacing warn.
    """
    polls = tmp_path / "polls"
    polls.mkdir(exist_ok=True)
    monkeypatch.setattr(pacing_usage, "POLL_DIR", polls)
    span = 4 * 3600
    start, end = NOW - 3600 - span, NOW - 3600
    lo, hi = pacing.pass_bounds(0.15)
    p = dict(
        period_start=start,
        period_end=end,
        used_fraction=(lo + hi) / 2,
        effective_reserve=0.15,
        stale=False,
        state="warn",
    )
    rows = []
    for hour, t in enumerate(range(int(start), int(end), pacing.SNAPSHOT_TICK_SECONDS)):
        codex_state = "ok" if hour < 2 else "warn"
        rows.append(
            {
                "event": "pacing_snapshot",
                "ts": t,
                "agents": {
                    "claude": {"state": "ok", "pacing": dict(p, state="ok")},
                    # Native capacity shed from ccusage, while pacing stayed warn (production shape).
                    "codex": {
                        "state": "shed" if codex_state == "warn" and infra_shed else codex_state,
                        "pacing": dict(p, state=codex_state),
                    },
                },
            }
        )
    (tmp_path / "rate-limit-incidents.ndjson").write_text("")
    return rows


def _pass3_warn_steers_from_pacing_state(tmp_path, monkeypatch, *, infra_shed=False):
    """Ledger where pacing warn steers dispatches away; warn share PASS, no shed hours to grade."""
    rows = _pass3_warn_snapshots_only(tmp_path, monkeypatch, infra_shed=infra_shed)
    rows += [
        {
            "event": "start",
            "agent": ("cursor" if row["agents"]["codex"]["pacing"]["state"] == "warn" else "codex"),
            "count": 1,
            "ts": row["ts"] + 50 * 60 + n,
        }
        for row in rows
        for n in range(60)
    ]
    _write(tmp_path, rows)


def _pass3_warn_and_shed_world(
    tmp_path, monkeypatch, *, codex_starts=(60, 60, 0), claude_state="shed"
):
    """Two hours per Codex state, with 60 dispatches each hour split between Codex and Cursor."""
    polls = tmp_path / "polls"
    polls.mkdir(exist_ok=True)
    monkeypatch.setattr(pacing_usage, "POLL_DIR", polls)
    span = 6 * 3600
    start, end = NOW - 3600 - span, NOW - 3600
    for pool in pacing.PACING_POOLS:
        (polls / f"{pool}-usage.ndjson").write_text(
            "".join(
                json.dumps(_poll_row(pool, t, 40, end)) + "\n"
                for t in range(int(start), int(end), pacing.POLL_TICK_SECONDS)
            )
        )
    lo, hi = pacing.pass_bounds(0.15)
    p = dict(
        period_start=start, period_end=end, used_fraction=(lo + hi) / 2, effective_reserve=0.15
    )
    rows = []
    for hour, t in enumerate(range(int(start), int(end), pacing.SNAPSHOT_TICK_SECONDS)):
        state_index = hour // 2
        codex_state = ("ok", "warn", "shed")[state_index]
        rows.append(
            {
                "event": "pacing_snapshot",
                "ts": t,
                "agents": {
                    "claude": {"state": claude_state, "pacing": dict(p, state=claude_state)},
                    "codex": {
                        "state": codex_state,
                        "pacing": dict(p, state=codex_state),
                    },
                },
            }
        )
        rows += [
            {
                "event": "start",
                "agent": "codex" if n < codex_starts[state_index] else "cursor",
                "count": 1,
                "ts": t + 50 * 60 + n,
            }
            for n in range(60)
        ]
    _write(tmp_path, rows)
    (tmp_path / "rate-limit-incidents.ndjson").write_text("")


def test_pass3_pool_state_reads_pacing_row_not_merged_capacity_state():
    """#1045: infrastructure shed on agents[].state never relabels pacing.state; it marks the hour held."""
    agents = {
        "codex": {
            "state": "shed",
            "pacing": {"state": "warn", "period_end": NOW},
        }
    }
    dispatch_ts = NOW - 1
    # The router keeps a merged-shed seat out whatever pacing says: not pacing's hour to grade.
    assert pacing_usage.pass3_pool_state(agents, "codex", dispatch_ts) == pacing_usage.PASS3_HELD
    agents["codex"]["pacing"]["state"] = "ok"
    assert pacing_usage.pass3_pool_state(agents, "codex", dispatch_ts) == pacing_usage.PASS3_HELD
    agents["codex"]["pacing"]["state"] = "shed"
    assert pacing_usage.pass3_pool_state(agents, "codex", dispatch_ts) == "shed"
    agents["codex"]["state"] = "warn"
    agents["codex"]["pacing"]["state"] = "warn"
    assert pacing_usage.pass3_pool_state(agents, "codex", dispatch_ts) == "warn"
    agents["codex"]["state"] = "shed"
    assert pacing_usage.pass3_pool_state(agents, "claude", dispatch_ts) is None
    # Explicit non-graded pacing state (such as 'unknown') stays unclassified; never fall back to block.state.
    agents["codex"]["pacing"]["state"] = "unknown"
    assert pacing_usage.pass3_pool_state(agents, "codex", dispatch_ts) is None
    agents["codex"]["state"] = "ok"
    assert pacing_usage.pass3_pool_state(agents, "codex", dispatch_ts) is None
    agents["codex"]["state"] = "shed"
    agents["codex"]["pacing"]["state"] = None
    assert pacing_usage.pass3_pool_state(agents, "codex", dispatch_ts) is None
    agents["codex"]["pacing"].pop("state", None)
    assert pacing_usage.pass3_pool_state(agents, "codex", dispatch_ts) == "shed"


def test_pass3_classifies_by_pacing_state_not_infrastructure_shed(tmp_path, monkeypatch):
    """Pass 3 owns ok/warn/shed from pacing.state; an infrastructure-held hour credits pacing with nothing."""
    import capacity
    import feature_goals as fg

    _pass3_warn_steers_from_pacing_state(tmp_path, monkeypatch, infra_shed=True)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    # Codex's warn hours are infra-shed: the zero there is the hold's doing, so nothing is graded.
    held = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert held["value"] is None, held["reason"]
    assert "codex ok 120/120=1.000; warn none; shed none" in held["reason"], held["reason"]
    assert "120 held by infrastructure shed excluded" in held["reason"], held["reason"]
    assert "unclassified" not in held["reason"], held["reason"]
    assert fg.pacing_share(NOW).value is None
    # The same hours with no infrastructure hold: pacing warn steered, and that is graded.
    rows = [
        json.loads(line) for line in (tmp_path / "capacity-ledger.ndjson").read_text().splitlines()
    ]
    for row in rows:
        if row["event"] == "pacing_snapshot":
            codex = row["agents"]["codex"]
            codex["state"] = codex["pacing"]["state"]
    _write(tmp_path, rows)
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert "warn 0/120=0.000 PASS" in result["reason"], result["reason"]
    assert "shed none" in result["reason"], result["reason"]
    via_query = fg.pacing_share(NOW)
    assert via_query.value == 1.0 and via_query.evidence_class == pacing_usage.PASS_EVIDENCE
    share = pacing_usage.period_results(
        tmp_path, pacing_usage.pacing_snapshots(tmp_path, NOW), NOW
    )["share"]
    assert share["pools"]["codex/warn"] is True


def test_infrastructure_held_hours_do_not_dilute_the_own_ok_baseline(tmp_path, monkeypatch):
    """#1045 live shape: codex's pacing row read ok while a shed marker held it, and work went elsewhere.

    Measured 2026-12-26: 1,312 of codex's 3,143 pacing-ok dispatches over 16 days fell in such hours, 2 to
    codex, so its own-ok share read 0.016 and every constrained cell failed against it. Here codex holds 1/3
    of its warn hours' work against all of its ok hours': that halves, so G3 passes, but only when the two
    held hours are left out of the ok side (with them, ok reads 120/240 and warn 40/120 fails).
    """
    import capacity
    import feature_goals as fg

    _pass3_warn_and_shed_world(tmp_path, monkeypatch, codex_starts=(60, 20, 0), claude_state="ok")
    rows = [
        json.loads(line) for line in (tmp_path / "capacity-ledger.ndjson").read_text().splitlines()
    ]
    for row in rows:
        if row["event"] == "pacing_snapshot" and row["agents"]["codex"]["state"] == "shed":
            # Pacing says ok; a capacity-shed marker holds the seat (merged state shed).
            row["agents"]["codex"]["pacing"]["state"] = "ok"
    _write(tmp_path, rows)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G3")

    measured = fg.measure(goal, NOW)
    assert (
        "codex ok 120/120=1.000; warn 40/120=0.333 PASS; shed none" in measured.reason
    ), measured.reason
    assert "120 held by infrastructure shed excluded" in measured.reason, measured.reason
    # Independent count from the same ledger rows: selectable hours only, by the snapshot in force.
    snapshots = [r for r in rows if r["event"] == "pacing_snapshot"]
    sides: dict[str, list[int]] = {"ok": [0, 0], "warn": [0, 0]}
    for start in (r for r in rows if r["event"] == "start"):
        snap = max((s for s in snapshots if s["ts"] <= start["ts"]), key=lambda s: s["ts"])
        codex = snap["agents"]["codex"]
        if codex["state"] == "shed" and codex["pacing"]["state"] != "shed":
            continue
        side = sides[codex["pacing"]["state"]]
        side[0] += start["agent"] == "codex"
        side[1] += 1
    ok_share, warn_share = (a / n for a, n in (sides["ok"], sides["warn"]))
    expected = 1.0 if warn_share <= ok_share / pacing.PASS_SHARE_MULTIPLIER else 0.0
    assert (ok_share, warn_share) == (1.0, 40 / 120)
    # Claude was ok throughout: no constrained cell, so codex alone decides G3.
    assert measured.value == expected == 1.0, measured.reason
    assert fg._state(goal, asdict(measured), [], NOW) == "ok"


def test_warn_and_shed_are_graded_apart_against_the_pools_own_ok_hours(tmp_path, monkeypatch):
    """Owner 2026-12-10 ~14:50Z: own ok hours, warn and shed apart, whatever the other pool's state.

    The live shape of 11-26..12-10: claude is shed throughout (the both-ok form graded nothing), codex is ok,
    then warn, then shed. Shed steers (codex gets 0 of 120), warn does not (codex keeps 120 of 120): FAIL.
    """
    import capacity
    import feature_goals as fg

    _pass3_warn_and_shed_world(tmp_path, monkeypatch)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert result["value"] == 0.0, result["reason"]
    assert result["reason"].startswith("3: FAIL")
    assert (
        "codex ok 120/120=1.000; warn 120/120=1.000 FAIL; shed 0/120=0.000 PASS" in result["reason"]
    )
    # claude was shed in every hour and never ok: no baseline, so its shed cell is unmeasured, which a known
    # FAIL does not wait for (latched-gate check, question 4)
    assert "claude ok 0/0; warn none; shed 0/360 unmeasured" in result["reason"]
    via_query = fg.pacing_share(NOW)
    assert via_query.value == 0.0 and via_query.evidence_class == pacing_usage.PASS_EVIDENCE
    share = pacing_usage.period_results(
        tmp_path, pacing_usage.pacing_snapshots(tmp_path, NOW), NOW
    )["share"]
    assert share["pools"]["codex/warn"] is False
    assert share["pools"]["codex/shed"] is True


def test_a_passing_cell_beside_an_unmeasured_cell_is_unmeasured_not_pass(tmp_path, monkeypatch):
    """PASS needs every cell graded: codex warn passes (0/100) but its shed cell has 1 dispatch (review on #1690)."""
    polls = tmp_path / "polls"
    polls.mkdir()
    monkeypatch.setattr(pacing_usage, "POLL_DIR", polls)
    span = 5 * 3600
    start, end = NOW - 3600 - span, NOW - 3600
    lo, hi = pacing.pass_bounds(0.15)
    p = dict(
        period_start=start, period_end=end, used_fraction=(lo + hi) / 2, effective_reserve=0.15
    )
    rows = []
    for hour, t in enumerate(range(int(start), int(end), pacing.SNAPSHOT_TICK_SECONDS)):
        codex_state = ("ok", "ok", "warn", "warn", "shed")[hour]
        rows.append(
            {
                "event": "pacing_snapshot",
                "ts": t,
                "agents": {
                    "claude": {"state": "ok", "pacing": dict(p)},
                    "codex": {"state": codex_state, "pacing": dict(p)},
                },
            }
        )
        agent, count = {"ok": ("codex", 50), "warn": ("cursor", 50), "shed": ("cursor", 1)}[
            codex_state
        ]
        rows += [
            {"event": "start", "agent": agent, "count": 1, "ts": t + 50 * 60 + n}
            for n in range(count)
        ]
    _write(tmp_path, rows)
    (tmp_path / "rate-limit-incidents.ndjson").write_text("")
    result = pacing_usage.pass_numbers(tmp_path, NOW)["constrained_pool_share_halved"]
    assert result["value"] is None, result["reason"]
    assert result["reason"].startswith("3: unmeasured — 1 cell(s) unmeasured (codex/shed)")
    assert "codex ok 100/100=1.000; warn 0/100=0.000 PASS; shed 0/1 unmeasured" in result["reason"]


def _iso(ts):
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def test_token_share_attributes_by_dispatch_worktree(tmp_path, monkeypatch):
    """Owner 2026-12-10: the pacer's share is the tokens of sessions run in dispatcher worktrees."""
    import provision

    worktrees = tmp_path / "orch" / "worktrees"
    monkeypatch.setattr(provision, "WORKTREES_DIR", worktrees)
    start, end = NOW - 7 * 86400, NOW
    inside, before = start + 3600, start - 7200

    claude = tmp_path / "claude-projects"
    enc = pacing_usage._encoded(str(worktrees))
    for directory, tokens in ((f"{enc}-stranske--Ready-12", 100), ("-Users-me-Code", 300)):
        (claude / directory).mkdir(parents=True)
        message = {"id": f"m-{directory}", "usage": {"input_tokens": tokens, "output_tokens": 0}}
        rows = [
            {"type": "assistant", "timestamp": _iso(inside), "requestId": "r", "message": message},
            # the same message again (streamed twice) counts once
            {"type": "assistant", "timestamp": _iso(inside), "requestId": "r", "message": message},
        ]
        (claude / directory / "s.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        os.utime(
            claude / directory / "s.jsonl", (inside, inside)
        )  # files older than start are skipped
    share = pacing_usage.token_share("claude", start, end, root_dir=claude)
    assert share == {"total": 400.0, "dispatched": 100.0, "share": 0.25}

    codex = tmp_path / "codex-sessions"
    codex.mkdir()
    for name, cwd, cumulative in (
        ("a", str(worktrees / "stranske--Ready-12"), [500, 500, 900]),
        ("b", "/Users/me/Code", [50, 1100]),
    ):
        rows = [{"type": "session_meta", "payload": {"cwd": cwd}}]
        # the first count falls before the period: only its later deltas are in it
        stamps = [before] + [inside] * (len(cumulative) - 1)
        rows += [
            {
                "timestamp": _iso(t),
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {"total_token_usage": {"total_tokens": c}},
                },
            }
            for t, c in zip(stamps, cumulative)
        ]
        (codex / f"rollout-{name}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
        os.utime(codex / f"rollout-{name}.jsonl", (inside, inside))
    share = pacing_usage.token_share("codex", start, end, root_dir=codex)
    assert share == {"total": 1450.0, "dispatched": 400.0, "share": 400.0 / 1450.0}
    assert pacing_usage.token_share("codex", end, end + 3600, root_dir=codex) is None


def test_pacer_verdict_grades_the_pacer_not_the_pool():
    """2026-12-10 readings: codex ended at 1.0 with the pacer 11.8% of its tokens; claude at 1.0, 9.5%."""
    codex = {"u": 1.0, "lo": 0.825, "hi": 0.975}
    verdict = pacing_usage.pacer_verdict(codex, {"share": 0.1177})
    assert not verdict["passed"]  # others left 0.093, the pacer used 0.118 (> 0.093 + 0.02)
    assert round(verdict["headroom"], 3) == 0.093
    others_alone = pacing_usage.pacer_verdict(codex, {"share": 0.0})
    assert others_alone["passed"]  # the rest exhausted the pool; the pacer added nothing
    under = pacing_usage.pacer_verdict({"u": 0.5, "lo": 0.825, "hi": 0.975}, {"share": 0.1})
    assert not under["passed"]  # the pool ended below its band: the pacer left headroom unused
    assert pacing_usage.pacer_verdict(codex, None) is None


ISSUE_1045_AS_OF = 1_798_409_199


def test_g3_dispatch_share_router_replay_at_issue_1045_as_of(tmp_path, monkeypatch, capsys):
    """#1045: end-to-end router-driven G3 dispatch-share check at as_of=1798409199 for codex and claude.

    Exercises real router.select_agent draws across ok, warn (with 14-day comparative LP tilt
    favoring the warn pool, unequal posteriors, and a warn-only non-late tier backed by ok muse),
    and shed hours, then grades the resulting usage-store polls and rate-limit ledger via
    feature_goals.py:pacing_share.
    """
    import random

    import feature_goals as fg
    import router

    as_of = ISSUE_1045_AS_OF
    polls = tmp_path / "polls"
    polls.mkdir()
    monkeypatch.setattr(pacing_usage, "POLL_DIR", polls)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("ORCH_LOCAL_COMPARATIVE", raising=False)
    monkeypatch.delenv("ORCH_COMPARATIVE_TILT_FLOOR", raising=False)

    # Completed 6-hour period ending 1h before as_of: 2 hours each of ok, warn, shed for both pools.
    span = 6 * 3600
    start, end = float(as_of - 3600 - span), float(as_of - 3600)
    for pool in pacing.PACING_POOLS:
        (polls / f"{pool}-usage.ndjson").write_text(
            "".join(
                json.dumps(_poll_row(pool, t, 40, end)) + "\n"
                for t in range(int(start), int(end), pacing.POLL_TICK_SECONDS)
            )
        )
    (tmp_path / "rate-limit-incidents.ndjson").write_text("")

    lo, hi = pacing.pass_bounds(0.15)
    base_pace = dict(
        period_start=start,
        period_end=end,
        used_fraction=(lo + hi) / 2,
        effective_reserve=0.15,
        stale=False,
    )
    # Derive the warn routing weight through pacing.evaluate() (banked-reset warn where uncapped
    # target_routing_weight is 1.0) so this end-to-end replay exercises pacing.evaluate() ->
    # router._pacing_choice() -> feature_goals.py:pacing_share().
    eval_start = float(as_of - pacing.PERIOD_SECONDS)
    eval_now = eval_start + 4 * pacing.DAY_SECONDS
    eval_samples = [
        {"ts": eval_now - 6 * 3600, "used_fraction": 0.56 - 0.14 / 4, "source": "poll"},
        {"ts": eval_now - 3 * 3600, "used_fraction": 0.56 - 0.14 / 8, "source": "poll"},
        {"ts": eval_now, "used_fraction": 0.56, "source": "poll"},
    ]
    eval_resets = [{"expires": eval_start + 10 * pacing.DAY_SECONDS}]
    evaluated_warn_weights = {}
    for pool in pacing.PACING_POOLS:
        evaluated = pacing.evaluate(
            pool,
            now=eval_now,
            used_fraction=0.56,
            period_start=eval_start,
            period_end=eval_start + pacing.PERIOD_SECONDS,
            resets=eval_resets,
            samples=eval_samples,
            source="poll",
            source_ts=eval_now,
        )
        assert evaluated["state"] == "warn", evaluated["reason"]
        assert evaluated["target_routing_weight"] == 1.0, evaluated["reason"]
        evaluated_warn_weights[pool] = evaluated["routing_weight"]

    learned = {
        "codex": {"posterior": 0.75, "score": 0.75},
        "claude": {"posterior": 0.75, "score": 0.75},
        "cursor": {"posterior": 0.50, "score": 0.50},
        "muse": {"posterior": 0.60, "score": 0.60},
    }
    # Hour schedule: (codex_state, claude_state, cursor_state, lp_tilt_winner).
    # Hours 2-5 stress warn steering: LP tilt favors the warn pool, peer pacing pool is shed,
    # and hours 3-4 also shed cursor so ok late seat muse must join the draw.
    schedule = [
        ("ok", "ok", "ok", "codex"),
        ("ok", "ok", "ok", "claude"),
        ("warn", "shed", "ok", "codex"),
        ("shed", "warn", "shed", "claude"),
        ("warn", "shed", "shed", "codex"),
        ("shed", "warn", "ok", "claude"),
    ]
    rng = random.Random(1045)
    rows = []
    for hour, (codex_st, claude_st, cursor_st, lp_winner) in enumerate(schedule):
        t = int(start) + hour * pacing.SNAPSHOT_TICK_SECONDS
        (tmp_path / router.ROUTE_WEIGHTS_EXPORT_NAME).write_text(
            json.dumps(
                {
                    "comparative": {
                        "route_enabled": True,
                        "assignment": {"implement": {lp_winner: 200.0}},
                    }
                }
            ),
            encoding="utf-8",
        )
        router._COMPARATIVE_EXPORT_CACHE.clear()
        codex_weights = {"ok": 1.0, "warn": evaluated_warn_weights["codex"], "shed": 0.0}
        claude_weights = {"ok": 1.0, "warn": evaluated_warn_weights["claude"], "shed": 0.0}
        snap_agents = {
            "codex": {
                "state": codex_st,
                "pacing": dict(base_pace, state=codex_st, routing_weight=codex_weights[codex_st]),
            },
            "claude": {
                "state": claude_st,
                "pacing": dict(
                    base_pace, state=claude_st, routing_weight=claude_weights[claude_st]
                ),
            },
            "cursor": {"state": cursor_st},
            "muse": {"state": "ok"},
        }
        rows.append({"event": "pacing_snapshot", "ts": t, "agents": snap_agents})
        cap = {"agents": snap_agents}
        for n in range(60):
            picked = router.select_agent(
                "implement",
                cap,
                only={"codex", "claude", "cursor", "muse"},
                learned=learned,
                exploration_rate=0.0,
                rng=rng,
                simulate=True,
            )
            assert picked is not None
            rows.append(
                {
                    "event": "start",
                    "agent": picked["agent"],
                    "count": 1,
                    "ts": t + 50 * 60 + n,
                }
            )
    _write(tmp_path, rows)

    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G3")
    measured = fg.pacing_share(as_of)
    assert measured == fg.measure(goal, as_of)
    assert measured.as_of == as_of
    assert measured.evidence_class == pacing_usage.PASS_EVIDENCE
    assert measured.value == 1.0, measured.reason
    assert fg._state(goal, asdict(measured), [], as_of) == "ok"

    shares = pass3_pool_shares_from_reason(measured.reason)
    # Independently calculate ok/warn/shed dispatch shares from the raw capacity-ledger rows
    # and confirm they match what feature_goals.py:pacing_share reported.
    raw_snapshots = [r for r in rows if r["event"] == "pacing_snapshot"]
    independent: dict[str, dict[str, float]] = {}
    for pool in pacing.PACING_POOLS:
        counts = {state: [0, 0] for state in ("ok", "warn", "shed")}
        for event in (r for r in rows if r["event"] == "start"):
            snap = max((s for s in raw_snapshots if s["ts"] <= event["ts"]), key=lambda s: s["ts"])
            st = snap["agents"][pool]["pacing"]["state"]
            counts[st][0] += int(event["agent"] == pool)
            counts[st][1] += 1
        independent[pool] = {st: hits / total for st, (hits, total) in counts.items()}
        for st in ("ok", "warn", "shed"):
            assert shares[pool][st] == pytest.approx(independent[pool][st], abs=1e-3), (
                pool,
                st,
                shares[pool],
                independent[pool],
            )

    print(
        json.dumps(
            {
                "as_of": as_of,
                "shares": shares,
                "independent": independent,
                "reason": measured.reason,
            },
            sort_keys=True,
        )
    )
    assert_pass3_warn_and_shed_halved_against_own_ok(tmp_path, as_of)
    for pool in pacing.PACING_POOLS:
        pool_shares = shares[pool]
        assert pool_shares["ok"] is not None and pool_shares["ok"] > 0.0
        assert pool_shares["warn"] is not None
        assert pool_shares["shed"] is not None
        assert pool_shares["warn"] <= pool_shares["ok"] / pacing.PASS_SHARE_MULTIPLIER, (
            pool,
            pool_shares,
        )
        assert pool_shares["shed"] <= pool_shares["ok"] / pacing.PASS_SHARE_MULTIPLIER, (
            pool,
            pool_shares,
        )
    assert "1798409199" in capsys.readouterr().out
