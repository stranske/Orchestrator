"""The two "why it stopped" notes are one test (owner decision 2026-12-23): one draw, one pooled bar.
The recovery note (redirect-policy and redirect-plan) is another (2026-12-25)."""

import calendar
import json

import pytest

import capabilities
import capability_advisor
import capability_propensity as cp
import lane_hooks as lh
import renewal_conditions

WATCH, KEEPALIVE = lh.STOP_NOTES
DAY = 86400
T0 = lh.STOP_NOTES_EPOCH + DAY
LATE = T0 + 40 * DAY


def _ledger(events):
    """events: (capability, target, ts, arm or None for the arm the draw gives)."""
    rows: dict = {cid: {"event_history": []} for _, cid in lh.STOP_NOTES}
    for cid, target, ts, side in events:
        meta = {"lane_hook": "closer:stall", "target": target}
        meta["arm"] = side or lh.arm("closer:stall", cid, target)
        rows[cid]["event_history"].append({"timestamp": ts, "metadata": meta})
    return rows


def _targets(n, *, pair=WATCH):
    """n targets on each side of the shared draw."""
    sides: dict = {"invoke": [], "hold": []}
    i = 1
    while min(map(len, sides.values())) < n:
        target = f"o/r#{i}"
        side = sides[lh.arm(*pair, target)]
        if len(side) < n:
            side.append(target)
        i += 1
    return sides


def _read(ledger, clean, *, pair=WATCH, now=LATE, entry=None, status="active"):
    return lh.bar_reading(
        *pair,
        {},
        status=status,
        now=now,
        entry=entry,
        ledger=ledger,
        reader=lambda target, ts: target in clean,
    )


def test_a_stalled_pr_carries_both_notes_or_neither():
    targets = [f"o/r#{n}" for n in range(400)]
    assert [lh.arm(*WATCH, t) for t in targets] == [lh.arm(*KEEPALIVE, t) for t in targets]
    # The recovery note is its own test: one draw for its pair, independent of this one.
    policy, plan = ([lh.arm(*pair, t) for t in targets] for pair in lh.RECOVERY_NOTES)
    assert policy == plan and 160 < policy.count("invoke") < 240
    both = sum(a == b == "invoke" for a, b in zip(policy, [lh.arm(*WATCH, t) for t in targets]))
    assert 70 < both < 130  # a quarter of the PRs, not half (the same draw) or none


@pytest.mark.parametrize("name", sorted(lh.ONE_TEST))
def test_every_shared_test_has_one_bar_from_its_own_start_and_a_pooled_group(name):
    group, epoch = lh.ONE_TEST[name]
    bars = [lh.bar_for(*pair) for pair in group]
    assert all(bar == bars[0] for bar in bars)
    assert (bars[0]["group"], bars[0]["from"]) == (group, epoch)
    assert bars[0]["invoke_n"] == bars[0]["hold_n"] == 56
    assert {lh.ARM_EPOCHS[pair] for pair in group} == {epoch}


def test_the_recovery_note_stops_on_the_date_the_owner_set():
    assert {lh.bar_for(*pair)["stop"] for pair in lh.RECOVERY_NOTES} == {"2027-03-21"}


def test_both_rows_read_one_bar_and_a_pr_with_both_notes_counts_once():
    sides = _targets(3)
    a, b, c = sides["invoke"]
    x, y, _ = sides["hold"]
    ledger = _ledger(
        [
            (WATCH[1], a, T0, None),
            (KEEPALIVE[1], a, T0 + 5, None),  # both notes on one PR
            (KEEPALIVE[1], b, T0, None),
            (WATCH[1], x, T0, None),
            (KEEPALIVE[1], y, T0, None),
            (WATCH[1], c, lh.STOP_NOTES_EPOCH - DAY, None),  # before the shared test
            (
                WATCH[1],
                "o/r#other",
                T0,
                "hold" if lh.arm(*WATCH, "o/r#other") == "invoke" else "invoke",
            ),
        ]
    )
    got = [_read(ledger, {a, x}, pair=pair) for pair in lh.STOP_NOTES]
    for reading in got:
        assert reading["counts"]["invoke"] == {"judged": 2, "success": 1, "pending": 0}
        assert reading["counts"]["hold"] == {"judged": 2, "success": 1, "pending": 0}
    assert "one test with live-keepalive-supervisor" in lh.format_bar(got[0])
    assert "one test with stall-watcher" in lh.format_bar(got[1])


