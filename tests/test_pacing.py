"""Offline pacing and consumption contracts with injected clocks/evidence."""

import copy
import json
import random

import pytest

import capacity
import pacing
import pacing_usage
import route_weights_export
import router

END = pacing.timestamp("2026-10-18T05:00:00Z")
START = END - pacing.PERIOD_SECONDS
SOURCE = "fixture-percent"


@pytest.fixture(autouse=True)
def isolated_polls(tmp_path, monkeypatch):
    monkeypatch.setattr(pacing_usage, "POLL_DIR", tmp_path / "polls")


@pytest.fixture
def poll_history(tmp_path):
    pacing_usage.POLL_DIR.mkdir()
    for pool in ("codex", "claude"):
        rows = []
        for ts in range(int(START), int(END), pacing.POLL_TICK_SECONDS):
            window = dict(used_percent=80, resets_at=END, window_minutes=10080, label="all models")
            rows.append(dict(ts=ts, **{"primary" if pool == "codex" else "weekly": window}))
        pacing_usage.append_rows(pacing_usage.POLL_DIR / f"{pool}-usage.ndjson", rows)


def resets(n=0):
    return [{"id": f"bank-{i}", "expires": "2026-11-16"} for i in range(n)]


def evaluate(day=1, u=0.6, n=0, samples=True, **kwargs):
    now = START + day * pacing.DAY_SECONDS
    data = (
        [
            dict(ts=t, used_fraction=u * (t - START) / (now - START), source=SOURCE)
            for t in (now - 6 * 3600, now - 3 * 3600, now)
        ]
        if samples
        else []
    )
    if isinstance(samples, list):
        data = samples
    args = dict(
        now=now,
        used_fraction=u,
        period_start=START,
        period_end=START + pacing.PERIOD_SECONDS,
        resets=resets(n),
        samples=data,
        source=SOURCE,
        source_ts=now,
    )
    args.update(kwargs)
    return pacing.evaluate("codex", **args)


def test_early_heavy_spend_sheds_without_resets():
    row = evaluate()
    assert row["projected_fraction"] == pytest.approx(4.2)
    assert row["state"] == "shed"
    assert "ũ=4.20" in row["reason"] and "clears in" in row["reason"]


def test_banked_resets_relieve_reserve_RESET_BOOST():
    row = evaluate(n=2)
    assert (
        row["effective_reserve"] == 0
    ), "RESET_BOOST must consume resets_available in reserve math"
    assert row["state"] == "warn", "RESET_BOOST banked resets must keep projected exhaustion warn"
    assert "oldest-expiring reset" in row["fyi"][0]
    # Also exercise an actual state difference induced by the reserve formula.
    assert evaluate(day=6, u=0.8)["state"] == "warn"
    assert evaluate(day=6, u=0.8, n=2)["state"] == "ok", "RESET_BOOST changes pacing state"


def test_late_heavy_spend_is_ok():
    row = evaluate(day=6)
    assert row["projected_fraction"] == pytest.approx(0.7)
    assert row["state"] == "ok"
    assert 1 - row["effective_reserve"] == 0.85


@pytest.mark.parametrize("u,state", [(0.2, "ok"), (0.3, "warn"), (0, "ok")])
def test_undefined_burn_schedule(u, state):
    row = evaluate(u=u, samples=False)
    assert row["burn_rate_per_day"] is None
    assert row["projected_fraction"] is None
    assert row["state"] == state


@pytest.mark.parametrize("n,expected", [(0, 0.15), (1, 0.075), (2, 0)])
def test_literal_reserve_formula(n, expected):
    assert pacing.effective_reserve(n) == pytest.approx(
        expected
    ), "RESET_BOOST literal revised formula"


def test_expired_and_consumed_resets_drop_out():
    entries = resets(2) + [
        {"expires": "2026-10-01"},
        {"expires": "2026-11-16", "consumed_at": START},
    ]
    assert len(pacing.active_resets(entries, START)) == 2
    assert len(pacing.active_resets(entries, pacing.timestamp("2026-11-17"))) == 0


def test_codex_reset_moves_period_claude_stays_fixed():
    now = START + 2 * pacing.DAY_SECONDS
    assert pacing.period("codex", now, start=START, reset_at=now) == (
        now,
        now + pacing.PERIOD_SECONDS,
    )
    assert pacing.period("claude", now, start=START, reset_at=now, end=END) == (
        START,
        END,
    )
    assert pacing.period("codex", now) is None


def test_weight_rate_ratio_endpoints_and_monotonicity():
    weights = [pacing.routing_weight(0.1, burn) for burn in (0, 0.05, 0.1, 0.2, 1)]
    assert weights == [1, 1, 1, 0.5, 0.1]
    assert pacing.routing_weight(0, 0.1) == 0


@pytest.mark.parametrize("u", [1, 1.2])
def test_exhaustion_overrides_banked_resets(u):
    assert evaluate(u=u, n=2)["state"] == "shed"


def test_429_latches_until_period_reset():
    now = START + pacing.DAY_SECONDS
    assert evaluate(u=0.01, exhausted_at=now)["state"] == "shed"
    assert evaluate(u=0.01, exhausted_at=START - 1)["state"] == "ok"
    assert evaluate(u=0.01, exhausted_at=now, used_fraction=None)["state"] == "shed"
    assert pacing.calibration_miss(1000, 0.8) == 800


def test_shed_drains_to_exact_print():
    first = evaluate()
    assert first["state"] == "shed"
    # The pool receives no dispatch. Fresh flat readings show measured zero burn.
    now = START + 2 * pacing.DAY_SECONDS
    row = evaluate(
        day=2,
        previous_state="shed",
        samples=[
            dict(ts=t, used_fraction=0.6, source=SOURCE)
            for t in (now - 6 * 3600, now - 3 * 3600, now)
        ],
    )
    assert row["burn_rate_per_day"] == 0
    assert row["state"] == "ok"
    assert "pool codex: ũ=0.60 ≤ 1−r_eff → ok" in row["fyi"]


def test_stale_and_missing_usage_are_visible():
    now = START + pacing.DAY_SECONDS
    stale = evaluate(source_ts=now - pacing.STALE_AFTER_SECONDS - 1)
    assert stale["stale"] is True and stale["state"] == "unknown"
    assert "stale" in stale["reason"]
    missing = evaluate(used_fraction=None, source="none")
    assert missing["used_fraction"] is None and missing["state"] == "unknown"
    unknown_resets = evaluate(resets=None)
    assert unknown_resets["resets_available"] is None
    assert "resets=unknown" in unknown_resets["fyi"][0]


def test_calibration_refuses_less_than_two_and_writes_evidence(tmp_path):
    output = tmp_path / "cap.json"
    incident = dict(
        agent="codex",
        category="quota",
        incident_id="a",
        ts=START + 100,
        extra=dict(weekly_tokens=1000, period_start=START),
    )
    ok, text = pacing_usage.calibrate([incident], [], output)
    assert ok is False and "at least 2" in text
    assert output.exists() is False
    second = {
        **incident,
        "incident_id": "b",
        "ts": START + 200,
        "extra": dict(weekly_tokens=1200, period_start=START),
    }
    ok, _ = pacing_usage.calibrate([incident, second], [], output)
    assert ok is True
    assert json.loads(output.read_text())["codex_weekly_token_cap"] == 1100
    assert len(json.loads(output.read_text())["evidence"]) == 2


def test_calibration_refuses_duplicate_or_shared_projection(tmp_path):
    r = dict(
        agent="codex",
        category="quota",
        incident_id="a",
        ts=START,
        extra=dict(projected_tokens=1000),
    )
    assert pacing_usage.calibrate([r, r], [], tmp_path / "cap.json")[0] is False


def cap_for(codex="shed", claude="ok", cw=0, aw=0.5):
    return {
        "agents": {
            "codex": dict(
                state=codex,
                pacing=dict(
                    state=codex, routing_weight=cw, projected_fraction=4.2, effective_reserve=0.15
                ),
            ),
            "claude": dict(
                state=claude,
                pacing=dict(
                    state=claude, routing_weight=aw, projected_fraction=0.4, effective_reserve=0.15
                ),
            ),
        }
    }


def pick(cap, **kwargs):
    return router.select_agent(
        "implement", cap, only={"codex", "claude"}, rng=random.Random(42), simulate=True, **kwargs
    )


def test_router_consumes_pacing_shed_loses_to_ok():
    result = pick(cap_for())
    assert result["agent"] == "claude"
    decision = result["pacing_decision"]
    assert decision["policy"] == "posterior*pacing"
    assert {r["agent"]: r["routing_weight"] for r in decision["candidates"]} == {
        "codex": 0,
        "claude": 0.5,
    }
    codex = next(r for r in decision["candidates"] if r["agent"] == "codex")
    assert codex["pacing"]["projected_fraction"] == 4.2


def test_shed_still_loses_to_ok_with_neutral_cursor():
    """Issue #891: shed-loses-to-ok stays intact when Cursor joins as neutral."""
    cap = cap_for()
    cap["agents"]["cursor"] = dict(state="ok")
    result = router.select_agent(
        "implement",
        cap,
        only={"codex", "claude", "cursor"},
        exploration_rate=0,
        rng=random.Random(42),
        simulate=True,
    )
    assert result["agent"] in {"claude", "cursor"}
    decision = result["pacing_decision"]
    assert decision["policy"] == "posterior*pacing"
    assert {r["agent"]: r["routing_weight"] for r in decision["candidates"]} == {
        "codex": 0.0,
        "claude": 0.5,
        "cursor": 1.0,
    }


def test_unmeasured_cursor_is_neutral_not_legacy():
    import rate_incidents

    cap = cap_for(codex="warn", cw=0.8)
    cap["agents"]["cursor"] = dict(state="ok")
    original = copy.deepcopy(cap)
    result = router.select_agent(
        "implement",
        cap,
        only={"codex", "cursor"},
        exploration_rate=0,
        rng=random.Random(42),
        simulate=True,
    )
    decision = result["pacing_decision"]
    assert decision["policy"] == "posterior*pacing"
    assert {r["agent"]: r["routing_weight"] for r in decision["candidates"]} == {
        "codex": pacing.WARN_WEIGHT_CAP,
        "cursor": 1.0,
    }
    cursor = next(r for r in decision["candidates"] if r["agent"] == "cursor")
    assert cursor["pacing"] is None
    assert "cursor" not in router.PACING_POOLS
    assert cap == original
    # Relay log token must stay numeric even when Cursor has no nested pacing reading.
    fields = rate_incidents.relay_log_fields_from_decision(decision, candidates="codex,cursor")
    assert fields["weights"] == f"codex:{pacing.WARN_WEIGHT_CAP:g},cursor:1"
    assert "unknown" not in fields["weights"]


