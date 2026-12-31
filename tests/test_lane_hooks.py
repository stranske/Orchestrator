"""lane_hooks: capabilities active at a lane's decision point, compared, retired on evidence."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import capability_advisor
import lane_hooks as lh

BODY = """## Why
x

## Tasks
- [ ] fix the reader

## Acceptance criteria
- [ ] `tests/test_reader.py::test_empty_input` passes
- [ ] the docs say so
"""


def _answer(*caps: str, declined: tuple[str, ...] = ()) -> dict:
    return {
        "experiment_id": "advice:t",
        "capabilities": [{"capability_id": c, "bound": True} for c in caps]
        + [{"capability_id": c, "bound": True, "auto_declined": {"kind": "x"}} for c in declined],
    }


def test_the_repair_hook_is_bound_and_its_caller_is_declared():
    # runtime-ac-checks left both closer hooks on 2026-12-30 (owner decision, retired)
    assert "runtime-ac-checks" not in capability_advisor.SURFACE_BINDINGS["closer:repair"]
    assert capability_advisor.CONSULT_SITES["closer:repair"]["caller"].endswith("closer_core.py")
    # full-test program (owner, 2026-12-06): repo-playbook (hold arm strips it at the dispatcher)
    # and testgen-lane join deliberate-break-verifier
    assert sorted(lh.bound_hooks()["closer:repair"]) == [
        "deliberate-break-verifier",
        "frontend-verifier",
        "repo-playbook",
        "testgen-lane",
    ]
    assert set(lh.bound_hooks()["closer:repair"]) <= set(lh.PREPARERS)  # every bound cap can act


def test_the_opener_start_hook_is_bound_and_judged_on_the_closers_disposition():
    # F4 unbound 2026-12-12 (restart option A): a brief about the capability, not its mechanism
    assert "runtime-ac-checks" not in capability_advisor.SURFACE_BINDINGS["opener:start"]
    assert capability_advisor.CONSULT_SITES["opener:start"]["caller"].endswith("opener_core.py")
    # full-test program (owner, 2026-12-06): every lane-fit capability whose situation is a start
    assert sorted(lh.bound_hooks()["opener:start"]) == [
        "codemod-campaign",
        "cross-repo-coordination",
        "frontend-verifier",
        "repo-playbook",
        "role-triage",
        "testgen-lane",
    ]
    assert set(lh.bound_hooks()["opener:start"]) <= set(lh.PREPARERS)  # every bound cap can act
    assert lh.OUTCOME_READERS["opener"] is lh.closer_outcome


def test_a_pre_pr_surface_does_not_withhold_for_missing_pr_facts():
    """#1565 review: at opener:start no PR exists, so runtime-ac-checks' PR-size precondition is
    unevaluable; withholding on it would mean the hook never offers anything."""
    entry = {
        "capability_id": "runtime-ac-checks",
        "requires_pr": "nontrivial_change",
        "pr_requirement_met": None,
    }
    pre = {}
    offered, withheld = capability_advisor._apply_withhold_for_missing_pr_facts(
        [dict(entry)], pre, surface="opener:start"
    )
    assert [e["capability_id"] for e in offered] == ["runtime-ac-checks"] and withheld == []
    offered, withheld = capability_advisor._apply_withhold_for_missing_pr_facts(
        [dict(entry)], pre, surface="closer:repair"
    )
    assert offered == [] and [w["capability_id"] for w in withheld] == ["runtime-ac-checks"]


def test_the_commands_block_lists_every_named_command_past_twelve(monkeypatch):
    names = [f"tests/test_x.py::test_{i}" for i in range(13)]
    monkeypatch.setattr(lh, "_issue_commands", lambda context: names)
    for build in (lh.runtime_ac_commands,):
        text = build({"target": "o/r#1", "issue_body": "x"})
        assert all(f"`{n}`" in text for n in names), build.__name__


def test_runtime_ac_commands_names_the_issues_literal_test_nodes_only():
    text = lh.runtime_ac_commands({"target": "o/r#1", "issue_body": BODY})
    assert text.startswith(lh.RUNTIME_AC_BLOCK)
    assert "tests/test_reader.py::test_empty_input" in text
    assert "docs" not in text.split(lh.RUNTIME_AC_BLOCK, 1)[1]
    assert (
        lh.runtime_ac_commands({"target": "o/r#1", "issue_body": "## Tasks\n- [ ] prose"}) is None
    )
    assert lh.runtime_ac_commands({"target": "o/r#1"}) is None


def test_prepare_runs_before_the_draw_so_both_arms_come_from_one_population():
    recorded = []
    got = lh.offer(
        "closer:repair",
        target="o/r#1",
        repository="o/r",
        text="t",
        advise=lambda *a, **k: _answer("has-text", "no-text", "no-fn", declined=("off",)),
        recorder=lambda cid, exp, **kw: recorded.append((cid, kw["side"])),
        state={},
        prepare={"has-text": lambda ctx: "ADD", "no-text": lambda ctx: None},
    )
    assert got["not_applicable"] == ["no-text"] and got["no_invoker"] == ["no-fn"]
    assert got["declined"] == ["off"]
    assert [c for c, _ in recorded] == ["has-text"]  # only the applicable one gets an arm
    side = recorded[0][1]
    assert got[side] == ["has-text"]
    assert (got["payload"] == {"has-text": "ADD"}) == (side == "invoke")


def test_at_decision_appends_only_on_the_invoke_arm_and_never_raises():
    targets = [f"o/r#{n}" for n in range(40)]
    sides = set()
    for target in targets:
        got = lh.at_decision(
            "closer:repair",
            target=target,
            repository="o/r",
            text="t",
            advise=lambda *a, **k: _answer("cap"),
            recorder=lambda *a, **k: None,
            state={},
            prepare={"cap": lambda ctx: f"FOR {ctx['target']}"},
        )
        side = "invoke" if got["invoke"] else "hold"
        sides.add(side)
        assert (got["append"] == f"FOR {target}") == (side == "invoke")
        assert side == lh.arm("closer:repair", "cap", target)  # deterministic
    assert sides == {"invoke", "hold"}

    def boom(*a, **k):
        raise RuntimeError("down")

    got = lh.at_decision("closer:repair", target="o/r#1", repository="o/r", text="t", advise=boom)
    assert got["append"] == "" and "advisor unavailable" in got["error"]


def test_closer_outcome_reads_the_lanes_own_disposition(tmp_path):
    log = tmp_path / "outcomes.jsonl"
    rows = [
        {"issue": "o/r#1", "disposition": "met", "ts": 200},
        {"issue": "o/r#2", "disposition": "followup", "ts": 200},
        {"issue": "o/r#3", "disposition": "parked", "ts": 200},
        {"issue": "o/r#4", "disposition": "obsolete", "ts": 200},
        {"issue": "o/r#5", "disposition": "met", "ts": 50},  # before the arm: not this trial's
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\nnot json\n")
    read = lh.closer_outcome(log)
    assert [read(f"o/r#{n}", 100) for n in range(1, 7)] == [True, False, False, None, None, None]


def test_an_evidence_only_followup_reads_as_the_code_delivered(tmp_path):
    """2026-12-10: 9 of the 18 issues failing closer:revive/converge closed `followup` with only
    evidence left. closer-core now labels the remainder; only the closer's reader credits it."""
    log = tmp_path / "outcomes.jsonl"
    rows = [
        {"issue": "o/r#1", "disposition": "followup", "followup_kind": "evidence", "ts": 200},
        {"issue": "o/r#2", "disposition": "followup", "followup_kind": "code", "ts": 200},
        {"issue": "o/r#3", "disposition": "followup", "ts": 200},  # legacy row: unchanged
        {"issue": "o/r#4", "disposition": "parked", "followup_kind": "evidence", "ts": 200},
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    read = lh.closer_outcome(log)
    assert [read(f"o/r#{n}", 100) for n in range(1, 5)] == [True, False, False, False]
    # the salvage and stall readers already count any follow-up as merged; the label changes nothing
    assert [lh.salvage_outcome(log)(f"o/r#{n}", 100) for n in range(1, 5)] == [
        True,
        True,
        True,
        False,
    ]
    assert [lh.stall_outcome(log)(f"o/r#{n}", 100) for n in range(1, 5)] == [
        True,
        True,
        True,
        False,
    ]


def test_the_salvage_hook_is_bound_and_scored_on_whether_the_kept_part_merged(tmp_path):
    """2026-12-06: the closer's salvage dispatch is its own decision point. A salvage that works
    ends `followup` as often as `met`, so it has its own reader: both are a merged kept part."""
    assert capability_advisor.CONSULT_SITES["closer:salvage"]["caller"].endswith("closer_core.py")
    assert sorted(lh.bound_hooks()["closer:salvage"]) == [
        "deliberate-break-verifier",
        "frontend-verifier",
    ]
    assert set(lh.bound_hooks()["closer:salvage"]) <= set(lh.PREPARERS)
    assert lh.HOOK_OUTCOME_READERS["closer:salvage"] is lh.salvage_outcome
    log = tmp_path / "outcomes.jsonl"
    rows = [
        {"issue": "o/r#1", "disposition": "met", "ts": 200},
        {"issue": "o/r#2", "disposition": "followup", "ts": 200},
        {"issue": "o/r#3", "disposition": "parked", "ts": 200},
        {"issue": "o/r#4", "disposition": "obsolete", "ts": 200},
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    salvage, repair = lh.salvage_outcome(log), lh.closer_outcome(log)
    assert [salvage(f"o/r#{n}", 100) for n in range(1, 6)] == [True, True, False, None, None]
    assert repair("o/r#2", 100) is False  # the same row is a failure for a repair


def test_compare_uses_the_hooks_own_reader_before_the_lanes(monkeypatch):
    seen = []
    monkeypatch.setitem(
        lh.HOOK_OUTCOME_READERS, "closer:salvage", lambda: (lambda t, s: seen.append("salvage"))
    )
    monkeypatch.setitem(lh.OUTCOME_READERS, "closer", lambda: (lambda t, s: seen.append("closer")))
    ledger = {
        "cap": {
            "event_history": [
                {
                    "timestamp": 1,
                    "metadata": {"lane_hook": "closer:salvage", "arm": "hold", "target": "o/r#1"},
                },
                {
                    "timestamp": 1,
                    "metadata": {"lane_hook": "closer:repair", "arm": "hold", "target": "o/r#2"},
                },
            ]
        }
    }
    lh.compare("closer:salvage", "cap", ledger=ledger, now=10**9)
    lh.compare("closer:repair", "cap", ledger=ledger, now=10**9)
    assert seen == ["salvage", "closer"]


def test_first_assignment_starts_the_clock():
    ledger = {
        "cap": {
            "event_history": [
                {
                    "timestamp": 300,
                    "metadata": {"lane_hook": "closer:repair", "arm": "hold", "target": "o/r#1"},
                },
                {
                    "timestamp": 100,
                    "metadata": {"lane_hook": "closer:repair", "arm": "hold", "target": "o/r#1"},
                },
                {
                    "timestamp": 100,
                    "metadata": {"lane_hook": "other:x", "arm": "hold", "target": "o/r#2"},
                },
            ]
        }
    }
    assert lh.arm_records("closer:repair", "cap", ledger=ledger) == [
        {"target": "o/r#1", "arm": "hold", "ts": 100}
    ]


def _cmp(inv_ok: int, hold_ok: int, n: int = 40) -> dict:
    out = {
        "invoke": {"judged": n, "success": inv_ok, "assigned": n},
        "hold": {"judged": n, "success": hold_ok, "assigned": n},
    }
    out["uplift"] = (inv_ok - hold_ok) / n
    out["needed"] = lh.MIN_UPLIFT
    return out


def test_a_retirement_whose_uplift_recovered_is_withdrawn_not_applied(tmp_path):
    """Break demo: drop the re-check in review() and this capability is retired on day 7."""
    path = tmp_path / "state.json"
    hooks = {"closer:repair": ["cap"]}
    day = 86400
    first = lh.review(now=0, hooks=hooks, path=path, compare_fn=lambda h, c: _cmp(30, 31))
    assert first["rows"][0]["decision"] == "retire"
    later = lh.review(now=8 * day, hooks=hooks, path=path, compare_fn=lambda h, c: _cmp(36, 24))
    assert later["rows"][0]["decision"] == "withdrawn"
    assert later["rows"][0]["status"] == "active"
    assert "withdrawn" in later["lines"][0]


def test_vetoing_a_proposed_retirement_keeps_the_capability_active_and_collecting_evidence(
    tmp_path, monkeypatch
):
    """Regression (#2352 / #1588 review): vetoing a proposed retirement must keep the capability
    active (invoking its active share and collecting both arms), not turn it into a 0% hold-back.
    Break demo: advertise or route retirement veto through `veto()` (`status="vetoed"`) and
    invocations drop to 0/500 (fewer than `retired`) instead of matching `active`."""
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    path = lh.state_path()
    hook, cap = "closer:repair", "cap"
    hooks = {hook: [cap]}
    day = 86400
    flat = lambda h, c: _cmp(20, 22)  # noqa: E731

    proposed = lh.review(now=0, hooks=hooks, path=path, compare_fn=flat)
    assert proposed["rows"][0]["decision"] == "retire"
    # The proposal line must advertise the retirement-veto command, not the hold-back kill switch.
    assert f"lane_hooks.py veto-retirement {hook} {cap}" in proposed["lines"][0]

    # Run the advertised CLI command (idempotent even if run twice).
    assert lh.main(["veto-retirement", hook, cap]) == 0
    assert lh.main(["veto-retirement", hook, cap]) == 0

    state = lh.load_state(path)
    status = lh.status_of(state, hook, cap)
    assert status == "active"
    assert "retire_proposed_at" not in state[hook][cap]
    assert isinstance(state[hook][cap].get("retire_vetoed_at"), int)

    # Arms stay at the active share (~80%), strictly above retired (~20%) and never 0%.
    targets = [f"o/r#{n}" for n in range(500)]
    active_inv = sum(lh.arm(hook, cap, t, "active") == "invoke" for t in targets)
    retired_inv = sum(lh.arm(hook, cap, t, "retired") == "invoke" for t in targets)
    after_inv = sum(lh.arm(hook, cap, t, status) == "invoke" for t in targets)
    after_hold = 500 - after_inv
    assert after_inv == active_inv > retired_inv > 0
    assert after_hold > 0  # hold arm also keeps collecting evidence
    assert lh.arm_shares(hook, cap, status) == lh.arm_shares(hook, cap, "active")

    # Passing PROPOSAL_DAYS with no uplift still does not retire a retirement-vetoed capability.
    kept = lh.review(now=lh.PROPOSAL_DAYS * day, hooks=hooks, path=path, compare_fn=flat)
    assert kept["rows"][0]["status"] == "active"
    assert kept["rows"][0]["decision"] == "keep"
    assert "retirement vetoed" in kept["lines"][0]
    assert "retire_proposed_at" not in lh.load_state(path)[hook][cap]

    # Clearing the retirement veto lets a later review propose and apply retirement again.
    assert lh.main(["veto-retirement", hook, cap, "--clear"]) == 0
    assert "retire_vetoed_at" not in lh.load_state(path)[hook][cap]
    reproposed = lh.review(now=8 * day, hooks=hooks, path=path, compare_fn=flat)
    assert reproposed["rows"][0]["decision"] == "retire"
    retired = lh.review(now=(8 + lh.PROPOSAL_DAYS) * day, hooks=hooks, path=path, compare_fn=flat)
    assert retired["rows"][0]["status"] == "retired"

    # Vetoing retirement after it already applied restores active status without losing the veto.
    restored = lh.veto_retirement(hook, cap, path=path, now=20 * day)
    assert restored["status"] == "active" and restored["retire_vetoed_at"] == 20 * day

    # Explicit hold-back (`veto`) still disables invocations (0/500) and supersedes retirement veto.
    held = lh.veto(hook, cap, path=path)
    assert held["status"] == "vetoed"
    assert "retire_vetoed_at" not in held
    assert all(lh.arm(hook, cap, t, held["status"]) == "hold" for t in targets)
    # veto_retirement without --clear must not release a hold-back veto either.
    still_held_no_clear = lh.veto_retirement(hook, cap, path=path)
    assert still_held_no_clear["status"] == "vetoed"
    assert all(lh.arm(hook, cap, t, still_held_no_clear["status"]) == "hold" for t in targets)
    # Clearing a retirement veto never accidentally releases a hold-back veto.
    still_held = lh.veto_retirement(hook, cap, path=path, clear=True)
    assert still_held["status"] == "vetoed"


@pytest.mark.parametrize("pair_member", [*lh.STOP_NOTES, *lh.RECOVERY_NOTES])
def test_veto_retirement_applies_to_shared_draw_pair_and_clear_releases_both(tmp_path, pair_member):
    group = lh.STOP_NOTES if pair_member in lh.STOP_NOTES else lh.RECOVERY_NOTES
    path = tmp_path / "lane-hooks.json"
    # Put both into retired first so we prove veto_retirement restores and protects both together.
    lh.save_state(
        {h: {c: {"status": "retired", "retire_proposed_at": 100}} for h, c in group}, path
    )
    lh.veto_retirement(*pair_member, path=path, now=500)
    state = lh.load_state(path)
    for h, c in group:
        assert state[h][c]["status"] == "active"
        assert state[h][c]["retire_vetoed_at"] == 500
        assert "retire_proposed_at" not in state[h][c]
    lh.veto_retirement(*pair_member, path=path, clear=True)
    state = lh.load_state(path)
    for h, c in group:
        assert state[h][c]["status"] == "active"
        assert "retire_vetoed_at" not in state[h][c]


def test_every_bound_capability_starts_active_with_no_cap(tmp_path):
    """Owner direction 2026-12-06: activate everything, retire on evidence. No admission cap: ten
    capabilities at one hook are all active, and a flat one is retired only after the window."""
    path = tmp_path / "state.json"
    day = 86400
    caps = [f"c{i}" for i in range(10)]
    hooks = {"closer:repair": caps}
    short = lh.review(now=0, hooks=hooks, path=path, compare_fn=lambda h, c: _cmp(3, 2))
    assert {r["status"] for r in short["rows"]} == {"active"}
    flat = lambda h, c: _cmp(30, 30) if c == "c9" else _cmp(36, 24)  # noqa: E731
    lh.review(now=day, hooks=hooks, path=path, compare_fn=flat)
    done = lh.review(now=day + lh.PROPOSAL_DAYS * day, hooks=hooks, path=path, compare_fn=flat)
    status = {r["capability"]: r["status"] for r in done["rows"]}
    assert status.pop("c9") == "retired" and set(status.values()) == {"active"}
    # retired still draws invoke arms, so the evidence that could bring it back keeps arriving
    sides = [lh.arm("closer:repair", "c9", f"o/r#{n}", "retired") for n in range(200)]
    assert 0 < sides.count("invoke") < 80


def test_review_says_none_bound_rather_than_printing_nothing(tmp_path):
    out = lh.review(hooks={}, path=tmp_path / "s.json", write=False)
    assert out["lines"] == [
        "lane hooks: none bound (no `<lane>:<decision>` surface binds a capability)"
    ]


def test_the_weekly_section_is_off_under_its_kill_switch(monkeypatch):
    import switch_review

    monkeypatch.setenv("ORCH_LANE_HOOKS_REVIEW", "0")
    assert switch_review.lane_hooks_section()["status"] == "disabled"


# ---- failure gaps: where the next hook belongs ----------------------------------------------

NOW = 1795651200.0  # 2026-11-21T00:00Z; the rounds below are a day earlier
FAILING = {f"o/r#{n}" for n in range(30)}  # baseline 30 of 100 judged issues not met


def _rounds(tmp_path, items, ts="2026-11-20T00:00:00Z"):
    path = tmp_path / "rounds.jsonl"
    with path.open("a") as fh:
        fh.write(json.dumps({"ts": ts, "items": items}) + "\n")
    return path


def _items(action, numbers, reason="r"):
    return [{"target": f"o/r#{n}", "action": action, "reason": reason} for n in numbers]


def _gap_fixture(tmp_path):
    items = (
        _items("repair-dispatch", [*range(20), *range(30, 40)])  # 20 of 30 fail
        + _items("pr-final", [*range(15), *range(40, 45)])  # 15 of 20 fail, all inside repair's
        + _items("judge", [*range(15, 30), *range(45, 50)], "REST allowance exhausted; retry")
        + _items("followup", range(20, 45), "salvaged: the rest is filed")  # records the outcome
        + _items("pr-nudge", range(50, 80))  # all met: below baseline
        + _items("complete", range(80, 100), "closed with verifier PASS")
    )
    path = _rounds(tmp_path, items)
    _rounds(tmp_path, _items("revive", range(30)), ts="2026-09-01T00:00:00Z")  # out of window
    return path


def _gaps(path, **kw):
    return lh.failure_gaps(
        now=NOW,
        rounds_path=path,
        outcome=lambda t, since: t not in FAILING,
        bindings={"closer:repair": ["runtime-ac-checks"]},
        **kw,
    )


def test_gaps_list_decision_points_above_baseline_with_overlap_and_binding(tmp_path):
    out = _gaps(_gap_fixture(tmp_path))
    assert out["judged"] == 100 and abs(out["baseline"] - 0.30) < 1e-9
    rows = {r["action"]: r for r in out["rows"]}
    assert list(rows) == ["repair-dispatch", "pr-final"]  # ranked by failures above baseline
    assert rows["repair-dispatch"]["hook"] == "closer:repair"
    assert rows["repair-dispatch"]["bound"] == ["runtime-ac-checks"]
    assert rows["pr-final"]["bound"] == [] and rows["pr-final"]["shared_above"] == 1.0
    lines = lh.format_gaps(out)
    assert "baseline 30% not met over 100 judged issues" in lines[0]
    assert "expires " + lh.GAP_EXPIRES in lines[0]
    assert "UNBOUND" in lines[2] and "100% of its failing issues also in rows above" in lines[2]


def test_gaps_drop_infra_reasons_and_outcome_recording_actions(tmp_path, monkeypatch):
    """Break demo: drop GAP_INFRA (or `followup` from GAP_NON_DECISION) and that row appears."""
    path = _gap_fixture(tmp_path)
    actions = {r["action"] for r in _gaps(path)["rows"]}
    assert "judge" not in actions and "followup" not in actions and "revive" not in actions
    monkeypatch.setattr(lh, "GAP_INFRA", lh.re.compile(r"(?!)"))
    assert "judge" in {r["action"] for r in _gaps(path)["rows"]}


def test_gaps_say_so_when_nothing_fails_above_baseline_and_when_unreadable(tmp_path):
    path = _rounds(tmp_path, _items("pr-nudge", range(30, 60)) + _items("complete", range(30)))
    out = _gaps(path)
    assert out["rows"] == [] and out["judged"] == 60
    assert lh.format_gaps(out)[1] == "  no closer decision point fails above baseline"
    missing = lh.gaps_report(
        now=NOW, rounds_path=tmp_path / "absent.jsonl", outcome=lambda *a: True
    )
    assert missing["status"] == "unmeasured" and "unmeasured" in missing["lines"][0]


def test_gaps_skip_nan_timestamps_and_disclose_unreadable_lines(tmp_path):
    path = _gap_fixture(tmp_path)
    with path.open("a") as fh:
        fh.write('{"ts": NaN, "items": [{"target": "o/r#0", "action": "revive"}]}\n')
        fh.write("not json\n[1, 2]\n")
    out = _gaps(path)
    assert "revive" not in {r["action"] for r in out["rows"]}  # NaN is outside every window
    assert out["unreadable"] == 2 and out["status"] == "incomplete"
    assert "2 unreadable rounds line(s) skipped" in lh.format_gaps(out)[0]
    clean = tmp_path / "clean"
    clean.mkdir()
    whole = _gaps(_gap_fixture(clean))
    assert whole["status"] == "ok" and "unreadable" not in lh.format_gaps(whole)[0]


def test_a_reasonless_decision_is_labelled_by_its_same_round_predecessor(tmp_path):
    """closer-core's park-triage `revive` carried no reason until 2026-12-10, so the gaps report printed
    '(no reason)' for every revived issue. Break demo: drop the fallback and '(no reason)' returns.
    """
    items = []
    for n in range(30):  # half fail: above the 0% baseline of the `complete` rows below
        items += [
            {"target": f"o/r#{n}", "action": "triage:converge", "reason": f"judge text {n}"},
            {"target": f"o/r#{n}", "action": "revive"},
        ]
    items += [{"target": "o/r#99", "action": "revive"}]  # nothing before it in its round
    items += [
        {"target": f"o/r#{n}", "action": "revive", "reason": "converge: salvage of a closed PR"}
        for n in range(30, 32)
    ]
    items += _items("complete", range(100, 160), "closed with verifier PASS")
    path = _rounds(tmp_path, items)
    out = lh.failure_gaps(
        now=NOW,
        rounds_path=path,
        outcome=lambda t, since: int(t.split("#")[1]) % 2 == 0 or int(t.split("#")[1]) >= 100,
        bindings={},
    )
    row = next(r for r in out["rows"] if r["action"] == "revive")
    reasons = dict(row["reasons"])
    assert reasons.get("(unrecorded) after triage:converge") == 30
    assert "" not in reasons  # the lone #99 is ranked third, below the two shown
    text = "\n".join(lh.format_gaps(out))
    assert "(no reason)" not in text and "'(unrecorded) after triage:converge' (30)" in text
    # a reason-less decision with no predecessor in its round still prints as '(no reason)'
    (tmp_path / "alone").mkdir()
    alone = _rounds(
        tmp_path / "alone",
        [{"target": f"o/r#{n}", "action": "revive"} for n in range(30)]
        + _items("complete", range(100, 160), "closed with verifier PASS"),
    )
    out = lh.failure_gaps(
        now=NOW,
        rounds_path=alone,
        outcome=lambda t, since: int(t.split("#")[1]) % 2 == 0 or int(t.split("#")[1]) >= 100,
        bindings={},
    )
    row = next(r for r in out["rows"] if r["action"] == "revive")
    assert dict(row["reasons"]) == {"": 30}
    assert "'(no reason)' (30)" in "\n".join(lh.format_gaps(out))


def test_a_rate_equal_to_a_zero_or_full_baseline_is_not_a_gap(tmp_path):
    path = _rounds(tmp_path, _items("pr-nudge", range(30)))
    assert (
        lh.failure_gaps(now=NOW, rounds_path=path, outcome=lambda *a: True, bindings={})["rows"]
        == []
    )
    assert (
        lh.failure_gaps(now=NOW, rounds_path=path, outcome=lambda *a: False, bindings={})["rows"]
        == []
    )


def test_the_weekly_section_keeps_each_part_when_the_other_fails(monkeypatch):
    import switch_review

    monkeypatch.setenv("ORCH_LANE_HOOKS_REVIEW", "1")
    good_review = {"lines": ["review line"], "rows": [{"hook": "h"}]}
    good_gaps = {"status": "ok", "rows": [], "lines": ["gaps line"]}

    def boom(*a, **k):
        raise RuntimeError("down")

    monkeypatch.setattr(lh, "review", lambda **k: good_review)
    monkeypatch.setattr(lh, "gaps_report", boom)
    section = switch_review.lane_hooks_section()
    assert section["status"] == "ok" and section["rows"] == good_review["rows"]
    assert section["lines"][0] == "review line" and "unmeasured" in section["lines"][1]
    assert section["gaps"]["status"] == "unmeasured"

    monkeypatch.setattr(lh, "review", boom)
    monkeypatch.setattr(lh, "gaps_report", lambda **k: good_gaps)
    section = switch_review.lane_hooks_section()
    assert section["status"] == "unknown" and section["lines"][-1] == "gaps line"


def test_the_gaps_cli_prints_the_list_and_never_runs_the_review(monkeypatch, capsys):
    def no_review(**k):
        raise AssertionError("gaps must not apply promotions")

    monkeypatch.setattr(lh, "review", no_review)
    monkeypatch.setattr(lh, "gaps_report", lambda **k: {"lines": ["gap a", "gap b"]})
    assert lh.main(["gaps"]) == 0
    assert capsys.readouterr().out.splitlines() == ["gap a", "gap b"]


def test_repo_playbook_block_resolves_an_issue_target_and_is_none_for_an_uncovered_repo(
    monkeypatch,
):
    import repo_knowledge

    registry = {"repos": {"o/r": {"summary": "A covered repo.", "base_branch": "main"}}}
    monkeypatch.setattr(repo_knowledge, "load", lambda *a, **k: registry)
    block = lh.repo_playbook_block({"target": "o/r#123", "lane": "opener"})
    assert block and "REPO PLAYBOOK (o/r)" in block and "Base branch: main" in block
    assert lh.repo_playbook_block({"target": "x/y#1", "lane": "opener"}) is None
    assert lh.repo_playbook_block({"lane": "opener"}) is None


def test_repo_playbook_draws_no_arm_where_agents_md_already_carries_it(monkeypatch):
    """Owner decision 2026-12-12: on Workflows the hold arm is no control (AGENTS.md carries the
    block), so the preparer is not applicable there and no arm is drawn; the dispatcher still
    injects. Break demo: drop the PLAYBOOK_ARMLESS_REPOS check and Workflows gets a hold arm."""
    import repo_knowledge

    registry = {
        "repos": {
            "stranske/Workflows": {"summary": "Workflows.", "base_branch": "main"},
            "stranske/Counter_Risk": {"summary": "Counter risk.", "base_branch": "main"},
        }
    }
    monkeypatch.setattr(repo_knowledge, "load", lambda *a, **k: registry)
    assert "stranske/Workflows" in lh.PLAYBOOK_ARMLESS_REPOS
    assert lh.repo_playbook_block({"target": "stranske/Workflows#9", "lane": "opener"}) is None
    kept = lh.repo_playbook_block({"target": "stranske/Counter_Risk#9", "lane": "opener"})
    assert kept and "REPO PLAYBOOK (stranske/Counter_Risk)" in kept
    # Not applicable means no marker: the dispatcher keeps injecting on Workflows.
    for side in ("invoke", "hold"):
        monkeypatch.setattr(lh, "arm", lambda h, c, t, s, side=side: side)
        got = lh.at_decision(
            "opener:start",
            target="stranske/Workflows#9",
            repository="stranske/Workflows",
            text="brief",
            prepare={"repo-playbook": lh.repo_playbook_block},
            advise=lambda *a, **k: _answer("repo-playbook"),
            record=False,
            state={},
        )
        assert "repo-playbook" in got["not_applicable"], got
        assert lh.PLAYBOOK_HOLD_MARKER not in got["append"]


def test_an_arm_inside_its_outcome_window_is_maturing_not_judged():
    """Break demo: drop the JUDGE_AFTER_HOURS cutoff in compare() and the young success is judged."""
    day = 86400
    now = 10 * day
    ledger = {
        "cap": {
            "event_history": [
                {
                    "timestamp": now - 3 * day,
                    "metadata": {"lane_hook": "closer:repair", "arm": "hold", "target": "o/r#1"},
                },
                {
                    "timestamp": now - 3600,
                    "metadata": {"lane_hook": "closer:repair", "arm": "hold", "target": "o/r#2"},
                },
            ]
        }
    }
    got = lh.compare("closer:repair", "cap", outcome=lambda t, ts: True, ledger=ledger, now=now)
    assert got["hold"] == {
        "assigned": 2,
        "judged": 1,
        "success": 1,
        "maturing": 1,
        "rate": 1.0,
    }


def test_the_line_says_how_many_per_arm_the_base_rate_needs():
    assert lh.per_arm_needed(0.65) == 182  # 2 * .65 * .35 * (2 / .10)^2
    assert lh.per_arm_needed(None) is None
    assert lh.per_arm_needed(1.0) == lh.per_arm_needed(0.95)  # an early 100% is not a variance
    cmp = {
        "invoke": {"judged": 5, "success": 5, "assigned": 5, "maturing": 2},
        "hold": {"judged": 9, "success": 8, "assigned": 10, "maturing": 1},
        "per_arm_for_min_uplift": 182,
    }
    line = lh._line("closer:repair", "cap", {"status": "active"}, "short", cmp, 0)
    assert "short: 5 of 30 per arm" in line
    assert "needs ~182 judged per arm" in line
    assert "(5 assigned, 2 maturing)" in line


# --- full-test program, Wave 1 (2026-12-06): brief preparers for lane-fit capabilities ---------


def _ctx(body: str = BODY, title: str = "Fix the reader", labels=(), target="o/Counter_Risk#5"):
    return {"issue_body": body, "title": title, "labels": list(labels), "target": target}


def test_testgen_fires_on_test_work_and_names_the_gate():
    import testgen_lane

    body = "## Tasks\n- [ ] add tests for the empty input\n- [ ] raise coverage of reader.py\n"
    block = lh.testgen_block(_ctx(body, title="Add tests for the reader"))
    assert block and str(testgen_lane.TESTGEN_GATE) in block
    # a fix whose acceptance names a test is implementation work, not test generation
    assert lh.testgen_block(_ctx()) is None
    assert lh.testgen_block(_ctx(body, title="Fix the reader")) is None
    assert lh.testgen_block(_ctx("## Tasks\n- [ ] x\n", labels=["testgen"])) is not None


def test_cross_repo_needs_another_fleet_repo_and_a_dependency_word():
    body = "## Tasks\n- [ ] bump the pin so Manager-Database consumes the new schema\n"
    block = lh.cross_repo_block(_ctx(body))
    assert block and "Manager-Database" in block
    # its own repo named, or another repo named without a dependency, is not cross-repo work
    assert lh.cross_repo_block(_ctx("## Tasks\n- [ ] pin Counter_Risk deps\n")) is None
    assert lh.cross_repo_block(_ctx("## Tasks\n- [ ] like Manager-Database does it\n")) is None
    assert lh.cross_repo_block(_ctx("## Tasks\n- [ ] x\n", labels=["cross-repo"])) is not None


def test_codemod_fires_on_a_repeated_change_and_not_on_a_single_edit():
    assert lh.codemod_block(_ctx("## Tasks\n- [ ] replace every call site of load_v1\n"))
    assert lh.codemod_block(_ctx("## Tasks\n- [ ] rename the old flag in 40 occurrences\n"))
    assert lh.codemod_block(_ctx()) is None
    assert lh.codemod_block(_ctx("## Tasks\n- [ ] x\n", labels=["codemod"])) is not None
    # the three looser-rule hits on 227 real starts (2026-12-06) were all of these shapes: an
    # error that must surface from every caller, and a check that every occurrence carries a flag
    for body in (
        "- [ ] the error must surface from every caller (`runner.py:686`)\n",
        '- [ ] `rg -n "x.py" docs/` shows every occurrence carrying `--repo`\n',
    ):
        assert lh.codemod_block(_ctx("## Tasks\n" + body)) is None, body
    body = "## Tasks\n- [ ] update every caller\n"
    assert lh.codemod_block(_ctx(body, title="Raise coverage of reader")) is None


def test_codemod_fires_on_one_fix_applied_at_each_of_many_sites():
    """2026-12-07: the fleet writes one-fix-many-sites issues as a count plus an "at each" task
    (Workflows#5552: 21 alerts across 12 files). 8 of 244 local starts had this shape, all of them
    zizmor remediation series; the verb-then-every rule matched none."""
    body = (
        "Remediate all 21 open template-injection alerts (19 alerts across 12 files).\n\n"
        "## Tasks\n- [ ] At each cited `file:line`, move the expression into an `env:` entry\n"
    )
    assert lh.codemod_block(_ctx(body, title="zizmor: template-injection (21 alerts)"))
    # a count with no per-site task, or a per-site task over a handful of sites, is not a codemod
    assert (
        lh.codemod_block(_ctx("27 scripts import it.\n\n## Tasks\n- [ ] In `f`, skip x\n")) is None
    )
    few = "## Tasks\n- [ ] For each of the 3 sites, rename x\n"
    assert lh.codemod_block(_ctx(few)) is None


def test_epic_fires_at_twelve_tasks_or_an_epic_title():
    twelve = "## Tasks\n" + "".join(f"- [ ] task {i}\n" for i in range(12))
    eleven = "## Tasks\n" + "".join(f"- [ ] task {i}\n" for i in range(11))
    assert "12 tasks" in lh.epic_block(_ctx(twelve))
    assert lh.epic_block(_ctx(eleven)) is None
    assert lh.epic_block(_ctx(title="[Epic] reader rewrite")) is not None


def test_epic_counts_top_level_tasks_not_their_nested_steps():
    """sync-core's finding issues nest each fix's steps under it (stranske/Ready#689: 2 tasks and
    11 sub-steps); those are already decomposed, not epics. Break demo: count `_tasks` again in
    is_epic_sized and the nested body below reads epic-sized."""
    nested = "## Tasks\n" + "".join(
        f"- [ ] fix {i}\n" + "".join(f"  - [ ] step {i}.{j}\n" for j in range(6)) for i in range(2)
    )
    assert lh.epic_block(_ctx(nested)) is None
    # an indented section whose checkboxes all share one indent is still counted in full
    indented = "## Tasks\n" + "".join(f"  - [ ] task {i}\n" for i in range(12))
    assert "12 tasks" in lh.epic_block(_ctx(indented))
    # twelve top-level tasks with sub-steps under them: twelve, not their sum
    deep = "## Tasks\n" + "".join(f"- [ ] task {i}\n  - [ ] sub\n" for i in range(12))
    assert "12 tasks" in lh.epic_block(_ctx(deep))


def test_playbook_is_added_by_the_dispatcher_on_invoke_and_removed_on_hold(monkeypatch):
    """The playbook never rides in `append` (the dispatcher adds it to every brief); its HOLD arm
    carries the marker so the dispatcher leaves it out. Break demo: drop the marker branch in
    at_decision and the hold case fails; drop the DISPATCHER_APPLIED filter and invoke fails."""
    prep = {"repo-playbook": lambda c: "PLAYBOOK", "testgen-lane": lambda c: "TESTGEN"}
    advise = lambda *a, **k: _answer("repo-playbook", "testgen-lane")  # noqa: E731
    for side, want_marker in (("invoke", False), ("hold", True)):
        monkeypatch.setattr(lh, "arm", lambda h, c, t, s, side=side: side)
        got = lh.at_decision(
            "opener:start",
            target="o/r#1",
            repository="o/r",
            text="t",
            prepare=prep,
            advise=advise,
            record=False,
            state={},
        )
        assert "PLAYBOOK" not in got["append"]
        assert (lh.PLAYBOOK_HOLD_MARKER in got["append"]) is want_marker, (side, got["append"])
        assert ("TESTGEN" in got["append"]) is (side == "invoke")


def test_strip_playbook_hold_round_trips():
    assert lh.strip_playbook_hold("brief") == ("brief", False)
    assert lh.strip_playbook_hold("brief\n\n" + lh.PLAYBOOK_HOLD_MARKER) == ("brief", True)


def _arm_event(hook, target, side):
    meta = {"lane_hook": hook, "arm": side, "target": target}
    return {"timestamp": 1, "metadata": meta}


def test_coverage_names_each_capabilitys_first_missing_step():
    """Latched-gate check, question 4: zero hooked, some hooked and all hooked all render."""
    hooks = {"opener:start": ["runtime-ac-checks", "testgen-lane", "docs-drift-fix-agent"]}
    ledger = {"runtime-ac-checks": {"event_history": [_arm_event("opener:start", "o/r#1", "hold")]}}
    out = lh.coverage(ledger=ledger, hooks=hooks, own={})
    rows = {r["capability"]: r for r in out["rows"]}
    assert rows["runtime-ac-checks"]["stops_at"] == "" and rows["runtime-ac-checks"]["hold"] == 1
    assert rows["testgen-lane"]["stops_at"] == "no_arm_yet"
    assert rows["docs-drift-fix-agent"]["stops_at"] == "no_invoker"  # bound, no preparer
    assert rows["adversarial-review"]["stops_at"] == "unbound"
    assert (out["hooked"], out["wired"], out["total"]) == (1, 2, len(lh.LANE_FIT))
    assert lh.format_coverage(out)[0].startswith(f"hooked: 1 of {len(lh.LANE_FIT)}")
    empty = lh.coverage(ledger={}, hooks={}, own={})
    assert lh.format_coverage(empty)[0].startswith(f"hooked: 0 of {len(lh.LANE_FIT)}")
    full_hooks = {"h:x": list(lh.LANE_FIT)}
    full_ledger = {
        c: {"event_history": [_arm_event("h:x", "o/r#1", "invoke")]} for c in lh.LANE_FIT
    }
    full = lh.coverage(ledger=full_ledger, hooks=full_hooks, own={})
    hookable = sum(1 for c in lh.LANE_FIT if c in lh.PREPARERS)
    assert full["hooked"] == hookable and full["wired"] == hookable


def test_the_coverage_cli_prints_the_pass_number(monkeypatch, capsys):
    monkeypatch.setattr(lh, "coverage", lambda: {"total": 3, "hooked": 1, "wired": 2, "rows": []})
    assert lh.main(["coverage"]) == 0
    assert capsys.readouterr().out.startswith("hooked: 1 of 3")


def test_the_coverage_json_names_each_missing_step(monkeypatch, capsys):
    """Read by ~/.codex/bin/fleet-status.py; a fully hooked set prints an empty `missing` list."""
    rows = [
        {"capability": "a", "hooks": ["h:x"], "invoke": 1, "hold": 0, "stops_at": ""},
        {"capability": "b", "hooks": [], "invoke": 0, "hold": 0, "stops_at": "unbound"},
    ]
    monkeypatch.setattr(lh, "coverage", lambda: {"total": 2, "hooked": 1, "wired": 1, "rows": rows})
    assert lh.main(["coverage", "--json"]) == 0
    got = json.loads(capsys.readouterr().out)
    assert (got["hooked"], got["total"]) == (1, 2)
    assert got["missing"] == [{"capability": "b", "first_missing_step": "unbound"}]
    monkeypatch.setattr(
        lh, "coverage", lambda: {"total": 1, "hooked": 1, "wired": 1, "rows": rows[:1]}
    )
    lh.main(["coverage", "--json"])
    assert json.loads(capsys.readouterr().out)["missing"] == []


def test_frontend_preparer_applies_to_ui_files_from_the_pr_or_the_issue():
    block = lh.frontend_block(
        {
            "paths": ["frontend/src/routes/WorkspacePage.tsx", "api/x.py"],
            "issue_body": "see hub.html",
        }
    )
    assert "frontend/src/routes/WorkspacePage.tsx, hub.html" in block
    assert "frontend_verify.py --doctor" in block and "Frontend verification" in block
    assert lh.frontend_block({"paths": ["src/x.py"], "issue_body": "fix the parser"}) is None
    assert lh.frontend_block({"issue_body": "///probe-local-check.html"}).count("probe-local") == 1
    many = lh.frontend_block({"paths": [f"ui/C{n}.tsx" for n in range(6)]})
    assert "and 2 more" in many


def _triage_row(ts_s: float, target: str, action: str, reason: str = "two readings") -> str:
    rec = {"target": target, "action": action, "reason": reason, "priority": 3}
    row = {
        "ts": int(ts_s * 1e9),
        "triage_valid": True,
        "live_proposal": True,
        "recommendations": [rec],
    }
    return json.dumps(row)


def test_triage_verdict_uses_timestamp_before_append_order(tmp_path):
    now = 1_000 * 86400.0
    corpus = tmp_path / "triage-shadow.jsonl"
    work_now = _triage_row(now - 60, "o/r#1", "work_now")
    older_flag = _triage_row(now - 120, "o/r#1", "needs_scope")
    corpus.write_text(f"{work_now}\n{older_flag}\n")
    assert lh.triage_verdict("o/r#1", path=corpus, now=now)["action"] == "work_now"

    tied_flag = _triage_row(now - 60, "o/r#1", "needs_scope")
    with corpus.open("a") as stream:
        stream.write(f"{tied_flag}\n")
    assert lh.triage_verdict("o/r#1", path=corpus, now=now)["action"] == "needs_scope"


@pytest.mark.parametrize(
    "override",
    [
        {"ts": "bad timestamp"},
        {"ts": float("nan")},
        {"recommendations": 1},
        {"recommendations": [None]},
        {"recommendations": [{"target": "o/r#1", "action": []}]},
    ],
)
def test_triage_verdict_skips_malformed_candidates(tmp_path, override):
    now = 1_000 * 86400.0
    corpus = tmp_path / "triage-shadow.jsonl"
    malformed = json.loads(_triage_row(now - 60, "o/r#1", "work_now"))
    malformed.update(override)
    usable = _triage_row(now - 120, "o/r#1", "needs_scope")
    corpus.write_text(f"{usable}\n{json.dumps(malformed)}\n")
    assert lh.triage_verdict("o/r#1", path=corpus, now=now)["action"] == "needs_scope"


def test_triage_scope_block_reads_the_latest_verdict_and_applies_only_when_flagged(
    tmp_path, monkeypatch
):
    """role-triage at opener:start (2026-12-07): the brief carries the role's own scope verdict
    when its latest verdict for the issue, within TRIAGE_MAX_AGE_S, flags it; otherwise no arm."""
    import triage_shadow

    now = 1_000 * 86400.0
    corpus = tmp_path / "capability-program" / "triage-shadow.jsonl"
    corpus.parent.mkdir(parents=True)
    corpus.write_text(
        "\n".join(
            [
                "{cut first line of a tail read",
                _triage_row(now - 3 * 86400, "o/R#1", "work_now"),
                _triage_row(now - 2 * 86400, "o/R#1", "needs_scope", "fork: fix A or restore B"),
                _triage_row(now - 86400, "o/R#2", "work_now"),
                _triage_row(now - 9 * 86400, "o/R#3", "skip"),
                json.dumps({"ts": int((now - 60) * 1e9), "triage_valid": False}),
            ]
        )
        + "\n"
    )
    monkeypatch.setattr(triage_shadow, "corpus_path", lambda: corpus)
    monkeypatch.setattr(lh.time, "time", lambda: now)
    got = lh.triage_verdict("o/r#1")  # targets compare case-insensitively
    assert got["action"] == "needs_scope" and got["ts"] == now - 2 * 86400
    block = lh.triage_scope_block({"target": "o/R#1"})
    assert block and "`needs_scope`" in block and "fork: fix A or restore B" in block
    assert lh.triage_scope_block({"target": "o/R#2"}) is None  # work_now: nothing to add
    assert lh.triage_scope_block({"target": "o/R#3"}) is None  # older than the window
    assert lh.triage_scope_block({"target": "o/R#9"}) is None  # never triaged
    assert lh.PREPARERS["role-triage"] is lh.triage_scope_block
    corpus.unlink()
    assert lh.triage_scope_block({"target": "o/R#1"}) is None  # unreadable corpus: no arm


@pytest.mark.parametrize("flag", sorted(lh.TRIAGE_FLAGS))
def test_every_flagging_verdict_fresh_in_the_window_draws_a_block(tmp_path, monkeypatch, flag):
    import triage_shadow

    now = 1_000 * 86400.0
    corpus = tmp_path / "triage-shadow.jsonl"
    corpus.write_text(_triage_row(now - 3600, "o/r#1", flag, "why") + "\n")
    monkeypatch.setattr(triage_shadow, "corpus_path", lambda: corpus)
    monkeypatch.setattr(lh.time, "time", lambda: now)
    block = lh.triage_scope_block({"target": "o/r#1"})
    assert block and f"`{flag}`" in block


def test_a_replayed_proposal_never_overrides_a_live_verdict(tmp_path):
    """The triage_shadow CLI writes replayed proposals to the same corpus with live_proposal false;
    they are not the role's judgment of the live backlog."""
    now = 1_000 * 86400.0
    corpus = tmp_path / "triage-shadow.jsonl"
    replay = json.loads(_triage_row(now - 60, "o/r#1", "needs_scope"))
    replay["live_proposal"] = False
    corpus.write_text(
        _triage_row(now - 120, "o/r#1", "work_now") + "\n" + json.dumps(replay) + "\n"
    )
    assert lh.triage_verdict("o/r#1", path=corpus, now=now)["action"] == "work_now"


def test_the_read_reaches_the_whole_window_past_the_first_tail(tmp_path, monkeypatch):
    """A verdict six days old stays readable when newer rows fill more than one tail read."""
    now = 1_000 * 86400.0
    corpus = tmp_path / "triage-shadow.jsonl"
    filler = [_triage_row(now - 3600 - i, "o/r#2", "work_now", "x" * 200) for i in range(200)]
    old = _triage_row(now - 6 * 86400, "o/r#1", "needs_scope")
    corpus.write_text("\n".join([old, *filler]) + "\n")
    monkeypatch.setattr(lh, "TRIAGE_TAIL_BYTES", 4_000)  # far less than the 200 newer rows
    assert lh.triage_verdict("o/r#1", path=corpus, now=now)["action"] == "needs_scope"


@pytest.mark.parametrize(
    "bad_ts",
    [
        pytest.param({}, id="missing"),
        pytest.param({"ts": None}, id="null"),
        pytest.param({"ts": 0}, id="zero"),
    ],
)
def test_window_expansion_ignores_invalid_ts_on_the_tail_seek_boundary(
    tmp_path, monkeypatch, bad_ts
):
    """Unstamped rows at the seek point must not read as epoch 0 and stop the read early."""
    now = 1_000 * 86400.0
    corpus = tmp_path / "triage-shadow.jsonl"
    old = _triage_row(now - 6 * 86400, "o/r#1", "needs_scope")
    unstamped = {
        "triage_valid": True,
        "live_proposal": True,
        "recommendations": [],
        "pad": "x" * 200,
    }
    unstamped.update(bad_ts)
    # a run of unstamped rows wide enough that the first tail's seek lands inside it
    unstamped_run = [json.dumps(unstamped)] * 100
    fresh = [_triage_row(now - 3600 - i, "o/r#2", "work_now") for i in range(3)]
    corpus.write_text("\n".join([old, *unstamped_run, *fresh]) + "\n")
    monkeypatch.setattr(lh, "TRIAGE_TAIL_BYTES", 4_000)
    assert lh.triage_verdict("o/r#1", path=corpus, now=now)["action"] == "needs_scope"


def test_the_read_stops_at_the_window_and_never_reads_older_rows(tmp_path, monkeypatch):
    """The doubling stops once the tail's first stamped row predates the window: a corpus that is
    mostly old history is read in its tail, not whole, on every opener:start hook call."""
    now = 1_000 * 86400.0
    corpus = tmp_path / "triage-shadow.jsonl"
    history = [
        _triage_row(now - 30 * 86400 + i, "o/r#9", "work_now", "x" * 200) for i in range(400)
    ]
    fresh = [_triage_row(now - 3600 - i, "o/r#1", "needs_scope") for i in range(5)]
    corpus.write_text("\n".join([*history, *fresh]) + "\n")
    monkeypatch.setattr(lh, "TRIAGE_TAIL_BYTES", 8_000)
    lines = lh._window_lines(corpus, now)
    assert len(lines) < len(history) // 2
    assert lh.triage_verdict("o/r#1", path=corpus, now=now)["action"] == "needs_scope"


def test_an_unreadable_corpus_says_so_and_still_fails_open(tmp_path, capsys):
    unreadable = tmp_path / "triage-shadow.jsonl"
    unreadable.mkdir()  # opening a directory raises an OSError that is not FileNotFoundError
    assert lh.triage_verdict("o/r#1", path=unreadable, now=1.0) == {}
    assert "triage corpus unreadable" in capsys.readouterr().err
    assert lh.triage_verdict("o/r#1", path=tmp_path / "absent.jsonl", now=1.0) == {}
    assert capsys.readouterr().err == ""


# ---- remote starts: the brief rides in the issue's scope section (2026-12-13)

ISSUE = (
    "## Why (verified evidence)\n\nThe reader drops rows.\n\n"
    "## Scope\n\nFix the reader.\n\n"
    "## Tasks\n\n- [ ] fix it\n\n## Acceptance Criteria\n\n- [ ] it works\n"
)


def test_scope_brief_lands_at_the_end_of_the_first_scope_section():
    out = lh.scope_with_brief(ISSUE, "## Check order\nRepo A lands first.\n- [ ] not a task")
    scope, rest = out.split("## Tasks")
    assert scope.rstrip().endswith(lh.LANE_BRIEF_END)
    assert "Fix the reader.\n\n" + lh.LANE_BRIEF_START in scope
    # nothing the issue parser would read as a heading or a task enters the section
    assert "\nCheck order\n" in scope and "## Check order" not in scope
    assert "- not a task" in scope and "[ ]" not in scope
    assert rest == ISSUE.split("## Tasks")[1]
    # a second delivery replaces the first rather than stacking
    assert lh.scope_with_brief(out, "## Check order\nRepo A lands first.\n- [ ] not a task") == out
    again = lh.scope_with_brief(out, "B first.")
    assert again.count(lh.LANE_BRIEF_START) == 1 and "B first." in again and "Repo A" not in again


def test_scope_brief_stops_where_the_issue_parser_stops():
    """Workflows' parser reads a plain 'Tasks:' line as the Tasks heading and a bare 'Context'
    line as a scope heading. Ignoring alias lines would place the brief inside the task list."""
    plain = "Context\nwhy it matters\nTasks:\n- [ ] one\n"
    out = lh.scope_with_brief(plain, "Context\nbe careful")
    assert out.index(lh.LANE_BRIEF_END) < out.index("Tasks:")
    assert "be careful" in out and "\nContext.\n" in out  # the brief's own alias line is defused
    fenced = "## Scope\n\n```\n## Tasks\n```\nmore\n\n## Tasks\n- [ ] one\n"
    out = lh.scope_with_brief(fenced, "x")
    assert out.index(lh.LANE_BRIEF_START) > out.index("more")  # a fenced heading is not a boundary
    assert lh.scope_with_brief("## Tasks\n- [ ] one\n", "x") is None  # no scope: not delivered


_SUMMARY_START = "<!-- auto-status-summary:start -->"
_SUMMARY_END = "<!-- auto-status-summary:end -->"
_REMOTE_BRIEF_CASES = [
    (
        "quoted-boundary",
        "> ## Scope\r\n> Evidence\r\n>\r\n> > ### Tasks\r\n> - [ ] keep\r\n",
        "> > ## Tasks\nbrief sentinel",
        "> > ### Tasks",
    ),
    (
        "active-summary",
        "## Scope\nOutside\n"
        f"{_SUMMARY_START}>literally inline\n> ## Scope\n> Inside\n"
        f"> {_SUMMARY_END}\n## Tasks\nOutside task",
        "brief sentinel",
        "> " + _SUMMARY_END,
    ),
    (
        "summary-without-scope",
        f"## Scope\nOutside\n{_SUMMARY_START}\n## Tasks\n- [ ] keep\n{_SUMMARY_END}",
        "brief sentinel",
        None,
    ),
    (
        "nested-heading",
        "## Scope\n### Evidence\n### Context\nKeep this\n## Next\nOther\n## Tasks\n- [ ] keep",
        "brief sentinel\n> ```python\n> #### Acceptance\n> ~~~~\n```",
        "## Next",
    ),
    (
        "inferred-lists",
        "## Scope\nEvidence\n+ [ ] keep\n2) [x] keep too\n"
        "Expected results\n1. [ ] keep acceptance\n",
        "brief sentinel\n> + [ ] add\n2) [x] add\n1. add\n* add\n- add",
        "+ [ ] keep",
    ),
    (
        "empty-tasks",
        "## Scope\nEvidence\n- original task\nResult\n- original acceptance\n## Tasks\n",
        "brief sentinel",
        "- original task",
    ),
]


@pytest.mark.parametrize(
    "name,body,brief,boundary", _REMOTE_BRIEF_CASES, ids=[case[0] for case in _REMOTE_BRIEF_CASES]
)
def test_scope_brief_preserves_parser_boundaries(name, body, brief, boundary):
    out = lh.scope_with_brief(body, brief)
    if boundary is None:
        assert out is None
        return
    assert out is not None
    start, end = out.index(lh.LANE_BRIEF_START), out.index(lh.LANE_BRIEF_END)
    assert start < out.index("brief sentinel") < end < out.index(boundary)
    newline = "\r\n" if "\r\n" in body else "\n"
    assert out[start - 2 * len(newline) : start] == newline * 2
    assert out[: start - 2 * len(newline)] + out[end + len(lh.LANE_BRIEF_END) :] == body
    if name == "active-summary":
        assert start > out.index("> Inside")
    if name == "nested-heading":
        assert start > out.index("Keep this")
    assert lh.scope_with_brief(out, brief) == out
    assert lh.scope_with_brief(out, "replacement") == (
        out[:start] + newline.join([lh.LANE_BRIEF_START, "replacement", out[end:]])
    )


def test_a_remote_start_draws_no_arm_for_what_only_the_dispatcher_delivers(monkeypatch):
    monkeypatch.setattr(lh, "arm", lambda *a: "invoke")
    advise = lambda *a, **k: _answer("repo-playbook", "testgen-lane")  # noqa: E731
    prep = {"repo-playbook": lambda c: "PLAYBOOK", "testgen-lane": lambda c: "TESTGEN"}
    kw = dict(target="o/r#1", repository="o/r", text="t", advise=advise, record=False)
    local = lh.at_decision("opener:start", context={}, prepare=dict(prep), **kw)
    assert local["invoke"] == ["repo-playbook", "testgen-lane"]
    remote = lh.at_decision(
        "opener:start", context={"start_mode": lh.REMOTE_START}, prepare=dict(prep), **kw
    )
    assert remote["invoke"] == ["testgen-lane"]
    assert remote["not_applicable"] == ["repo-playbook"]
    assert remote["append"] == "TESTGEN"


def test_a_remote_start_draws_no_arm_for_a_brief_that_runs_a_tool_on_this_machine(monkeypatch):
    # testgen-lane's gate and frontend-verifier's tool are paths on this machine; a hosted runner
    # has neither, so on a remote start those briefs are not applicable, while a local start keeps
    # them. Uses the REAL preparers' text, so a brief that stops naming a local path fails here.
    monkeypatch.setattr(lh, "arm", lambda *a: "invoke")

    def advise(*a, **k):
        return _answer("testgen-lane", "frontend-verifier", "codemod-campaign")

    ctx = {
        "title": "Add tests and fix the button in web/App.tsx",
        "issue_body": "## Tasks\n- [ ] add tests for web/App.tsx\n",
    }
    prep = {
        "testgen-lane": lambda c: lh.TESTGEN_BLOCK.format(
            gate=Path.home() / "x" / "testgen_gate.py"
        ),
        "frontend-verifier": lambda c: lh.FRONTEND_BLOCK.format(files="web/App.tsx"),
        "codemod-campaign": lambda c: lh.CODEMOD_BLOCK,
    }
    kw = dict(target="o/r#1", repository="o/r", text="t", advise=advise, record=False)
    local = lh.at_decision("opener:start", context=dict(ctx), prepare=dict(prep), **kw)
    assert sorted(local["invoke"]) == ["codemod-campaign", "frontend-verifier", "testgen-lane"]
    remote = lh.at_decision(
        "opener:start",
        context={**ctx, "start_mode": lh.REMOTE_START},
        prepare=dict(prep),
        **kw,
    )
    assert remote["invoke"] == ["codemod-campaign"]
    assert sorted(remote["not_applicable"]) == ["frontend-verifier", "testgen-lane"]
    assert "~/" not in remote["append"] and str(Path.home()) not in remote["append"]


def test_names_local_path_reads_the_brief_text():
    assert lh.names_local_path(lh.FRONTEND_BLOCK)
    assert lh.names_local_path(f"run {Path(lh.__file__).resolve().parent}/testgen_gate.py")
    assert not lh.names_local_path(lh.CODEMOD_BLOCK)
    assert not lh.names_local_path(lh.EPIC_BLOCK)
    assert not lh.names_local_path(lh.CROSS_REPO_BLOCK)