@pytest.mark.parametrize(
    "group", [lh.STOP_NOTES, lh.RECOVERY_NOTES], ids=["stop-notes", "recovery-notes"]
)
def test_vetoed_offers_do_not_enter_the_pooled_bar(tmp_path, monkeypatch, group):
    hook, capability = group[0]
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    hooks_path = lh.state_path()
    ledger_path = tmp_path / "capabilities.json"
    monkeypatch.setattr(capabilities, "REG", ledger_path)
    bar = lh.bar_for(hook, capability)
    invoke_n, hold_n = bar["invoke_n"], bar["hold_n"]
    sides = _targets(max(invoke_n, hold_n) + 2, pair=group[0])
    assigned_invokes = set(sides["invoke"][:invoke_n])
    before_veto = assigned_invokes | set(sides["hold"][: hold_n - 1])
    veto_only = {sides["invoke"][invoke_n], sides["hold"][hold_n - 1]}
    reoffered = {sides["invoke"][invoke_n + 1], sides["hold"][hold_n]}
    # Four randomized controls fail. Counting a failing forced hold tips the Fisher test to PASS.
    clean = assigned_invokes | set(sides["hold"][: hold_n - 5]) | {sides["hold"][hold_n]}
    caps = [cid for _, cid in group]
    for pair in group:
        _, cid = pair
        capabilities.register(cid, {"status": "generated"}, path=ledger_path)
        _renew(ledger_path, _hold(stop=bar["stop"], pair=pair), now=T0, capability=cid)

    def offer(target, ts):
        monkeypatch.setattr(capabilities, "_now", lambda: ts)
        return lh.at_decision(
            hook,
            target=target,
            repository="o/r",
            text="stalled",
            state=lh.load_state(hooks_path),
            advise=lambda *a, **k: {
                "experiment_id": f"advice:stall:{target}:{ts}",
                "capabilities": [{"capability_id": cid, "bound": True} for cid in caps],
            },
            prepare={cid: lambda ctx: "stop note" for cid in caps},
        )

    for target in sorted(before_veto):
        offer(target, T0)

    veto_at = T0 + DAY
    veto_read_at = veto_at + lh.CLEAN_READ_S
    ledger = capabilities.load(ledger_path, create=False)
    rate_before_veto = {
        pair: _read(ledger, clean, pair=pair, now=veto_at)["rate"] for pair in group
    }
    lh.veto(hook, capability, path=hooks_path)
    already_enrolled = {sides["invoke"][0], sides["hold"][0]}
    for target in sorted(veto_only | reoffered | already_enrolled):
        held = offer(target, veto_at)
        assert held["hold"] == caps and held["invoke"] == [] and held["payload"] == {}
        assert held["append"] == ""
    ledger = capabilities.load(ledger_path, create=False)
    monkeypatch.setattr(lh, "clean_outcome", lambda *a, **kw: lambda target, ts: target in clean)
    monkeypatch.setattr(lh, "compare", lambda *a, **kw: {"unmeasured": "no disposition log"})
    review = lh.review(now=veto_read_at, hooks={hook: caps}, path=hooks_path)
    during = renewal_conditions.settle(now=veto_read_at, path=ledger_path, env={}, acting={})
    assert during["counts"]["waiting"] == len(caps)
    assert during["settled"] == [] and during["errors"] == []
    assert capabilities.load(ledger_path, create=False) == ledger
    saved = lh.load_state(hooks_path)[hook]
    for row in review["rows"]:
        cid = row["capability"]
        pair = (hook, cid)
        reading = row["bar"]
        assert row["status"] == "vetoed"
        assert reading["frozen"] is None
        assert reading["counts"] == {
            "invoke": {"judged": invoke_n, "success": invoke_n, "pending": 0},
            "hold": {"judged": hold_n - 1, "success": hold_n - 5, "pending": 0},
        }
        assert "pooled_bar" not in saved[cid]
        assert saved[cid]["pooled_bar_results"] == {pr: pr in clean for pr in before_veto}
        # Filter by time before deduplication so repeat offers cannot hide veto-period records.
        assert lh.arm_records(*pair, ledger=ledger, since=veto_at) == []
        during_veto = _read(ledger, clean, pair=pair, now=veto_at, status="vetoed")
        assert during_veto["rate"] == rate_before_veto[pair] > 0
        assert during_veto["reach"] == {
            "reachable": False,
            "projected": None,
            "need": {"invoke": 0, "hold": 1},
            "why": "no hold arrivals",
        }

    lh.veto(hook, capability, path=hooks_path, clear=True)
    reoffered_at = veto_read_at + DAY
    for target in sorted(reoffered):
        offer(target, reoffered_at)
    matured_at = reoffered_at + lh.CLEAN_READ_S
    ledger = capabilities.load(ledger_path, create=False)
    for pair in group:
        resumed = lh.arm_records(*pair, ledger=ledger, since=veto_at)
        assert {rec["target"]: (rec["arm"], rec["ts"]) for rec in resumed} == {
            pr: (lh.arm(*pair, pr), reoffered_at) for pr in reoffered
        }

    resumed_review = lh.review(now=reoffered_at, hooks={hook: caps}, path=hooks_path)
    for row in resumed_review["rows"]:
        reading = row["bar"]
        assert reading["frozen"] is None
        assert reading["counts"]["invoke"]["pending"] == reading["counts"]["hold"]["pending"] == 1

    final_review = lh.review(now=matured_at, hooks={hook: caps}, path=hooks_path)
    resumed_state = lh.load_state(hooks_path)[hook]
    expected_results = {pr: pr in clean for pr in before_veto | reoffered}
    for row in final_review["rows"]:
        reading = row["bar"]
        assert reading["frozen"]["verdict"] == "NOT MET"
        assert reading["frozen"]["invoke"] == [invoke_n, invoke_n]
        assert reading["frozen"]["hold"] == [hold_n - 4, hold_n]
        assert resumed_state[row["capability"]]["pooled_bar_results"] == expected_results
        assert resumed_state[row["capability"]]["pooled_bar"] == reading["frozen"]

    settled = renewal_conditions.settle(now=matured_at, path=ledger_path, env={}, acting={})
    assert settled["errors"] == [] and settled["still_held"] == []
    assert {row["capability_id"]: row["action"] for row in settled["settled"]} == dict.fromkeys(
        caps, "retired"
    )
    after = capabilities.load(ledger_path, create=False)
    assert all(after[cid]["status"] == "retired" for cid in caps)