def test_historical_warn_routing_weight_one_is_capped_for_g3_steering():
    """#1045: ledger rows may still show routing_weight 1.0 in warn; router must cap before sampling."""
    cap = cap_for(codex="warn", cw=1.0)
    cap["agents"]["cursor"] = dict(state="ok")
    result = router.select_agent(
        "implement",
        cap,
        only={"codex", "cursor"},
        exploration_rate=0,
        rng=random.Random(0),
        simulate=True,
    )
    weights = {r["agent"]: r["routing_weight"] for r in result["pacing_decision"]["candidates"]}
    assert weights["codex"] == pacing.WARN_WEIGHT_CAP


def test_unmeasured_cursor_is_sampled_beside_ok_codex():
    cap = cap_for(codex="ok", cw=1)
    cap["agents"]["cursor"] = dict(state="ok")
    chosen = {
        router.select_agent(
            "implement",
            cap,
            only={"codex", "cursor"},
            exploration_rate=0,
            rng=random.Random(seed),
            simulate=True,
        )["agent"]
        for seed in range(200)
    }
    assert chosen == {"codex", "cursor"}


def test_unmeasured_warn_drain_does_not_outrank_ok(monkeypatch):
    """Drain-urgent unmeasured warn must not steal an unmeasured-only stripped tier."""
    cap = cap_for(codex="ok", cw=1)
    cap["agents"]["cursor"] = dict(state="ok")
    cap["agents"]["vibe"] = dict(state="warn")
    monkeypatch.setattr(
        router, "_drain_urgency", lambda agent, _cap: -1.0 if agent == "vibe" else 0.0
    )
    chosen = set()
    for seed in range(50):
        result = router.select_agent(
            "implement",
            cap,
            only={"codex", "cursor", "vibe"},
            exploration_rate=0,
            rng=random.Random(seed),
            simulate=True,
        )
        chosen.add(result["agent"])
        decision = result["pacing_decision"]
        assert decision["policy"] == "posterior*pacing"
        assert {r["agent"]: r["routing_weight"] for r in decision["candidates"]} == {
            "codex": 1.0,
            "cursor": 1.0,
            "vibe": 1.0,
        }
    assert chosen == {"codex", "cursor"}
    assert "vibe" not in chosen


def test_all_shed_fails_toward_motion_best_posterior():
    result = pick(
        cap_for(claude="shed", aw=0),
        learned={
            "codex": {"posterior": 0.8, "score": 0.8},
            "claude": {"posterior": 0.9, "score": 0.9},
        },
    )
    assert result["agent"] == "claude"
    assert result["pacing_decision"]["policy"] == "fail-toward-motion"


def test_warn_zero_is_not_shed():
    result = pick(cap_for(claude="warn", aw=0))
    assert result["agent"] == "claude"
    assert result["pacing_decision"]["policy"] == "fallback-warn"


def test_router_weighted_probabilities_without_changing_posteriors():
    cap = cap_for(codex="ok", cw=0.25, aw=0.75)
    learned = {a: {"posterior": 0.8, "score": 0.8} for a in ("codex", "claude")}
    original = copy.deepcopy(learned)
    rng = random.Random(2)
    results = [
        router.select_agent(
            "implement",
            cap,
            only={"codex", "claude"},
            learned=learned,
            exploration_rate=0,
            rng=rng,
            simulate=True,
        )["agent"]
        for _ in range(1000)
    ]
    assert 700 < results.count("claude") < 800
    assert learned == original


def test_pacing_cannot_override_auth_failure():
    cap = cap_for(claude="shed", aw=0)
    cap["agents"]["claude"]["policy"] = "auth-failed"
    assert pick(cap)["agent"] == "codex"


def test_usage_claude_timestamp_and_zero(tmp_path):
    path = tmp_path / "claude.json"
    path.write_text(json.dumps({"samples": [{"t": START * 1000, "u": {"sd": 0}}]}))
    value = pacing_usage.usage("claude", START, {}, claude_path=path)
    assert value["used_fraction"] == 0
    assert value["ts"] == START
    assert value["source"].startswith("claude-desktop")


def test_weekly_shared_totals_not_attributed(tmp_path):
    path = tmp_path / "weekly-fixture.json"
    path.write_text(
        json.dumps(
            {
                "weekly": [
                    dict(
                        agent="all",
                        period="2026-10-12",
                        totalTokens=100,
                        metadata={"agents": ["claude", "codex"]},
                    )
                ]
            }
        )
    )
    assert pacing_usage.weekly_tokens(path, "codex") == []


def test_reset_loader_absence_expiry_and_unknown(tmp_path):
    path = tmp_path / "resets.json"
    data, lines = pacing_usage.reset_inventory(path, START)
    assert data == {} and "resets=unknown" in lines[0]
    path.write_text(json.dumps({"codex": [{"expires": "2026-01-01"}], "claude": []}))
    data, lines = pacing_usage.reset_inventory(path, START)
    assert len(pacing.active_resets(data["codex"], START)) == 0
    assert "expired" in lines[0]


def test_export_keeps_existing_keys_and_pacing():
    snapshot = cap_for()
    snapshot["generated_at"] = 123
    row = route_weights_export._capacity_block(snapshot)["codex"]
    assert row["observed_at"] == 123 and row["window"] == capacity.AGENTS["codex"]["window"]
    assert row["pacing"] == {**snapshot["agents"]["codex"]["pacing"], "burn_per_day": None}


def test_report_three_numbers_unmeasured(tmp_path):
    text = pacing_usage.report(tmp_path, now=START)
    for number in ("1 codex:", "1 claude:", "2:", "3:"):
        assert number in text
    assert "unmeasured — would need" in text
    assert "usage store + rate-limit ledger" in text


def test_integrate_samples_per_tick_and_source_staleness(tmp_path, monkeypatch):
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "resets.json")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "cap.json")
    monkeypatch.setattr(
        pacing_usage, "usage", lambda *a, **k: dict(used_fraction=0.1, ts=START, source=SOURCE)
    )
    agents = {a: dict(state="ok", reason="native") for a in ("codex", "claude")}
    pacing_usage.integrate(agents, now=START, handoff=tmp_path, record=True)
    samples = pacing_usage.read_rows(tmp_path / "pacing-usage-samples.ndjson")
    assert len(samples) == 2
    assert all("source" in r and "ts" in r for r in samples)
    assert len(pacing_usage.read_rows(tmp_path / "capacity-ledger.ndjson")) == 1
    pacing_usage.integrate(
        agents, now=START + pacing.CLAUDE_USAGE_MAX_AGE_SECONDS + 1, handoff=tmp_path
    )
    assert agents["claude"]["pacing"]["stale"] is True


def test_429_calibration_miss_consumed_and_cap_lowered(tmp_path):
    path = tmp_path / "calibration.json"
    path.write_text(json.dumps({"codex_weekly_token_cap": 1000}))
    snapshots = [
        dict(
            ts=START,
            agents={
                "codex": {
                    "pacing": dict(state="ok", used_fraction=0.8, stale=False, source="fixture")
                }
            },
        )
    ]
    incidents = [dict(incident_id="miss-1", ts=START + 30, agent="codex", category="quota")]
    lines = pacing_usage.calibration_misses(
        incidents, snapshots, handoff=tmp_path, calibration_path=path
    )
    assert "calibration miss" in lines[0]
    assert json.loads(path.read_text())["codex_weekly_token_cap"] == 800
    assert len(pacing_usage.read_rows(tmp_path / "pacing-calibration-misses.ndjson")) == 1
    assert (
        pacing_usage.calibration_misses(
            incidents, snapshots, handoff=tmp_path, calibration_path=path
        )
        == []
    )


def test_report_measured_zero_is_not_unmeasured(tmp_path, poll_history):
    # Complete snapshot coverage, a real empty incident ledger, and populations in
    # both states allow a measured zero to be represented and assessed.
    end = START + pacing.PERIOD_SECONDS
    rows = []
    for ts in range(int(START), int(end), pacing.TICK_SECONDS):
        codex_state = "ok" if ts < START + 3 * pacing.DAY_SECONDS else "warn"
        base = dict(
            used_fraction=0.8,
            projected_fraction=0.8,
            effective_reserve=0.15,
            period_start=START,
            period_end=end,
            source="fixture",
            ts=ts,
            stale=False,
        )
        rows.append(
            dict(
                ts=ts,
                event="pacing_snapshot",
                agents={
                    "codex": dict(
                        state=codex_state,
                        pacing=dict(base, state=codex_state),
                    ),
                    "claude": dict(state="ok", pacing=dict(base, state="ok")),
                },
            )
        )
    rows += [
        dict(ts=START + 100, event="start", agent="codex", count=1),
        dict(ts=START + 4 * pacing.DAY_SECONDS, event="start", agent="claude", count=1),
    ]
    pacing_usage.append_rows(tmp_path / "capacity-ledger.ndjson", rows)
    (tmp_path / "rate-limit-incidents.ndjson").write_text("")
    text = pacing_usage.report(tmp_path, now=end)
    assert "1 codex: u(T1)=0.800" in text
    assert "2: 0 incidents" in text
    # Two dispatches are under the per-side floor, so pass 3 is unmeasured, not a share (owner 2026-12-10: own-state cells).
    assert "3: unmeasured — 1 cell(s) unmeasured (codex/warn)" in text


def test_calibration_can_match_token_samples_without_existing_cap(tmp_path):
    incidents = [
        dict(agent="codex", incident_id=str(i), category="quota", ts=START + i) for i in (1, 2)
    ]
    samples = [
        dict(
            agent="codex",
            ts=START,
            source="ccusage-unscaled:weekly-agent-tokens",
            weekly_tokens=1000,
            period_start=START,
        )
    ]
    ok, _ = pacing_usage.calibrate(incidents, samples, tmp_path / "cap.json")
    assert ok is True


def test_unknown_samples_do_not_crash_next_tick(tmp_path, monkeypatch):
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "resets.json")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "cap.json")
    monkeypatch.setattr(
        pacing_usage, "usage", lambda *a, **k: dict(used_fraction=None, ts=None, source="none")
    )
    (tmp_path / "cap.json").write_text(json.dumps({"codex_period_start": START}))
    agents = {a: dict(state="ok", reason="native") for a in ("codex", "claude")}
    for tick in (START, START + pacing.TICK_SECONDS):
        pacing_usage.integrate(agents, now=tick, handoff=tmp_path, record=True)
    assert len(pacing_usage.read_rows(tmp_path / "pacing-usage-samples.ndjson")) == 4


def test_plan_all_shed_reaches_dispatch_assignment(monkeypatch):
    monkeypatch.setattr(router.claims, "active_claims", lambda: {})
    cap = cap_for(claude="shed", aw=0)
    cap.update(capacity.profile_capacity_snapshot(cap))
    result = router.plan(
        [dict(target="fixture/repo#668", task_type="implement", lane="opener")], cap, dry_run=True
    )
    assert len(result["assignments"]) == 1
    assert result["assignments"][0]["pacing_decision"]["policy"] == "fail-toward-motion"


def test_remote_reserved_warn_beats_shed():
    result = router.select_remote_agent("implement", cap_for(claude="warn", aw=0))
    assert result["agent"] == "claude"
    assert result["pacing_decision"]["policy"] == "fallback-warn"


def test_weighted_routing_respects_tick_load():
    cap = cap_for(codex="ok", cw=0.1, aw=1)
    result = pick(cap, load={"claude": router.PER_AGENT_TICK_CAP})
    assert result["agent"] == "codex"


@pytest.mark.parametrize("category,cleared", [("quota", True), (None, False)])
def test_consumed_reset_clears_only_dated_quota_marker(tmp_path, monkeypatch, category, cleared):
    now = START + 2 * pacing.DAY_SECONDS
    monkeypatch.setattr(capacity.time, "time", lambda: now)
    monkeypatch.setattr(capacity, "SHED_DIR", tmp_path / "shed")
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "resets.json")
    capacity.SHED_DIR.mkdir()
    marker = capacity.SHED_DIR / "codex"
    marker.write_text(
        json.dumps(
            dict(
                created_at=START,
                expires_at=now + 1000,
                category=category,
                incident_id="quota-before-reset",
            )
        )
    )
    pacing_usage.RESETS_FILE.write_text(
        json.dumps({"codex": [dict(expires="2026-11-16", consumed_at=now - 100)], "claude": []})
    )
    assert capacity._shed("codex") is (not cleared)
    assert marker.exists() is (not cleared)
    if cleared:
        monkeypatch.setattr(
            capacity,
            "_auth_health",
            lambda agent: dict(checked=True, authenticated=False, reason="expired credentials"),
        )
        state, _, meta = capacity.compute("codex", capacity.AGENTS["codex"], {})
        assert state == "shed" and meta["policy"] == "auth-failed"


def test_claude_reset_clears_exhaustion_without_moving_T1(tmp_path, monkeypatch):
    now = START + 2 * pacing.DAY_SECONDS
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "resets.json")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "cap.json")
    monkeypatch.setattr(
        pacing_usage,
        "usage",
        lambda *a, **k: dict(used_fraction=0.2, ts=now, source=SOURCE, period_end=END),
    )
    pacing_usage.RESETS_FILE.write_text(
        json.dumps({"codex": [], "claude": [dict(expires="2026-11-16", consumed_at=now - 1800)]})
    )
    pacing_usage.append_rows(
        tmp_path / "pacing-usage-samples.ndjson",
        [dict(agent="claude", ts=now - 3600, used_fraction=1, source=SOURCE)],
    )
    agents = {a: dict(state="ok", reason="native") for a in ("codex", "claude")}
    pacing_usage.integrate(agents, now=now, handoff=tmp_path)
    row = agents["claude"]["pacing"]
    assert row["state"] == "ok"
    assert row["period_end"] == END


def rollout_file(root, observations):
    path = root / "rollout-fixture.jsonl"
    path.write_text(
        "\n".join(
            json.dumps(
                dict(
                    timestamp=ts,
                    type="event_msg",
                    payload=dict(
                        type="token_count",
                        rate_limits=dict(
                            primary=dict(used_percent=percent, window_minutes=10080, resets_at=end)
                        ),
                    ),
                )
            )
            for ts, percent, end in observations
        )
        + "\n"
    )
    return path


@pytest.mark.parametrize("age,stale", [(0, False), (pacing.STALE_AFTER_SECONDS + 1, True)])
def test_codex_rollout_fresh_stale_and_sanitized(tmp_path, age, stale):
    end = START + pacing.PERIOD_SECONDS
    rollout_file(tmp_path, [(START, 35, end)])
    datum = pacing_usage.usage("codex", START + age, {}, sessions=tmp_path)
    assert datum["used_fraction"] == 0.35
    assert datum["ts"] == START
    assert datum["period_end"] == end
    assert datum["source"] == "codex-rollout:rate_limits.primary"
    assert set(datum) == {
        "used_fraction",
        "ts",
        "period_end",
        "source",
        "reset_events",
        "reset_signals",
        "short_used_fraction",
        "scan",
        "poll",
        "short_ts",
    }
    row = evaluate(
        now=START + age,
        period_start=START,
        period_end=end,
        source_ts=datum["ts"],
        used_fraction=datum["used_fraction"],
    )
    assert row["stale"] is stale


@pytest.mark.parametrize("percent,expected", [(100, "shed"), (0, "ok")])
def test_rollout_percent_drives_integrated_state(tmp_path, monkeypatch, percent, expected):
    monkeypatch.setattr(pacing_usage, "CODEX_SESSIONS", tmp_path)
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "resets.json")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "calibration.json")
    rollout_file(tmp_path, [(START, percent, START + pacing.PERIOD_SECONDS)])
    agents = {p: dict(state="ok", reason="native") for p in ("codex", "claude")}
    pacing_usage.integrate(agents, now=START, handoff=tmp_path)
    assert agents["codex"]["state"] == expected
    row = agents["codex"]["pacing"]
    assert row["burn_per_day"] == row["burn_rate_per_day"]
    assert {
        "state",
        "used_fraction",
        "allowed_fraction",
        "period_end",
        "resets_available",
    } <= row.keys()


def test_rollout_reset_moves_T0_and_debits_oldest_once(tmp_path, monkeypatch):
    monkeypatch.setattr(pacing_usage, "CODEX_SESSIONS", tmp_path)
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "resets.json")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "calibration.json")
    old_end = START + pacing.PERIOD_SECONDS
    now = START + 2 * pacing.DAY_SECONDS
    rollout_file(tmp_path, [(now - 1, 100, old_end), (now, 0, now + pacing.PERIOD_SECONDS)])
    inventory = dict(
        codex=[dict(id="later", expires="2026-11-16"), dict(id="first", expires="2026-11-01")],
        claude=[],
    )
    (tmp_path / "resets.json").write_text(json.dumps(inventory))
    for tick in (now, now + pacing.TICK_SECONDS):
        agents = {p: dict(state="ok", reason="native") for p in ("codex", "claude")}
        pacing_usage.integrate(agents, now=tick, handoff=tmp_path, record=True)
        assert agents["codex"]["pacing"]["period_start"] == now
        assert agents["codex"]["pacing"]["resets_available"] == 1
    stored = json.loads((tmp_path / "resets.json").read_text())
    assert stored["codex"][1]["consumed_at"] == now
    assert "consumed_at" not in stored["codex"][0]


@pytest.mark.parametrize("change", ["drop", "end"])
def test_rollout_reset_detected_from_each_signal(tmp_path, change):
    end = START + pacing.PERIOD_SECONDS
    rollout_file(
        tmp_path,
        [
            (START, 50, end),
            (START + 1, 0 if change == "drop" else 50, end + 10 if change == "end" else end),
        ],
    )
    datum = pacing_usage.codex_rollout_usage(tmp_path, START + 1)
    assert datum["reset_signals"] == [START + 1]
    assert datum["reset_events"] == []


def test_newer_measured_sample_drains_latched_shed():
    incident = START + pacing.DAY_SECONDS
    assert evaluate(u=0.01, exhausted_at=incident)["state"] == "shed"
    row = evaluate(day=2, u=0.01, exhausted_at=incident, previous_state="shed")
    assert row["state"] == "ok"
    assert row["projected_fraction"] == pytest.approx(0.035)
    assert f"pool codex: ũ={row['projected_fraction']:.2f} ≤ 1−r_eff → ok" in row["fyi"]
    stale = evaluate(day=2, u=0.01, exhausted_at=incident, source_ts=incident + 1)
    assert stale["state"] == "shed"


def test_drained_print_without_burn_projection():
    row = evaluate(u=0.01, samples=False, previous_state="shed")
    assert row["state"] == "ok"
    assert "pool codex: shed → ok (reset/rollover; ũ=unmeasured)" in row["fyi"]


def test_integrate_uncalibrated_codex_stale_claude_stay_routable(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "resets.json")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "calibration.json")
    monkeypatch.setattr(
        pacing_usage,
        "usage",
        lambda pool, *a, **k: dict(
            used_fraction=None if pool == "codex" else 0.37,
            ts=START - pacing.STALE_AFTER_SECONDS - 1,
            source="fixture",
        ),
    )
    agents = {p: dict(state="ok", reason="native") for p in ("codex", "claude")}
    pacing_usage.integrate(agents, now=START, handoff=tmp_path)
    assert all(a["state"] == "ok" and a["pacing"]["state"] == "unknown" for a in agents.values())
    assert all("pacing.state=unknown" in a["reason"] for a in agents.values())
    monkeypatch.setattr(capacity, "build", lambda: dict(agents=agents))
    monkeypatch.setattr(router, "learned_ranks", lambda: {})
    assert capacity.main(["pick-agent", "--candidates", "codex,claude"]) == 0
    assert capsys.readouterr().out.strip() in agents


@pytest.mark.parametrize(
    "legacy,paced,expected",
    [("warn", "ok", "warn"), ("shed", "ok", "shed"), ("ok", "warn", "warn")],
)
def test_integrate_only_worsens_native_states(tmp_path, monkeypatch, legacy, paced, expected):
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "absent")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "calibration.json")
    monkeypatch.setattr(
        pacing_usage, "usage", lambda *a, **k: dict(used_fraction=0.01, ts=START, source=SOURCE)
    )
    monkeypatch.setattr(
        pacing,
        "evaluate",
        lambda *a, **k: dict(
            state=paced,
            reason="fixture",
            fyi=[],
            span_h=None,
            confidence=None,
            effective_projected_fraction=None,
            previous_routing_weight=None,
            **dict.fromkeys(
                (
                    "capacity_budget",
                    "n_usable",
                    "sustainable_rate_per_hour",
                    "burn_short_per_hour",
                    "burn_period_per_hour",
                    "burn_effective_per_hour",
                    "target_routing_weight",
                )
            ),
        ),
    )
    agents = {p: dict(state=legacy, reason="native") for p in ("codex", "claude")}
    pacing_usage.integrate(agents, now=START, handoff=tmp_path)
    assert all(a["state"] == expected for a in agents.values())


def test_all_unknown_pacing_matches_legacy_including_exploration():
    cap = {"agents": {a: dict(state="ok") for a in ("codex", "claude", "cursor", "vibe", "gemini")}}
    unknown = copy.deepcopy(cap)
    for row in unknown["agents"].values():
        row["pacing"] = dict(state="unknown", routing_weight=None)
    for seed in range(30):
        args = dict(simulate=True, exploration_rate=0.2)
        before = router.select_agent("implement", cap, rng=random.Random(seed), **args)
        after = router.select_agent("implement", unknown, rng=random.Random(seed), **args)
        assert before == after