def test_vetoed_offers_are_deliberate_deferrals_and_propose_no_demotion(tmp_path, monkeypatch):
    hook, capability = WATCH
    caps = [cid for _, cid in lh.STOP_NOTES]
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    ledger_path = tmp_path / "capabilities.json"
    monkeypatch.setattr(capabilities, "REG", ledger_path)
    monkeypatch.setattr(capabilities, "_now", lambda: T0)
    for cid in caps:
        capabilities.register(cid, {"status": "generated"}, path=ledger_path)

    def advise(text, **_kw):
        """The advisor's own match record, under its real id: a hash of the task text."""
        advice = {
            "task": text,
            "experiment_id": capability_advisor.experiment_id(text),
            "capabilities": [{"capability_id": cid, "bound": True} for cid in caps],
        }
        capability_advisor._record_matches(advice, surface=hook)
        return advice

    def offer(target):
        return lh.at_decision(
            hook,
            target=target,
            repository="o/r",
            text=f"stalled {target}",
            state=lh.load_state(),
            advise=advise,
            prepare={cid: lambda ctx: "stop note" for cid in caps},
        )

    per_side = cp.DEMOTION_MIN_TRIALS
    sides = _targets(per_side)
    targets = sides["invoke"] + sides["hold"]
    lh.veto(hook, capability)
    for target in targets * 2:  # a repeated offer adds nothing
        assert offer(target)["hold"] == caps

    ledger = capabilities.load(ledger_path, create=False)
    counts = cp.surface_decline_counts(hook, path=ledger_path)
    for pair in lh.STOP_NOTES:
        cid = pair[1]
        assert counts["offered"][cid] == counts["declined"][cid] == len(targets)
        assert counts["declines_by_kind"][cid] == {"deferred": len(targets)}
        assert counts["decline_reasons"][cid] == [lh.VETO_REASON]
        assert cid not in counts["silent"] and cid not in counts["triggered"]
        assert lh.arm_records(*pair, ledger=ledger) == []
        reading = _read(ledger, set(targets), pair=pair, status="vetoed")
        assert {side: row["judged"] for side, row in reading["counts"].items()} == {
            "invoke": 0,
            "hold": 0,
        }
    assert cp.propose_demotions(hook, path=ledger_path) == []

    # The same offers after the veto clears have the same advice ids: both arms must still enrol.
    lh.veto(hook, capability, clear=True)
    for target in targets:
        offer(target)
    ledger = capabilities.load(ledger_path, create=False)
    for pair in lh.STOP_NOTES:
        arms = {rec["target"]: rec["arm"] for rec in lh.arm_records(*pair, ledger=ledger)}
        assert arms == {target: side for side, group in sides.items() for target in group}