@pytest.mark.parametrize("field", ["late", "policy", "drain"])
def test_measured_weight_preserves_policy_tiers(monkeypatch, field):
    cap = cap_for(codex="ok", cw=1, aw=0.01)
    if field == "late":
        monkeypatch.setitem(router._ROUTE_TABLE_TYPED["implement"]["agents"][1], "late", True)
    elif field == "policy":
        monkeypatch.setattr(
            router, "_capacity_policy_bias", lambda task, agent, cap: int(agent == "codex")
        )
    else:
        monkeypatch.setattr(router, "_drain_urgency", lambda agent, cap: int(agent == "codex"))
    assert pick(cap, exploration_rate=0)["agent"] == "claude"


def test_unmeasured_claude_stays_reserved(monkeypatch):
    monkeypatch.setattr(router, "_exploration_rate", lambda *a: 0)
    cap = cap_for(codex="ok", cw=0.5, aw=None)
    cap["agents"]["claude"]["pacing"]["state"] = "unknown"
    assert router.select_remote_agent("implement", cap)["agent"] == "codex"


@pytest.mark.parametrize("unmeasured", [False, True])
def test_pick_agent_cli_injected_capacity(monkeypatch, capsys, unmeasured):
    cap = cap_for(codex="ok", cw=0.5)
    if unmeasured:
        for a in cap["agents"].values():
            a["pacing"] = dict(state="unknown", routing_weight=None)
    monkeypatch.setattr(capacity, "build", lambda: cap)
    monkeypatch.setattr(router, "learned_ranks", lambda: {})
    assert capacity.main(["pick-agent", "--candidates", "codex,claude"]) == 0
    assert capsys.readouterr().out.strip() in cap["agents"]


def test_calibration_refusal_counts_every_missing_kind(tmp_path):
    a = dict(agent="codex", category="quota", incident_id="a", ts=START)
    ok, text = pacing_usage.calibrate([a, a, {**a, "incident_id": None}], [], tmp_path / "cap.json")
    assert not ok
    for expected in ("seen=3", "unmatched=2", "duplicate=1", "no_weekly_tokens=1"):
        assert expected in text


def test_export_ignores_volatile_pacing_but_publishes_capacity_changes():
    base = dict(capacity=route_weights_export._capacity_block(cap_for()))
    other = copy.deepcopy(base)
    pace = other["capacity"]["codex"]["pacing"]
    pace.update(ts=1, reason="tick", burn_rate_per_day=0.5, burn_per_day=0.5, fyi=["tick"])
    assert route_weights_export._semantic_for_compare(
        base
    ) == route_weights_export._semantic_for_compare(other)
    # The published pool state is the damped trigger; pacing.state alone is diagnostic.
    pace["state"] = "ok"
    assert route_weights_export._semantic_for_compare(
        base
    ) == route_weights_export._semantic_for_compare(other)
    other["capacity"]["codex"]["state"] = "ok"
    assert route_weights_export._semantic_for_compare(
        base
    ) != route_weights_export._semantic_for_compare(other)


@pytest.mark.parametrize("missing,noncodex", [(False, False), (True, True)])
def test_report_zero_share_and_missing_tick_are_unmeasured(
    tmp_path, missing, noncodex, poll_history
):
    end = START + pacing.PERIOD_SECONDS
    rows = [
        dict(
            ts=t,
            event="pacing_snapshot",
            agents=dict(
                claude=dict(state="ok"),
                codex=dict(
                    state="ok" if t < START + pacing.DAY_SECONDS else "warn",
                    pacing=dict(period_start=START, period_end=end),
                ),
            ),
        )
        for t in range(int(START), int(end), pacing.TICK_SECONDS)
    ]
    if missing:
        rows.pop(100)
        for pool in ("codex", "claude"):
            path = pacing_usage.POLL_DIR / f"{pool}-usage.ndjson"
            polls = pacing_usage.read_rows(path)
            del polls[100:104]  # Leave a gap beyond the shared 1800-second allowance.
            path.write_text("".join(json.dumps(r) + "\n" for r in polls))
    rows += [
        dict(ts=START + 10, event="start", agent="codex", count=1),
        dict(
            ts=START + 2 * pacing.DAY_SECONDS,
            event="start",
            agent="claude" if noncodex else "codex",
            count=1,
        ),
    ]
    pacing_usage.append_rows(tmp_path / "capacity-ledger.ndjson", rows)
    (tmp_path / "rate-limit-incidents.ndjson").write_text("")
    text = pacing_usage.report(tmp_path, now=end)
    assert f"coverage={1007 if missing else 1008}/1008 ticks" in text
    # Owner 2026-11-24 (#1045): with one or two dispatches every pool is under the per-side floor, gap or not;
    # the gap case with enough dispatches is test_share_is_measured_through_a_poll_gap_when_every_dispatch_is_classified.
    assert "3: unmeasured — 2 cell(s) unmeasured (codex/warn, claude)" in text
    assert "claude unmeasured (no completed pool periods)" in text
    assert "codex ok 1/1=1.000; warn " in text  # the per-pool counts still print


@pytest.mark.parametrize(
    "category,age,used,clears",
    [
        ("quota", 0, 0.37, True),
        ("capacity", 0, 0.37, True),
        ("auth", 0, 0.37, False),
        ("quota", 1801, 0.37, True),
        ("quota", 7201, 0.37, False),
        ("quota", 0, 1, False),
    ],
)
def test_fresh_weekly_usage_releases_only_dated_quota_hold(
    tmp_path, monkeypatch, category, age, used, clears
):
    now = START + 2 * pacing.DAY_SECONDS
    marker = tmp_path / "claude"
    marker.write_text(json.dumps(dict(created_at=START, expires_at=now + 3600, category=category)))
    monkeypatch.setattr(capacity, "SHED_DIR", tmp_path)
    monkeypatch.setattr(capacity.time, "time", lambda: now)
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "absent")
    monkeypatch.setattr(
        pacing_usage,
        "usage",
        # The short window is polled independently and stays fresh as weekly usage ages.
        lambda *a, **k: dict(
            used_fraction=used, short_used_fraction=0.2, ts=now - age, short_ts=now
        ),
    )
    assert capacity._shed("claude") is not clears
    assert marker.exists() is not clears


def test_each_test_takes_its_own_incident_lock(tmp_path):
    """conftest's `isolate_incident_lock`: the shared lock in the handoff folder never reaches a
    test, so another xdist worker's (or a live lane's) hold cannot make `_shed` read a released
    seat as still shed."""
    import rate_incidents

    assert rate_incidents.LOCK_FILE == tmp_path / "rate-limit-incidents.ndjson.lock"
    assert rate_incidents.LOCK_FILE != rate_incidents.HANDOFF / "rate-limit-incidents.ndjson.lock"


@pytest.mark.parametrize("shift,scheduled", [(3, False), (pacing.PERIOD_SECONDS, True)])
def test_reset_jitter_and_scheduled_rollover_preserve_bank(tmp_path, shift, scheduled):
    end = START + pacing.PERIOD_SECONDS
    now = end if scheduled else START + 100
    rollout_file(tmp_path, [(now - 1, 50, end), (now, 49, end + shift)])
    datum = pacing_usage.codex_rollout_usage(tmp_path, now)
    assert datum["reset_signals"] == [now]
    assert datum["reset_events"] == []
    inventory = dict(codex=resets(1))
    pacing_usage.consume_detected_resets(inventory, datum, now=now, record=False)
    assert len(pacing.active_resets(inventory["codex"], now)) == 1


def test_export_schedule_and_weight_drift_wait_for_regular_cadence():
    base = dict(capacity=route_weights_export._capacity_block(cap_for()))
    other = copy.deepcopy(base)
    other["capacity"]["codex"]["pacing"].update(
        allowed_fraction=0.3, projected_fraction=0.4, routing_weight=0.1
    )
    assert route_weights_export._semantic_for_compare(
        base
    ) == route_weights_export._semantic_for_compare(other)
    other["capacity"]["codex"]["pacing"]["used_fraction"] = 0.2
    assert route_weights_export._semantic_for_compare(
        base
    ) == route_weights_export._semantic_for_compare(other)

    # A real period rollover still triggers, without waiting for the refresh floor.
    other["capacity"]["codex"]["pacing"]["period_end"] = START + pacing.PERIOD_SECONDS
    assert route_weights_export._semantic_for_compare(
        base
    ) != route_weights_export._semantic_for_compare(other)


@pytest.mark.parametrize("leader", ["claude", "cursor", "vibe", "gemini"])
def test_measured_codex_keeps_nonpacing_exploration_shares(monkeypatch, leader):
    agents = ("claude", "cursor", "codex", "vibe", "gemini")
    posteriors = dict(zip(agents, (0.766, 0.776, 0.612, 0.641, 0.561)))
    learned = {
        a: dict(rank=i, posterior=posteriors[a], n_obs=100)
        for i, a in enumerate([leader] + [a for a in agents if a != leader])
    }
    cap = {"agents": {a: dict(state="ok") for a in agents}}
    measured = copy.deepcopy(cap)
    measured["agents"]["codex"]["pacing"] = dict(state="ok", routing_weight=0.918)
    # Isolate the learned tier from host model and native drain configuration.
    monkeypatch.setattr(router.execution_profiles, "profiles_for_agent", lambda *a, **k: [])
    monkeypatch.setattr(router, "_capacity_policy_bias", lambda *a: 0)
    monkeypatch.setattr(router, "_drain_urgency", lambda *a: 0)
    for entry in router._ROUTE_TABLE_TYPED["implement"]["agents"]:
        monkeypatch.setitem(entry, "late", False)
    before = {a: 0 for a in agents}
    after = {a: 0 for a in agents}
    exploited = {a: 0 for a in agents}
    for seed in range(2000):
        args = dict(
            learned=learned, exploration_rate=0.2, exploration_mode="epsilon-greedy", simulate=True
        )
        old = router.select_agent("implement", cap, rng=random.Random(seed), **args)
        new = router.select_agent("implement", measured, rng=random.Random(seed), **args)
        # Neutral participation intentionally changes exploitation shares. The
        # independent exploration draw must still choose the same challenger.
        assert old["exploration"] == new["exploration"]
        if old["exploration"]:
            before[old["agent"]] += 1
            after[new["agent"]] += 1
        else:
            exploited[new["agent"]] += 1
    assert sum(before.values()) > 0
    assert after == before
    if leader == "claude":
        share = exploited["claude"] / (exploited["claude"] + exploited["codex"])
        assert share == pytest.approx(0.766 / (0.766 + 0.612 * 0.918), abs=0.04)


@pytest.mark.parametrize("pool", ["claude", "codex"])
@pytest.mark.parametrize("short,clears", [(None, False), (1, False), (0.2, True)])
def test_marker_requires_short_window_headroom(tmp_path, monkeypatch, capsys, pool, short, clears):
    now = START + pacing.DAY_SECONDS
    marker = tmp_path / pool
    marker.write_text(
        json.dumps(dict(created_at=now - 100, expires_at=now + 3600, category="quota"))
    )
    monkeypatch.setattr(capacity, "SHED_DIR", tmp_path)
    monkeypatch.setattr(capacity.time, "time", lambda: now)
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "absent")
    monkeypatch.setattr(
        pacing_usage,
        "usage",
        lambda *a, **k: dict(used_fraction=0.37, short_used_fraction=short, ts=now),
    )
    assert capacity._shed(pool) is not clears
    assert marker.exists() is not clears
    if not clears:
        printed = capsys.readouterr().err
        assert "marker age=100s" in printed and "short-window u=" in printed
        assert "cooldown in 3600s" in printed and "post-incident" in printed


@pytest.mark.parametrize("short", [0, 100, None])
def test_claude_short_window_source(tmp_path, short):
    path = tmp_path / "claude.json"
    path.write_text(json.dumps(dict(samples=[dict(t=START * 1000, u=dict(sd=37, fh=short))])))
    row = pacing_usage.usage("claude", START, {}, claude_path=path)
    assert row["short_used_fraction"] == (short / 100 if short is not None else None)


@pytest.mark.parametrize("window,short", [(300, 0), (300, 100), (10080, 100)])
def test_codex_short_window_source(tmp_path, window, short):
    path = rollout_file(tmp_path, [(START, 37, START + pacing.PERIOD_SECONDS)])
    event = json.loads(path.read_text())
    event["payload"]["rate_limits"]["secondary"] = dict(window_minutes=window, used_percent=short)
    path.write_text(json.dumps(event) + "\n")
    row = pacing_usage.usage("codex", START, {}, sessions=tmp_path)
    assert row["short_used_fraction"] == (short / 100 if window == 300 else None)


def test_rollout_cache_append_partial_and_replacement(tmp_path):
    end = START + pacing.PERIOD_SECONDS
    path = rollout_file(tmp_path, [(START, 100, end)])
    first = pacing_usage.codex_rollout_usage(tmp_path, START)
    warm = pacing_usage.codex_rollout_usage(tmp_path, START)
    assert warm["scan"]["files_read"] == 0
    assert warm["scan"]["files_cached"] == 1
    event = json.loads(path.read_text())
    event.update(timestamp=START + 1)
    event["payload"]["rate_limits"]["primary"].update(used_percent=0, resets_at=end + 3600)
    line = json.dumps(event)
    with path.open("a") as stream:
        stream.write(line[:50])
    partial = pacing_usage.codex_rollout_usage(tmp_path, START + 1)
    assert partial["ts"] == first["ts"]
    with path.open("a") as stream:
        stream.write(line[50:] + "\n")
    appended = pacing_usage.codex_rollout_usage(tmp_path, START + 1)
    assert appended["used_fraction"] == 0
    assert appended["reset_events"] == [START + 1]
    assert appended["scan"]["bytes_read"] == len(line[50:]) + 51
    # A different clock cannot make a future cached event current.
    assert pacing_usage.codex_rollout_usage(tmp_path, START)["ts"] == START
    rollout_file(tmp_path, [(START + 2, 50, end)])
    replaced = pacing_usage.codex_rollout_usage(tmp_path, START + 2)
    assert replaced["used_fraction"] == 0.5 and not replaced["reset_events"]


def test_build_reuses_usage_in_marker_and_pacing(tmp_path, monkeypatch):
    now = START + pacing.DAY_SECONDS
    (tmp_path / "codex").write_text(
        json.dumps(dict(created_at=now - 100, expires_at=now + 3600, category="quota"))
    )
    monkeypatch.setattr(capacity, "SHED_DIR", tmp_path)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    monkeypatch.setattr(capacity.time, "time", lambda: now)
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "absent")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "calibration.json")
    pacing_usage.CALIBRATION_FILE.write_text(json.dumps(dict(codex_period_start=START)))
    pacing_usage.RESETS_FILE.write_text(
        json.dumps(dict(codex=[dict(expires="2026-11-16", consumed_at=now - 1000)], claude=[]))
    )
    calls = []

    def usage(pool, clock, calibration, **k):
        calls.append(pool)
        if pool == "codex":
            assert calibration["codex_period_start"] == now - 1000
        return dict(used_fraction=0.1, short_used_fraction=1, ts=now, source=SOURCE)

    monkeypatch.setattr(pacing_usage, "usage", usage)

    def compute(agent, *a):
        return ("shed" if capacity._shed(agent) else "ok"), "fixture", {}

    monkeypatch.setattr(capacity, "compute", compute)
    monkeypatch.setattr(capacity, "_tier_models", lambda *a: {})
    monkeypatch.setattr(capacity, "_tier_ceiling", lambda *a: None)
    monkeypatch.setattr(capacity, "_auth_health", lambda *a: {})
    monkeypatch.setattr(capacity, "profile_capacity_snapshot", lambda *a, **k: {})
    monkeypatch.setattr(capacity, "profile_pool_usage_from_ledger", lambda: {})
    assert capacity.build(ccusage_block={})["agents"]["codex"]["state"] == "shed"
    assert calls == ["codex", "claude"]
    assert capacity._BUILD_PACING_USAGE.get() is None


def test_report_zero_constrained_positive_baseline_is_fail(tmp_path, poll_history):
    end = START + pacing.PERIOD_SECONDS
    pacing_usage.append_rows(
        tmp_path / "capacity-ledger.ndjson",
        [
            dict(
                ts=t,
                event="pacing_snapshot",
                agents=dict(
                    claude=dict(state="ok"),
                    codex=dict(
                        state="ok" if t < START + pacing.DAY_SECONDS else "warn",
                        pacing=dict(period_start=START, period_end=end),
                    ),
                ),
            )
            for t in range(int(START), int(end), pacing.TICK_SECONDS)
        ]
        # Owner 2026-11-24 (#1045): enough dispatches on both sides to clear the floor; codex's own share RISES
        # from 0 (codex ok) to 1 (codex warn), the wrong direction.
        + [dict(ts=START + 10 + n, event="start", agent="claude", count=1) for n in range(100)]
        + [
            dict(ts=START + 2 * pacing.DAY_SECONDS + n, event="start", agent="codex", count=1)
            for n in range(100)
        ],
    )
    line = next(
        line
        for line in pacing_usage.report(tmp_path, now=end).splitlines()
        if line.startswith("3:")
    )
    assert (
        "codex ok 0/100=0.000; warn 100/100=1.000 FAIL; shed none" in line
        and line.count("FAIL") == 2
    )
    assert not line.startswith("3: unmeasured")  # claude was never constrained: nothing to grade


def test_shed_to_warn_with_projection_prints_drain():
    row = evaluate(day=6, u=0.8, previous_state="shed")
    assert row["state"] == "warn"
    printed = " ".join(row["fyi"])
    assert "shed → warn" in printed and "ũ=" in printed and "1−r_eff=" in printed
    assert "fresh flat samples or reset" in printed


@pytest.mark.parametrize("weight", [0, 0.918])
def test_pacing_includes_neutral_nonpool_candidates(monkeypatch, weight):
    cap = {"agents": {a: dict(state="ok") for a in ("claude", "codex", "cursor", "vibe", "gemini")}}
    for a in ("codex", "claude"):
        cap["agents"][a]["pacing"] = dict(state="ok", routing_weight=weight)
    monkeypatch.setattr(router.execution_profiles, "profiles_for_agent", lambda *a, **k: [])
    row = router.select_agent(
        "implement", cap, exploration_rate=0, rng=random.Random(42), simulate=True
    )
    decision = row["pacing_decision"]
    assert decision["policy"] == "posterior*pacing"
    candidates = {r["agent"]: r for r in decision["candidates"]}
    # Gemini has no admissible execution profile in this fixture and stays out.
    assert "gemini" not in candidates
    for agent in ("cursor", "vibe"):
        assert candidates[agent]["routing_weight"] == 1.0
        assert candidates[agent]["pacing"] is None
    for agent in router.PACING_POOLS:
        assert candidates[agent]["routing_weight"] == weight
    if not weight:
        assert row["agent"] not in router.PACING_POOLS


# #698: history confidence, minimum evidence, reset boundaries and tick damping.
def observations(times, values):
    return [dict(ts=t, used_fraction=u, source=SOURCE) for t, u in zip(times, values)]


def test_two_samples_minutes_apart_in_fresh_week():
    now = START + 20 * 60
    row = evaluate(
        now=now,
        u=0.11,
        source_ts=now,
        samples=observations([now - 5 * 60, now], [0.10, 0.11]),
    )
    assert row["span_h"] == pytest.approx(5 / 60)
    assert row["confidence"] == pytest.approx((5 / 60) / pacing.BURN_WINDOW_HOURS)
    assert row["burn_rate_per_day"] is None
    assert row["projected_fraction"] is None
    assert row["effective_projected_fraction"] is None
    assert row["state"] == "warn"  # 0.11 exceeds the unchanged early schedule band.
    assert row["target_routing_weight"] >= 0.5
    assert row["routing_weight"] == pacing.WARN_WEIGHT_CAP
    # Below the literal schedule threshold, the same cold start is ok.
    row = evaluate(
        now=now,
        u=0.10,
        source_ts=now,
        samples=observations([now - 5 * 60, now], [0.09, 0.10]),
    )
    assert row["state"] == "ok" and row["routing_weight"] >= 0.75


def test_short_span_projection_is_confidence_damped():
    now = START + 3600
    row = evaluate(
        now=now,
        u=0.10,
        source_ts=now,
        samples=observations([START, START + 1800, now], [0.08, 0.09, 0.10]),
    )
    assert row["span_h"] == 1
    assert row["confidence"] == pytest.approx(1 / pacing.BURN_WINDOW_HOURS)
    assert row["burn_rate_per_day"] == pytest.approx(0.48)
    assert row["projected_fraction"] == pytest.approx(3.44)
    assert row["effective_projected_fraction"] == pytest.approx(0.10 + 3.34 / 6)
    assert row["state"] == "ok"  # Partial confidence uses the schedule, not projection.
    assert row["routing_weight"] == 0.75  # Starts from 1, cannot drop by more than .25.


@pytest.mark.parametrize("n,state", [(0, "shed"), (1, "warn")])
def test_six_hours_at_point_six_per_day_restores_full_projection(n, state):
    row = evaluate(n=n)
    assert row["span_h"] == pacing.BURN_WINDOW_HOURS
    assert row["confidence"] == 1
    assert row["burn_rate_per_day"] == pytest.approx(0.6)
    assert row["projected_fraction"] == pytest.approx(4.2)
    assert row["effective_projected_fraction"] == row["projected_fraction"]
    assert row["state"] == state


@pytest.mark.parametrize(
    "offsets,values,span",
    [
        ([0], [0.1], 0),
        ([-7200, 0], [0.08, 0.1], 2),
        ([-1800, -900, 0], [0.08, 0.09, 0.1], 0.5),
        ([-7200, -7200, 0], [0.08, 0.08, 0.1], 2),
    ],
)
def test_minimum_sample_rule_counts_distinct_observations(offsets, values, span):
    now = START + pacing.DAY_SECONDS
    row = evaluate(u=0.1, samples=observations([now + t for t in offsets], values))
    assert row["span_h"] == span
    assert row["burn_rate_per_day"] is None
    assert row["state"] == "ok"
    assert row["routing_weight"] == pytest.approx(1.0)