def test_veto_pauses_only_its_own_shared_draw(tmp_path):
    path = tmp_path / "lane-hooks.json"
    hook, capability = WATCH
    target = "o/r#2"  # A randomized hold for stop notes and an invoke for recovery notes.
    stop_notes = [cid for _, cid in lh.STOP_NOTES]
    recovery_notes = [cid for _, cid in lh.RECOVERY_NOTES]
    caps = stop_notes + recovery_notes
    recorded = {}

    def recorder(cid, _experiment, *, hook, target, side):
        recorded[cid] = side

    def offer():
        recorded.clear()
        return lh.at_decision(
            hook,
            target=target,
            repository="o/r",
            text="stalled",
            state=lh.load_state(path),
            advise=lambda *a, **k: {
                "experiment_id": "advice:stall",
                "capabilities": [{"capability_id": cid, "bound": True} for cid in caps],
            },
            prepare={cid: lambda ctx: "note" for cid in caps},
            recorder=recorder,
        )

    lh.veto(hook, capability, path=path)
    held = offer()
    assert held["hold"] == stop_notes and held["invoke"] == recovery_notes
    assert recorded == dict.fromkeys(recovery_notes, "invoke")

    lh.veto(hook, capability, path=path, clear=True)
    offer()
    assert recorded == {
        **dict.fromkeys(stop_notes, "hold"),
        **dict.fromkeys(recovery_notes, "invoke"),
    }


def test_the_arrival_rate_counts_stalls_from_before_the_shared_test():
    early = lh.STOP_NOTES_EPOCH - 3 * DAY
    ledger = _ledger([(WATCH[1], f"o/r#{n}", early, "invoke") for n in range(28)])
    got = _read(ledger, set(), now=lh.STOP_NOTES_EPOCH + 3600)
    assert got["rate"] == pytest.approx(2.0) and got["counts"]["invoke"]["judged"] == 0
    assert got["state"] == "reachable"  # not "no arrivals" on the day it starts


def test_a_result_kept_under_the_earlier_separate_bar_is_not_reused():
    (target, *_), _ = _targets(1).values()
    entry = {"verdict_bar_results": {target: False}, "verdict_bar": {"verdict": "NOT MET"}}
    got = _read(_ledger([(WATCH[1], target, T0, None)]), {target}, entry=entry)
    assert got["counts"]["invoke"] == {"judged": 1, "success": 1, "pending": 0}
    assert entry["pooled_bar_results"] == {target: True}


def _condition(tmp_path, monkeypatch, clean_side, n, now, entry=None):
    sides = _targets(n) if n else {"invoke": [], "hold": []}
    events = [(WATCH[1], t, T0 + i, None) for i, t in enumerate(sides["invoke"] + sides["hold"])]
    ledger = _ledger(events)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    if entry is not None:
        state = {"closer:stall": {WATCH[1]: entry}}
        (tmp_path / "lane-hooks.json").write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(capabilities, "load_declared", lambda *a, **k: ledger)
    monkeypatch.setattr(
        lh, "clean_outcome", lambda hook, now: lambda t, ts: t in sides.get(clean_side, [])
    )
    params = {"hook": "closer:stall", "capability": WATCH[1]}
    return renewal_conditions.lane_verdict_bar(params, held_since=T0, now=now)