def test_burn_window_keeps_anchor_excludes_future_other_source_and_prior_period():
    now = START + pacing.DAY_SECONDS
    data = observations([now - 3600, now - 1800, now], [0.08, 0.09, 0.1])
    data += observations([START - 1, now - 6 * 3600 - 1, now + 1], [0, 0, 1])
    data += [dict(ts=now - 6 * 3600, used_fraction=0.9, source="other")]
    row = evaluate(u=0.1, samples=data)
    assert row["span_h"] == 6 and row["confidence"] == 1
    # Anchor interval: .08 / 18001s * 86400 = .3839786679/day;
    # next two intervals: .01 / 1800s * 86400 = .48/day each.
    # Clipped EWMA masses are exp(-1/6)-exp(-1) and 1-exp(-1/6):
    # (.3839786679*.4786022837 + .48*.1535182751) / .6321205588
    # = .4072986328160915/day (future/other-source/prior-period rows excluded).
    assert row["burn_rate_per_day"] == pytest.approx(0.4072986328160915)
    # One anchor plus one in-window observation still cannot meet the sample minimum.
    assert pacing.burn_rate(data[2:], now, START, source=SOURCE) is None


def test_usage_drop_restarts_span_even_with_unchanged_period():
    now = START + pacing.DAY_SECONDS
    data = observations(
        [now - 21600, now - 10800, now - 3600, now - 1800, now],
        [0.7, 0.8, 0.01, 0.02, 0.03],
    )
    row = evaluate(u=0.03, samples=data)
    assert row["span_h"] == 1 and row["confidence"] == pytest.approx(1 / 6)
    assert row["burn_rate_per_day"] == pytest.approx(0.48)
    assert row["state"] == "ok"


@pytest.mark.parametrize("prior,expected", [(1, 0.75), (0.75, 0.5), (0.5, 0.25), (0.25, 0)])
def test_tick_weight_drop_is_bounded(prior, expected):
    row = evaluate(u=0.97, previous_weight=prior)
    assert row["routing_weight"] == expected
    assert row["previous_routing_weight"] == prior


def test_tick_weight_recovery_is_bounded_but_exhaustion_is_immediate():
    row = evaluate(u=0.01, samples=False, previous_weight=0)
    assert row["routing_weight"] == 0.25
    for kwargs in (dict(u=1), dict(u=0.01, exhausted_at=START + pacing.DAY_SECONDS)):
        row = evaluate(previous_weight=1, **kwargs)
        assert row["state"] == "shed" and row["routing_weight"] == 0


@pytest.mark.parametrize("pool", ["codex", "claude"])
def test_reset_event_restarts_span_and_weight_without_usage_drop(tmp_path, monkeypatch, pool):
    now = START + pacing.DAY_SECONDS
    reset_at = now - 1800
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "resets.json")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "calibration.json")
    pacing_usage.RESETS_FILE.write_text(
        json.dumps(
            {p: [dict(expires="2026-11-16", consumed_at=reset_at)] for p in ("codex", "claude")}
        )
    )
    pacing_usage.CALIBRATION_FILE.write_text(
        json.dumps(dict(codex_period_start=START, claude_period_end=END))
    )
    samples = observations([now - 21600, now - 10800, reset_at], [0.07, 0.08, 0.09])
    pacing_usage.append_rows(
        tmp_path / "pacing-usage-samples.ndjson", [dict(agent=pool, **r) for r in samples]
    )
    prior = dict(
        period_start=START,
        period_end=START + pacing.PERIOD_SECONDS,
        source=SOURCE,
        ts=now - 3600,
        routing_weight=0,
        state="shed",
    )
    (tmp_path / "capacity.json").write_text(json.dumps(dict(agents={pool: dict(pacing=prior)})))
    usage = {p: dict(used_fraction=0.1, ts=now, source=SOURCE) for p in ("codex", "claude")}
    agents = {p: dict(state="ok", reason="native") for p in usage}
    pacing_usage.integrate(agents, now=now, handoff=tmp_path, usage_data=usage)
    row = {**agents[pool]["pacing"], **agents[pool]["pacing_diagnostics"]}
    assert row["span_h"] == 0.5 and row["burn_rate_per_day"] is None
    assert row["previous_routing_weight"] == 1
    assert row["routing_weight"] >= 0.75
    assert row["period_start"] == (reset_at if pool == "codex" else START)


def test_integrate_persists_previous_weight_and_report_fields(tmp_path, monkeypatch):
    now = START + pacing.DAY_SECONDS
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "resets.json")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "calibration.json")
    pacing_usage.RESETS_FILE.write_text(json.dumps(dict(codex=[], claude=[])))
    pacing_usage.CALIBRATION_FILE.write_text(json.dumps(dict(codex_period_start=START)))
    data = {p: dict(used_fraction=0.1, ts=now, source=SOURCE) for p in ("codex", "claude")}
    semantics = []
    for prior, expected in ((0, 0.25), (0.25, 0.5), (0.5, 0.75)):
        old = dict(
            period_start=START,
            period_end=START + pacing.PERIOD_SECONDS,
            source=SOURCE,
            ts=now - 900,
            routing_weight=prior,
        )
        (tmp_path / "capacity.json").write_text(
            json.dumps(dict(agents={p: dict(pacing=old) for p in data}))
        )
        agents = {p: dict(state="ok", reason="native") for p in data}
        pacing_usage.integrate(agents, now=now, handoff=tmp_path, usage_data=data, record=True)
        assert agents["codex"]["pacing"]["routing_weight"] == expected
        semantics.append(
            route_weights_export._semantic_for_compare(
                dict(capacity=route_weights_export._capacity_block(dict(agents=agents)))
            )
        )
        text = pacing_usage.report(tmp_path, now=now, current=dict(agents=agents))
        for field in ("span_h=0.0", "c=0.0", f"w_p_prev→w_p={prior:.3f}→{expected:.3f}"):
            assert field in text
    saved = pacing_usage.read_rows(tmp_path / "capacity-ledger.ndjson")[-1]
    assert saved["agents"]["codex"]["pacing"]["routing_weight"] == 0.75
    assert saved["agents"]["codex"]["pacing_diagnostics"]["span_h"] == 0
    assert all(
        value == semantics[0] for value in semantics
    ), "diagnostic drift must not republish exports"


def test_partial_confidence_schedule_warns_despite_flat_projection():
    now = START + pacing.DAY_SECONDS
    row = evaluate(
        u=0.6,
        previous_state="shed",
        samples=observations([now - 3600, now - 1800, now], [0.6, 0.6, 0.6]),
    )
    assert row["effective_projected_fraction"] == 0.6
    assert row["state"] == "warn"
    assert "schedule decides state" in " ".join(row["fyi"])
    assert "schedule decides state" in row["reason"]


# Round 4: sustainable spend, reset budget, and recovery from zero.
def live_pace(n, previous_weight=0):
    now = START + 5 * 3600
    return evaluate(
        now=now,
        source_ts=now,
        u=0.15,
        n=n,
        previous_weight=previous_weight,
        samples=observations([now - 7200, now - 3600, now], [0, 0.075, 0.15]),
    )


def test_repeated_fresh_short_history_ticks_protect_low_usage(tmp_path, monkeypatch):
    monkeypatch.setattr(pacing_usage, "RESETS_FILE", tmp_path / "resets.json")
    monkeypatch.setattr(pacing_usage, "CALIBRATION_FILE", tmp_path / "calibration.json")
    pacing_usage.CALIBRATION_FILE.write_text(
        json.dumps(dict(codex_period_start=START, claude_period_end=END))
    )
    for n in (0, 2):
        handoff = tmp_path / f"resets-{n}"
        handoff.mkdir()
        pacing_usage.RESETS_FILE.write_text(
            json.dumps({pool: resets(n) for pool in ("codex", "claude")})
        )
        prior = 1.0
        recovery_prior = 0.0
        weights = []
        data = observations([START + h * 3600 for h in (3, 4, 5)], [0, 0, 0.12])
        pacing_usage.append_rows(
            handoff / "pacing-usage-samples.ndjson",
            [dict(agent=pool, **sample) for pool in ("codex", "claude") for sample in data],
        )
        for tick in range(16):
            now = START + 5 * 3600 + tick * pacing.TICK_SECONDS
            if tick:
                data.extend(observations([now], [0.12]))
            row = evaluate(
                now=now,
                source_ts=now,
                u=0.12,
                n=n,
                previous_weight=prior,
                samples=data,
            )
            weight = row["routing_weight"]
            weights.append(weight)
            assert row["state"] == "ok"
            assert row["span_h"] == 2 + tick / 4 < 6 and not row["stale"]
            assert abs(weight - prior) <= pacing.MAX_WEIGHT_CHANGE
            assert weight >= 0.5, f"tick={tick}, resets={n}, weights={weights}"
            prior = weight
            recovering = evaluate(
                now=now,
                source_ts=now,
                u=0.12,
                n=n,
                previous_weight=recovery_prior,
                samples=data,
            )
            recovery_weight = recovering["routing_weight"]
            assert abs(recovery_weight - recovery_prior) <= pacing.MAX_WEIGHT_CHANGE
            assert recovery_weight >= min(0.5, recovery_prior + pacing.MAX_WEIGHT_CHANGE)
            recovery_prior = recovery_weight
            for failure in (dict(u=1), dict(u=0.12, exhausted_at=now)):
                failed = evaluate(
                    now=now,
                    source_ts=now,
                    n=n,
                    samples=data,
                    previous_weight=1,
                    **failure,
                )
                assert failed["state"] == "shed" and failed["routing_weight"] == 0
            # Carry each recorded tick through the same persisted history as production.
            agents = {pool: dict(state="ok", reason="native") for pool in ("codex", "claude")}
            usage = {pool: dict(used_fraction=0.12, ts=now, source=SOURCE) for pool in agents}
            pacing_usage.integrate(agents, now=now, handoff=handoff, usage_data=usage, record=True)
            snapshot = dict(generated_at=now, agents=agents)
            (handoff / "capacity.json").write_text(json.dumps(snapshot))
            report = pacing_usage.report(handoff, now=now, current=snapshot, previous=snapshot)
            for pool in agents:
                stored = agents[pool]
                assert stored["pacing"]["routing_weight"] == weight
                assert stored["pacing_diagnostics"]["span_h"] == row["span_h"]
                prefix = f"pool {pool}:"
                line = next(line for line in report.splitlines() if line.startswith(prefix))
                assert f"span_h={row['span_h']} " in line
                assert f"routed_weight={weight:.3f} (tick ts={now}, age=0s)" in line
            # A later report must identify the recorded tick separately from its
            # fresh computation and must not publish either result as another tick.
            evidence_paths = (
                handoff / "capacity.json",
                handoff / "capacity-ledger.ndjson",
                handoff / "pacing-usage-samples.ndjson",
            )
            recorded = {path: path.read_bytes() for path in evidence_paths}
            report_now = now + 60
            recomputed = {pool: dict(state="ok", reason="native") for pool in agents}
            pacing_usage.integrate(
                recomputed, now=report_now, handoff=handoff, usage_data=usage, record=False
            )
            later_report = pacing_usage.report(
                handoff, now=report_now, current=dict(agents=recomputed)
            )
            for pool in agents:
                prefix = f"pool {pool}:"
                line = next(line for line in later_report.splitlines() if line.startswith(prefix))
                computed_weight = recomputed[pool]["pacing"]["routing_weight"]
                assert computed_weight >= 0.5
                assert f"routed_weight={weight:.3f} (tick ts={now}, age=60s)" in line
                assert f"report_weight={computed_weight:.3f} " in line
                if tick == 0:
                    assert computed_weight == 0.5 < weight
                    assert "weight_delta=-0.250" in line
            assert {path: path.read_bytes() for path in evidence_paths} == recorded
        ledger = pacing_usage.read_rows(handoff / "capacity-ledger.ndjson")
        assert len(ledger) == 16
        for tick, entry in enumerate(ledger):
            assert entry["event"] == "pacing_snapshot"
            assert entry["ts"] == START + 5 * 3600 + tick * pacing.TICK_SECONDS
            for stored in entry["agents"].values():
                assert stored["pacing"]["used_fraction"] == 0.12
                assert stored["pacing"]["routing_weight"] == weights[tick] >= 0.5
                assert stored["pacing_diagnostics"]["span_h"] == 2 + tick / 4 < 6
        assert weights[:2] == [0.75, 0.5]
        assert min(weights) == 0.5
    # Crossing the early-spend band into warn still enforces WARN_WEIGHT_CAP (#1045) while keeping
    # #698's target_routing_weight floor for ok recovery.
    early_warn = live_pace(0, previous_weight=1.0)
    assert early_warn["state"] == "warn"
    assert early_warn["target_routing_weight"] == 0.5
    assert early_warn["routing_weight"] == pacing.WARN_WEIGHT_CAP
    # Mature history may justify a lower target; actual failures always override.
    mature = evaluate(
        u=0.49,
        samples=observations(
            [START + 18 * 3600, START + 21 * 3600, START + 24 * 3600],
            [0.44, 0.465, 0.49],
        ),
        previous_weight=0.5,
    )
    assert mature["span_h"] == 6 and mature["projected_fraction"] > 1
    assert mature["routing_weight"] < 0.5
    for kwargs in (dict(u=1), dict(u=0.15, exhausted_at=START + pacing.DAY_SECONDS)):
        failed = evaluate(samples=False, previous_weight=1, **kwargs)
        assert failed["state"] == "shed" and failed["routing_weight"] == 0