@pytest.mark.parametrize(
    ("clean_side", "n", "now", "state"),
    [
        ("invoke", 56, LATE, "pass"),
        ("none", 56, LATE, "fail"),  # judged in full, no gain
        ("invoke", 55, LATE, "waiting"),
        ("invoke", 55, lh._stop_ts("2027-06-30") + lh.CLEAN_READ_S + DAY, "fail"),  # still short
    ],
)
def test_the_hold_follows_the_bar(tmp_path, monkeypatch, clean_side, n, now, state):
    got = _condition(tmp_path, monkeypatch, clean_side, n, now)
    assert got["state"] == state, got
    assert "verdict bar (clean delivery" in got["line"]


def test_the_hold_reads_the_frozen_verdict_and_never_writes_it(tmp_path, monkeypatch):
    frozen = {"verdict": "NOT MET", "uplift": 0.0, "p": 0.6, "invoke": [20, 56], "hold": [20, 56]}
    got = _condition(tmp_path, monkeypatch, "invoke", 56, LATE, entry={"pooled_bar": frozen})
    assert got["state"] == "fail"  # what the review froze, not a fresh reading
    before = {"closer:stall": {WATCH[1]: {"pooled_bar": frozen}}}
    assert json.loads((tmp_path / "lane-hooks.json").read_text()) == before


def test_an_unread_source_is_unmeasured_and_the_hold_validates(tmp_path, monkeypatch):
    def broken(*a, **k):
        raise OSError("ledger unreadable")

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(lh, "arm_records", broken)
    params = {"hook": "closer:stall", "capability": KEEPALIVE[1]}
    got = renewal_conditions.lane_verdict_bar(params, held_since=T0, now=LATE)
    assert got["state"] == "unmeasured" and "ledger unreadable" in got["line"]
    for bad in ({}, {"hook": "opener:start", "capability": "frontend-verifier"}):
        got = renewal_conditions.lane_verdict_bar(bad, held_since=T0, now=LATE)
        assert got["state"] == "unmeasured"
    stored = capabilities.validate_condition(
        {
            "probe": "lane_verdict_bar",
            "measure": "clean delivery with the note against without, 56 judged a side",
            "source": "owner decision 2026-12-23",
            "params": params,
            "on_fail": "retire",
        }
    )
    assert stored["on_fail"] == "retire"


NOW = 1798300000  # 2026-12-26


def _hold(stop="2027-07-16", *, pair=WATCH):
    return {
        "probe": "lane_verdict_bar",
        "measure": "clean delivery, 56 judged a side",
        "source": "owner decision 2026-12-23",
        "params": {"hook": pair[0], "capability": pair[1]},
        "on_fail": "retire",
        **({"stop": stop} if stop else {}),
    }


def _renew(path, condition, *, now=NOW, capability=WATCH[1]):
    return capabilities.renew(
        capability,
        reason="one test for both notes",
        evidence_refs=["stranske/Orchestrator#2014"],
        condition=condition,
        path=path,
        timestamp=now,
    )


def test_early_pooled_pass_renews_both_holds_when_the_window_can_extend_them(tmp_path, monkeypatch):
    path = tmp_path / "capabilities.json"
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    stop = "2027-06-30"
    held_ids = {cid for _, cid in lh.STOP_NOTES}
    for pair in lh.STOP_NOTES:
        cid = pair[1]
        capabilities.register(cid, {"status": "generated"}, path=path)
        _renew(path, _hold(stop=stop, pair=pair), capability=cid)
    before = capabilities.load(path, create=False)

    early_at = calendar.timegm((2027, 4, 1, 0, 0, 0))
    bar = lh.bar_for(*WATCH)
    sides = _targets(max(bar["invoke_n"], bar["hold_n"]))
    clean = set(sides["invoke"][: bar["invoke_n"]])
    controls = sides["hold"][: bar["hold_n"]]
    ledger = _ledger(
        [(WATCH[1], target, T0, "invoke") for target in sorted(clean)]
        + [(KEEPALIVE[1], target, T0, "hold") for target in controls]
    )
    entries: dict[str, dict] = {}
    for pair in lh.STOP_NOTES:
        entry = entries.setdefault(pair[1], {})
        reading = _read(ledger, clean, pair=pair, now=early_at, entry=entry)
        assert reading["frozen"]["verdict"] == "PASS"
    lh.save_state({WATCH[0]: entries})

    ttl = capabilities.GATED_TTL_DAYS * DAY
    boundary = before[WATCH[1]]["expiry"] - ttl
    for read_at in (early_at, boundary):
        early = renewal_conditions.settle(now=read_at, path=path, env={}, acting={})
        assert early["counts"]["pass"] == len(held_ids)
        assert set(early["still_held"]) == held_ids
        assert {
            done["capability_id"]: done["action"] for done in early["settled"]
        } == dict.fromkeys(held_ids, "renewal_pending")
        # One saved pass per hold, written by the first read; nothing else moves.
        held = capabilities.load(path, create=False)
        for cid in held_ids:
            *history, saved = held[cid]["event_history"]
            assert saved["type"] == capabilities.CONDITION_PASSED_EVENT
            assert saved["timestamp"] == early_at
            assert {**held[cid], "event_history": history} == before[cid]

    later_at = boundary + DAY
    later = renewal_conditions.settle(now=later_at, path=path, env={}, acting={})
    assert later["still_held"] == []
    assert {done["capability_id"]: done["action"] for done in later["settled"]} == dict.fromkeys(
        held_ids, "renewed"
    )
    after = capabilities.load(path, create=False)
    for cid in held_ids:
        assert after[cid]["expiry"] == later_at + ttl > before[cid]["expiry"]
        assert capabilities.pending_condition(after[cid]) is None
    again = renewal_conditions.settle(now=later_at + DAY, path=path, env={}, acting={})
    assert again["settled"] == []
    assert capabilities.load(path, create=False) == after


def test_a_hold_runs_to_the_stop_its_condition_names(tmp_path):
    path = tmp_path / "caps.json"
    capabilities.register(WATCH[1], {"status": "generated"}, path=path)
    # stall-watcher carries no expiry: without a stop there is nothing to renew.
    with pytest.raises(ValueError, match="carries no expiry"):
        _renew(path, _hold(stop=None))
    got = _renew(path, _hold())
    assert got["previous_expiry"] is None
    row = json.loads(path.read_text())
    row = row["capabilities"][WATCH[1]]
    assert capabilities.utc_date(row["expiry"] - 1) == "2027-07-16"
    assert row.get("activation_deadline") is None
    assert capabilities.pending_condition(row)["condition"]["stop"] == "2027-07-16"
    # Well past the 90 days a hold used to last, the row is still live; after the stop it is not.
    assert not capabilities.capability_expired(row, now=NOW + 120 * DAY)
    assert capabilities.capability_expired(row, now=row["expiry"])


@pytest.mark.parametrize("stop", ["2026-12-01", "2028-01-01", "June 30"])
def test_a_stop_is_a_date_ahead_and_never_open_ended(tmp_path, stop):
    path = tmp_path / "caps.json"
    capabilities.register(WATCH[1], {"status": "generated"}, path=path)
    with pytest.raises(ValueError, match="stop"):
        _renew(path, _hold(stop=stop))
    assert "expiry" not in json.dumps(
        json.loads(path.read_text())["capabilities"][WATCH[1]]["event_history"]
    )


@pytest.mark.parametrize("vetoed", [*lh.STOP_NOTES, *lh.RECOVERY_NOTES])
def test_a_veto_holds_both_notes_and_clearing_it_releases_both(tmp_path, vetoed):
    pair = lh.STOP_NOTES if vetoed in lh.STOP_NOTES else lh.RECOVERY_NOTES
    path = tmp_path / "lane-hooks.json"
    other = ("opener:start", "role-triage")

    def sides():
        state = lh.load_state(path)
        return [
            [lh.arm(h, c, f"o/r#{n}", lh.status_of(state, h, c)) for n in range(40)]
            for h, c in pair
        ]

    assert lh.veto(*vetoed, path=path)["status"] == "vetoed"
    assert sides() == [["hold"] * 40] * 2
    lh.veto(*vetoed, path=path, clear=True)
    assert sides()[0] == sides()[1] and "invoke" in sides()[0]
    # A capability with its own draw is vetoed alone.
    lh.veto(*other, path=path)
    assert "invoke" in sides()[0]