def test_live_n_usable_raises_target_and_recovers_from_zero():
    banked, empty = live_pace(2), live_pace(0)
    assert (
        banked["sustainable_rate_per_hour"] > 2 * empty["sustainable_rate_per_hour"] > 0
    ), "n_usable must raise the sustainable rate beyond reserve relief alone"
    assert banked["n_usable"] == 2, "n_usable must include both unexpired resets"
    assert banked["capacity_budget"] == 3
    assert banked["burn_period_per_hour"] == pytest.approx(0.03)
    assert banked["burn_effective_per_hour"] == pytest.approx(0.045)
    target = max(0.5, (2.85 / 163) / 0.045)
    assert banked["target_routing_weight"] == pytest.approx(target)
    assert empty["target_routing_weight"] == 0.5
    assert banked["state"] == "warn"
    assert banked["routing_weight"] == pacing.WARN_WEIGHT_CAP
    assert live_pace(2, 0.25)["routing_weight"] == pacing.WARN_WEIGHT_CAP
    # Once back in ok, recovery from zero climbs by MAX_WEIGHT_CHANGE toward the #698 floor.
    ok_now = START + 5 * 3600
    ok_samples = observations([ok_now - 7200, ok_now - 3600, ok_now], [0, 0.06, 0.12])
    ok_step1 = evaluate(
        now=ok_now, source_ts=ok_now, u=0.12, n=2, previous_weight=0, samples=ok_samples
    )
    ok_step2 = evaluate(
        now=ok_now, source_ts=ok_now, u=0.12, n=2, previous_weight=0.25, samples=ok_samples
    )
    assert ok_step1["state"] == "ok" and ok_step1["routing_weight"] == 0.25
    assert ok_step2["state"] == "ok" and ok_step2["routing_weight"] == pytest.approx(0.5)
    assert "oldest-expiring reset" in " ".join(banked["fyi"])
    # Full confidence retains the original reset-budget target proof.
    now = START + 7 * 3600
    full = [
        evaluate(
            now=now,
            source_ts=now,
            u=0.15,
            n=n,
            samples=observations([now - 21600, now - 10800, now], [0, 0.075, 0.15]),
        )
        for n in (2, 0)
    ]
    assert all(row["confidence"] == 1 for row in full)
    assert full[0]["target_routing_weight"] == pytest.approx((2.85 / 161) / 0.025)
    assert full[0]["target_routing_weight"] > 2 * full[1]["target_routing_weight"] > 0
    print(
        f"live n_usable=2 target={target:.6f}; n_usable=0 target={empty['target_routing_weight']:.6f}"
    )


def test_claude_above_budget_has_zero_target():
    now = START + 5 * 3600
    row = pacing.evaluate(
        "claude",
        now=now,
        used_fraction=0.97,
        period_start=START,
        period_end=END,
        resets=[],
        samples=[],
        source=SOURCE,
        source_ts=now,
        previous_weight=0,
    )
    assert row["effective_reserve"] == 0.15
    assert row["sustainable_rate_per_hour"] == 0
    assert row["target_routing_weight"] == row["routing_weight"] == 0


def test_flat_usage_weight_recovers_and_drained_print_is_reachable():
    now = START + 2 * pacing.DAY_SECONDS
    prior = 0
    for expected in (0.25, 0.5, 0.75, 1):
        row = evaluate(
            day=2,
            u=0.6,
            previous_weight=prior,
            previous_state="shed",
            samples=observations([now - 21600, now - 10800, now], [0.6] * 3),
        )
        assert row["burn_effective_per_hour"] == 0
        assert row["routing_weight"] == expected
        assert "pool codex: ũ=0.60 ≤ 1−r_eff → ok" in row["fyi"]
        prior = row["routing_weight"]
    print("pool codex: ũ=0.60 ≤ 1−r_eff → ok; w_p_prev→w_p=0.750→1.000")


def test_expired_reset_does_not_expand_pacing_budget():
    now = START + 5 * 3600
    row = evaluate(
        now=now,
        source_ts=now,
        u=0.15,
        resets=[
            dict(expires=now - 1),
            dict(expires=now),
            dict(expires=now + 1),
            dict(expires=now + 100, consumed_at=now - 1),
        ],
    )
    assert row["n_usable"] == 1
    assert row["capacity_budget"] == pytest.approx(1.925)


@pytest.mark.parametrize(
    "anchor_age,used",
    [(20 * 3600, False), (6.1 * 3600, True), (8 * 3600, True), (8 * 3600 + 1, False)],
)
def test_burn_anchor_age_bound_after_poller_outage(anchor_age, used):
    now = START + pacing.DAY_SECONDS
    data = observations([now - anchor_age, now - 720, now - 360, now], [0.01, 0.58, 0.59, 0.6])
    row = evaluate(u=0.6, samples=data)
    ignored = f"anchor ignored: age={anchor_age:.0f}s > bound=28800s"
    assert (ignored in row["fyi"]) is not used
    if used:
        assert row["confidence"] == 1 and row["span_h"] == 6
        assert row["state"] == "shed"
    else:
        assert row["span_h"] == pytest.approx(0.2)
        assert row["confidence"] == pytest.approx(0.2 / 6)
        assert row["burn_rate_per_day"] is None
        assert row["state"] == "warn", "partial confidence must not shed from projection"


@pytest.mark.parametrize("age,rendered", [(2_000_000, "2000000"), (32_400.6, "32401")])
def test_ignored_anchor_age_is_a_plain_rounded_integer(age, rendered):
    now = 3_000_000
    diagnostics = []
    pacing.burn_estimate(
        [{"ts": now - age, "used_fraction": 0.1}],
        now,
        0,
        diagnostics=diagnostics,
    )
    assert diagnostics == [f"anchor ignored: age={rendered}s > bound=28800s"]


def test_a_measured_warn_pool_is_capped_so_its_share_can_halve():
    """Owner 2026-12-10 ~14:50Z, "warn should steer": the live codex shape kept weight 1.0 in warn.

    A banked reset puts the weight's budget at (1 - reserve) + 1 while the state compares the projection with
    1 - reserve alone, so the uncapped weight stays 1.0 although the pool is warn. The cap cuts it to
    WARN_WEIGHT_CAP at once, and the reason prints the cap and the uncapped weight (the drainable quantity).
    """
    row = evaluate(day=4, u=0.56, n=1)
    assert row["state"] == "warn", row["reason"]
    assert (
        row["target_routing_weight"] == 1.0
    )  # the banked reset hides the over-pace from the weight
    assert row["routing_weight"] == pacing.WARN_WEIGHT_CAP
    assert f"(warn cap {pacing.WARN_WEIGHT_CAP:.2f}; uncapped 1.000)" in row["reason"]
    # What clears it: the state leaving warn. The weight then climbs by MAX_WEIGHT_CHANGE a tick, never jumps.
    recovered = evaluate(day=4, u=0.30, n=1, previous_weight=pacing.WARN_WEIGHT_CAP)
    assert recovered["state"] == "ok", recovered["reason"]
    assert recovered["routing_weight"] == pacing.WARN_WEIGHT_CAP + pacing.MAX_WEIGHT_CHANGE
    assert "warn cap" not in recovered["reason"]
    # The cap only lowers: a weight already under it is left to the ordinary step.
    assert evaluate(day=4, u=0.56, n=1, previous_weight=0.0)["routing_weight"] == pytest.approx(
        min(pacing.WARN_WEIGHT_CAP, pacing.MAX_WEIGHT_CHANGE)
    )


def test_the_warn_cap_halves_any_own_ok_share_up_to_two_thirds():
    """Sampling by posterior x weight: share s at weight w becomes s*w / (1 - s + s*w); G3 needs <= s/2."""
    w = pacing.WARN_WEIGHT_CAP
    for s in [k / 100 for k in range(1, 67)]:
        assert s * w / (1 - s + s * w) <= s / pacing.PASS_SHARE_MULTIPLIER + 1e-12, s


def test_warn_steering_halves_codex_share_when_claude_shed_and_cursor_ok():
    """#1045: codex warn share must stay <= 0.5 * own-ok share even when claude/vibe are shed and #698 applies."""
    learned = {a: {"posterior": 0.7, "score": 0.7} for a in ("codex", "claude", "cursor", "vibe")}
    draws = 2000

    def sample_share(cap, only):
        rng = random.Random(7)
        picks = [
            router.select_agent(
                "implement",
                cap,
                only=only,
                learned=learned,
                exploration_rate=0,
                rng=rng,
                simulate=True,
            )["agent"]
            for _ in range(draws)
        ]
        return picks.count("codex") / draws

    # Own-ok baseline: codex competes alongside ok peers (4-way ok gives ~0.25 share, 3-way gives ~0.33).
    ok_cap = {
        "agents": {
            "codex": {"state": "ok", "pacing": {"state": "ok", "routing_weight": 1.0}},
            "claude": {"state": "ok", "pacing": {"state": "ok", "routing_weight": 1.0}},
            "cursor": {"state": "ok"},
            "vibe": {"state": "ok"},
        }
    }
    ok_share_4way = sample_share(ok_cap, {"codex", "claude", "cursor", "vibe"})
    ok_share_3way = sample_share(ok_cap, {"codex", "claude", "cursor"})
    assert 0.21 < ok_share_4way < 0.29
    assert 0.29 < ok_share_3way < 0.37

    # Warn scenarios: claude and vibe are shed, so codex competes directly against cursor alone.
    # Cover (a) full-confidence banked-reset warn, (b) #698 low-usage warn via pacing.evaluate(),
    # and (c) an uncapped historical warn snapshot weight (0.75) guarded by router._pacing_choice().
    low_usage_warn = live_pace(0, previous_weight=1.0)
    assert low_usage_warn["state"] == "warn"
    assert low_usage_warn["routing_weight"] == pacing.WARN_WEIGHT_CAP
    banked_warn = evaluate(day=4, u=0.56, n=1)
    assert banked_warn["state"] == "warn"
    assert banked_warn["routing_weight"] == pacing.WARN_WEIGHT_CAP
    historical_warn = {"state": "warn", "routing_weight": 0.75}

    for codex_pacing in (low_usage_warn, banked_warn, historical_warn):
        warn_cap = {
            "agents": {
                "codex": {"state": "warn", "pacing": codex_pacing},
                "claude": {"state": "shed", "pacing": {"state": "shed", "routing_weight": 0.0}},
                "cursor": {"state": "ok"},
                "vibe": {"state": "shed"},
            }
        }
        warn_share = sample_share(warn_cap, {"codex", "claude", "cursor", "vibe"})
        assert warn_share <= ok_share_4way / pacing.PASS_SHARE_MULTIPLIER, (
            warn_share,
            ok_share_4way,
        )
        assert warn_share <= ok_share_3way / pacing.PASS_SHARE_MULTIPLIER, (
            warn_share,
            ok_share_3way,
        )
        assert warn_share > 0.0, "capped warn pool must remain positive (fail toward motion)"


@pytest.mark.parametrize("pool", ["claude", "codex"])
def test_warn_pool_does_not_receive_comparative_tilt_boost_above_floor(tmp_path, monkeypatch, pool):
    """#1045: 14-day comparative LP tilt (up to 5x) must not undo WARN_WEIGHT_CAP on a warn pool."""
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("ORCH_LOCAL_COMPARATIVE", raising=False)
    monkeypatch.delenv("ORCH_COMPARATIVE_TILT_FLOOR", raising=False)
    (tmp_path / router.ROUTE_WEIGHTS_EXPORT_NAME).write_text(
        json.dumps(
            {
                "comparative": {
                    "route_enabled": True,
                    "assignment": {"implement": {pool: 200.0}},
                }
            }
        ),
        encoding="utf-8",
    )
    router._COMPARATIVE_EXPORT_CACHE.clear()
    other = "codex" if pool == "claude" else "claude"
    learned = {
        pool: {"posterior": 0.75, "score": 0.75},
        "cursor": {"posterior": 0.50, "score": 0.50},
    }
    cap = {
        "agents": {
            pool: {
                "state": "warn",
                "pacing": {"state": "warn", "routing_weight": pacing.WARN_WEIGHT_CAP},
            },
            other: {"state": "shed", "pacing": {"state": "shed", "routing_weight": 0.0}},
            "cursor": {"state": "ok"},
        }
    }
    draws = 2000
    rng = random.Random(19)
    last = None
    hits = 0
    for _ in range(draws):
        last = router.select_agent(
            "implement",
            cap,
            only={pool, other, "cursor"},
            learned=learned,
            exploration_rate=0,
            rng=rng,
            simulate=True,
        )
        assert last is not None
        hits += last["agent"] == pool
    share = hits / draws
    # Without dropping LP tilt on warn, 0.75 * 0.04 * 1.25 / (0.0375 + 0.50 * 0.25) = 0.231 (and 0.429 at 0.10).
    # With floor-only tilt on warn, expected share is 0.75 * 0.04 / (0.03 + 0.50) = 0.0566.
    assert 0.03 < share < 0.08, (pool, share)
    tilt = last["pacing_decision"]["comparative_tilt"]
    tier = {row["agent"]: row for row in tilt["tier"]}
    assert tier[pool]["tilted"] == pytest.approx(tier[pool]["base"] * router.COMPARATIVE_TILT_FLOOR)
    assert tier["cursor"]["tilted"] == pytest.approx(
        tier["cursor"]["base"] * router.COMPARATIVE_TILT_FLOOR
    )
    assert tier[pool]["base"] > 0 and tier[pool]["tilted"] > 0


def test_warn_only_top_tier_admits_ok_next_tier_instead_of_taking_all_dispatches():
    """#1045: when only warn seats sit in the top policy tier, ok late/reserve seats join the draw."""
    learned = {
        "claude": {"posterior": 0.75, "score": 0.75},
        "muse": {"posterior": 0.60, "score": 0.60},
        "cursor": {"posterior": 0.50, "score": 0.50},
    }
    # Non-late peers (codex, cursor, vibe, gemini) are shed; only claude (warn) and muse (ok, late) remain.
    cap = {
        "agents": {
            "claude": {
                "state": "warn",
                "pacing": {"state": "warn", "routing_weight": pacing.WARN_WEIGHT_CAP},
            },
            "codex": {"state": "shed", "pacing": {"state": "shed", "routing_weight": 0.0}},
            "cursor": {"state": "shed"},
            "vibe": {"state": "shed"},
            "gemini": {"state": "shed"},
            "muse": {"state": "ok"},
        }
    }
    draws = 1000
    rng = random.Random(23)
    picks = [
        router.select_agent(
            "implement",
            cap,
            only={"claude", "codex", "cursor", "vibe", "gemini", "muse"},
            learned=learned,
            exploration_rate=0,
            rng=rng,
            simulate=True,
        )["agent"]
        for _ in range(draws)
    ]
    claude_share = picks.count("claude") / draws
    muse_share = picks.count("muse") / draws
    # Without ok-tier admission claude would take 100%; with muse admitted, claude stays ~0.048.
    assert 0.02 < claude_share < 0.08, claude_share
    assert muse_share > 0.90, muse_share

    # Tick-load boundary stays intact: an over-cap ok seat does not jump an under-cap warn seat.
    over_cap = {
        "agents": {
            "claude": {
                "state": "warn",
                "pacing": {"state": "warn", "routing_weight": pacing.WARN_WEIGHT_CAP},
            },
            "cursor": {"state": "ok"},
        }
    }
    picked = router.select_agent(
        "implement",
        over_cap,
        only={"claude", "cursor"},
        load={"cursor": 1},
        per_agent_cap=1,
        learned=learned,
        exploration_rate=0,
        rng=random.Random(23),
        simulate=True,
    )
    assert picked["agent"] == "claude"


@pytest.mark.parametrize(
    "pool,peer_posterior,own_ok_share",
    [
        ("claude", 0.50, 0.153),
        ("codex", 0.50, 0.188),
        ("claude", 0.45, 0.153),
    ],
)
def test_warn_cap_halves_live_shape_own_ok_shares_with_unequal_posteriors(
    pool, peer_posterior, own_ok_share
):
    """#1045: live own-ok shares (claude 0.153, codex 0.188) must still halve vs a lower-posterior ok peer."""
    other = "codex" if pool == "claude" else "claude"
    learned = {
        pool: {"posterior": 0.75, "score": 0.75},
        "cursor": {"posterior": peer_posterior, "score": peer_posterior},
    }
    cap = {
        "agents": {
            pool: {
                "state": "warn",
                "pacing": {"state": "warn", "routing_weight": pacing.WARN_WEIGHT_CAP},
            },
            other: {"state": "shed", "pacing": {"state": "shed", "routing_weight": 0.0}},
            "cursor": {"state": "ok"},
        }
    }
    draws = 2000
    rng = random.Random(31)
    picks = [
        router.select_agent(
            "implement",
            cap,
            only={pool, other, "cursor"},
            learned=learned,
            exploration_rate=0,
            rng=rng,
            simulate=True,
        )["agent"]
        for _ in range(draws)
    ]
    warn_share = picks.count(pool) / draws
    assert warn_share <= own_ok_share / pacing.PASS_SHARE_MULTIPLIER, (
        pool,
        warn_share,
        own_ok_share,
    )
    assert warn_share > 0.0


def test_warn_pool_admits_ok_next_tier_when_same_tier_ok_peer_has_zero_weight():
    """#1045: a zero-weight ok peer in the top tier must not block admitting a positive-weight ok tier."""
    learned = {
        "claude": {"posterior": 0.75, "score": 0.75},
        "codex": {"posterior": 0.75, "score": 0.75},
        "muse": {"posterior": 0.60, "score": 0.60},
    }
    cap = {
        "agents": {
            "claude": {
                "state": "warn",
                "pacing": {"state": "warn", "routing_weight": pacing.WARN_WEIGHT_CAP},
            },
            "codex": {
                "state": "ok",
                "pacing": {"state": "ok", "routing_weight": 0.0},
            },
            "cursor": {"state": "shed"},
            "vibe": {"state": "shed"},
            "gemini": {"state": "shed"},
            "muse": {"state": "ok"},
        }
    }
    draws = 1000
    rng = random.Random(37)
    picks = [
        router.select_agent(
            "implement",
            cap,
            only={"claude", "codex", "cursor", "vibe", "gemini", "muse"},
            learned=learned,
            exploration_rate=0,
            rng=rng,
            simulate=True,
        )["agent"]
        for _ in range(draws)
    ]
    claude_share = picks.count("claude") / draws
    muse_share = picks.count("muse") / draws
    assert 0.02 < claude_share < 0.08, claude_share
    assert muse_share > 0.90, muse_share
    assert picks.count("codex") == 0
