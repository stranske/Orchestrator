"""runtime-ac-checks pre-merge check (owner decision 2026-12-12, restart option A "pre-merge").

The closer asks `premerge_status` before every merge; a population issue's checks run once per
(PR, head) in a detached process, and the closer defers until a result exists. These tests pin the
gate's drain (a run that dies or outlives its timeout ends the wait as `lost`), the kill switch, the
classification the closer acts on, and the arrival line the arm waits on."""

from __future__ import annotations

import contextlib
import json

import runtime_ac_gate as g

NODE_ISSUE = (
    "## Acceptance criteria\n- [ ] `pytest tests/test_reader.py::test_empty_input` passes\n"
)
PROSE_ISSUE = "## Acceptance criteria\n- [ ] the docs read better\n"
HEAD = "a" * 40


def _env(tmp_path, **extra):
    return {"ORCH_STATE_DIR": str(tmp_path), **extra}


def test_kill_switch_answers_off_and_spawns_nothing(tmp_path):
    spawned = []
    got = g.premerge_status(
        "o/r#5",
        HEAD,
        issue="o/r#1",
        issue_body=NODE_ISSUE,
        env=_env(tmp_path, ORCH_RUNTIME_AC_PREMERGE="0"),
        spawn=lambda *a: spawned.append(a) or 1,
    )
    assert got == {"state": "off"} and spawned == []


def test_an_issue_with_no_executable_check_is_not_applicable_and_never_waits(tmp_path):
    spawned = []
    got = g.premerge_status(
        "o/r#5",
        HEAD,
        issue="o/r#1",
        issue_body=PROSE_ISSUE,
        env=_env(tmp_path),
        spawn=lambda *a: spawned.append(a) or 1,
    )
    assert got["state"] == "not_applicable" and spawned == []


def test_first_ask_spawns_one_run_and_later_asks_wait_on_it(tmp_path):
    spawned = []
    env = _env(tmp_path)
    ask = lambda now: g.premerge_status(  # noqa: E731
        "o/r#5",
        HEAD,
        issue="o/r#1",
        issue_body=NODE_ISSUE,
        env=env,
        now=now,
        spawn=lambda *a: spawned.append(a) or 1,  # pid 1 is always alive
    )
    first = ask(1000)
    assert first["state"] == "running" and len(spawned) == 1
    again = ask(1300)
    assert again["state"] == "running" and again["waited_s"] == 300 and len(spawned) == 1


def test_a_run_that_outlives_its_timeout_drains_as_lost(tmp_path):
    """Latched-gate question 2: the wait clears without the run ever answering."""
    env = _env(tmp_path)
    kw = dict(issue="o/r#1", issue_body=NODE_ISSUE, env=env, spawn=lambda *a: 1)
    g.premerge_status("o/r#5", HEAD, now=0, **kw)
    got = g.premerge_status("o/r#5", HEAD, now=g.PREMERGE_RUN_TIMEOUT_S, **kw)
    assert got["state"] == "lost" and got["released_at"] == g.PREMERGE_RUN_TIMEOUT_S


def test_a_dead_run_drains_as_lost_after_a_minute(tmp_path):
    env = _env(tmp_path)
    kw = dict(issue="o/r#1", issue_body=NODE_ISSUE, env=env, spawn=lambda *a: 2**22 + 12345)
    g.premerge_status("o/r#5", HEAD, now=0, **kw)
    assert g.premerge_status("o/r#5", HEAD, now=30, **kw)["state"] == "running"
    assert g.premerge_status("o/r#5", HEAD, now=90, **kw)["state"] == "lost"


def test_a_finished_run_is_released_once_and_its_delay_counts(tmp_path):
    env = _env(tmp_path)
    kw = dict(issue="o/r#1", issue_body=NODE_ISSUE, env=env, spawn=lambda *a: 1)
    g.premerge_status("o/r#5", HEAD, now=100, **kw)
    path = g.premerge_path("o/r#5", HEAD, env)
    rec = json.loads(path.read_text())
    rec.update(state="confirmed", finished_at=400, head_failure={"failing_nodes": ["t::a"]})
    path.write_text(json.dumps(rec))
    got = g.premerge_status("o/r#5", HEAD, now=1000, **kw)
    assert got["state"] == "confirmed" and got["released_at"] == 1000
    assert g.premerge_status("o/r#5", HEAD, now=2000, **kw)["released_at"] == 1000
    rep = g.premerge_report(env=env, post_merge=[], hold_arm=lambda issue: True)
    assert (rep["confirmed"], rep["checked"], rep["released"]) == (1, 1, 1)
    assert rep["delay_median_min"] == 15.0
    line = g.format_premerge_report(rep)
    assert line.startswith("pre-merge: confirmed merge-head failures 1 of 1 merge heads checked")


def test_a_drained_report_prints_zero_of_zero_not_silence(tmp_path):
    """Latched-gate question 4: the empty reading is a printed number."""
    line = g.format_premerge_report(g.premerge_report(env=_env(tmp_path)))
    assert "confirmed merge-head failures 0 of 0 merge heads checked" in line
    assert "0 released" in line


def test_classify_holds_only_a_confirmed_failure():
    hf = {
        "reproduced": True,
        "ci_collected": False,
        "ci_collection_source": "pr_shards",
        "failing_nodes": ["t::a"],
    }
    assert g.classify_premerge({"status": "executed", "head_failure": hf})["state"] == "confirmed"
    flaky = {**hf, "reproduced": False}
    got = g.classify_premerge({"status": "executed", "head_failure": flaky})
    assert got["state"] == "failed_unconfirmed" and got["head_failure_state"] == "flaky"
    ci = {**hf, "ci_collected": True}
    assert g.classify_premerge({"status": "executed", "head_failure": ci})["state"] == (
        "failed_unconfirmed"
    )
    assert g.classify_premerge({"status": "executed", "verdict": "PASS"})["state"] == "pass"
    assert g.classify_premerge({"status": "planned"})["state"] == "no_verdict"


def test_hold_text_names_the_nodes_and_output_and_the_reason_never_reads_as_time_only():
    rec = {
        "state": "confirmed",
        "head": HEAD,
        "head_failure": {
            "failing_nodes": ["tests/t.py::test_expected_pending_value"],
            "summary": ["FAILED tests/t.py::test_expected_pending_value - assert 1 == 2"],
        },
    }
    text = g.premerge_hold_text(rec)
    assert "`tests/t.py::test_expected_pending_value`" in text and "assert 1 == 2" in text
    reason = g.premerge_hold_reason(rec).lower()
    # closer-core TIME_REFUSALS: a hold reason containing one would wait an hour instead of repairing
    for word in ("review floor", "pending", "in progress", "queued", "expected"):
        assert word not in reason
    assert g.premerge_hold_text({**rec, "state": "pass"}) is None


def test_premerge_run_writes_the_classified_record(tmp_path, monkeypatch):
    env = _env(tmp_path)
    g.premerge_status(
        "o/r#5", HEAD, issue="o/r#1", issue_body=NODE_ISSUE, env=env, now=10, spawn=lambda *a: 1
    )
    g.spec_path("o/r#5", env=env).parent.mkdir(parents=True, exist_ok=True)
    g.spec_path("o/r#5", env=env).write_text("{}")  # exists: no authoring, no gh call

    class Prov:
        @staticmethod
        @contextlib.contextmanager
        def temporary_exact_head_worktree(target, head):
            assert (target, head) == ("o/r#5", HEAD)
            yield str(tmp_path / "wt")

    hf = {
        "reproduced": True,
        "ci_collected": False,
        "ci_collection_source": "pr_shards",
        "failing_nodes": ["t::a"],
    }
    monkeypatch.setattr(
        g,
        "observe_shadow_spec",
        lambda *a, **k: {"status": "executed", "verdict": "FAIL", "head_failure": hf},
    )
    rec = g.premerge_run(
        "o/r#5",
        HEAD,
        "o/r#1",
        env=env,
        provision_mod=Prov,
        gh=lambda args: (_ for _ in ()).throw(AssertionError(args)),
    )
    assert rec["state"] == "confirmed" and rec["started_at"] == 10 and "pid" not in rec
    assert json.loads(g.premerge_path("o/r#5", HEAD, env).read_text())["state"] == "confirmed"


def test_premerge_run_failure_is_no_verdict_never_a_hold(tmp_path):
    env = _env(tmp_path)

    class Broken:
        @staticmethod
        def temporary_exact_head_worktree(target, head):
            raise RuntimeError("checkout failed")

    g.spec_path("o/r#5", env=env).parent.mkdir(parents=True, exist_ok=True)
    g.spec_path("o/r#5", env=env).write_text("{}")
    rec = g.premerge_run("o/r#5", HEAD, "o/r#1", env=env, provision_mod=Broken)
    assert rec["state"] == "no_verdict" and "checkout failed" in rec["reason"]


# ---- lane_hooks closer:pre-merge (the arm) ---------------------------------------------------------

import capability_advisor  # noqa: E402
import lane_hooks as lh  # noqa: E402

CONFIRMED = {
    "state": "confirmed",
    "head": HEAD,
    "head_failure": {
        "failing_nodes": ["tests/t.py::test_a"],
        "summary": ["FAILED tests/t.py::test_a"],
    },
}


def test_the_pre_merge_hook_binds_runtime_ac_checks_and_names_its_caller():
    assert "runtime-ac-checks" in capability_advisor.SURFACE_BINDINGS[lh.CLOSER_PRE_MERGE_HOOK]
    assert capability_advisor.CONSULT_SITES[lh.CLOSER_PRE_MERGE_HOOK]["caller"].endswith(
        "closer_core.py"
    )
    assert lh.bound_hooks()[lh.CLOSER_PRE_MERGE_HOOK] == ["runtime-ac-checks"]


def test_the_pre_merge_preparer_is_the_hold_block_only_at_that_hook():
    at_pre = lh.hook_preparers(lh.CLOSER_PRE_MERGE_HOOK)["runtime-ac-checks"]
    assert at_pre is lh.premerge_hold_block
    assert lh.hook_preparers("closer:repair")["runtime-ac-checks"] is lh.runtime_ac_commands
    assert "`tests/t.py::test_a`" in lh.premerge_hold_block({"premerge": CONFIRMED})
    assert lh.premerge_hold_block({"premerge": {**CONFIRMED, "state": "pass"}}) is None
    assert lh.premerge_hold_block({}) is None


def test_at_decision_carries_the_failing_output_on_the_invoke_arm(monkeypatch):
    advise = lambda *a, **k: {  # noqa: E731
        "experiment_id": "advice:t",
        "capabilities": [{"capability_id": "runtime-ac-checks", "bound": True}],
    }
    monkeypatch.setattr(lh, "arm", lambda *a, **k: "invoke")
    got = lh.at_decision(
        lh.CLOSER_PRE_MERGE_HOOK,
        target="o/r#1",
        repository="o/r",
        text="x",
        context={"premerge": CONFIRMED},
        advise=advise,
        record=False,
        state={},
    )
    assert got["invoke"] == ["runtime-ac-checks"] and "FAILED tests/t.py::test_a" in got["append"]
    monkeypatch.setattr(lh, "arm", lambda *a, **k: "hold")
    got = lh.at_decision(
        lh.CLOSER_PRE_MERGE_HOOK,
        target="o/r#1",
        repository="o/r",
        text="x",
        context={"premerge": CONFIRMED},
        advise=advise,
        record=False,
        state={},
    )
    assert got["hold"] == ["runtime-ac-checks"] and got["append"] == ""


def _outcomes(tmp_path, rows):
    path = tmp_path / "outcomes.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


def test_premerge_outcome_reads_delivery_not_activity(tmp_path):
    day = 86400
    path = _outcomes(
        tmp_path,
        [
            {"issue": "o/r#1", "ts": 100, "disposition": "met", "pr": 5},  # delivered
            {"issue": "o/r#2", "ts": 100, "disposition": "parked"},  # not delivered
            {"issue": "o/r#3", "ts": 100, "disposition": "met", "pr": 6},  # reproduced post-merge
            {"issue": "o/r#4", "ts": 100, "disposition": "met", "pr": 7},
            {"issue": "o/r#4", "ts": 100 + 3 * day, "disposition": "followup"},  # back within 14 d
            {"issue": "o/r#5", "ts": 100, "disposition": "met", "pr": 8},  # met, nothing after it
            {"issue": "o/r#6", "ts": 100, "disposition": "obsolete"},
        ],
    )
    pm = [
        {
            "issue": "o/r#3",
            "created_ts": 200,
            "result": "FAIL",
            "main_tip": {"verdict": "reproduces"},
        },
        {
            "issue": "o/r#1",
            "created_ts": 200,
            "result": "FAIL",
            "main_tip": {"verdict": "superseded"},
        },
    ]
    read = lh.premerge_outcome(path, post_merge=pm, now=100 + 15 * day)
    assert [read(f"o/r#{i}", 50) for i in range(1, 7)] == [True, False, False, False, True, None]
    early = lh.premerge_outcome(path, post_merge=pm, now=100 + 5 * day)
    assert early("o/r#1", 50) is None  # 14-day window still open
    assert lh.HOOK_OUTCOME_READERS[lh.CLOSER_PRE_MERGE_HOOK] is lh.premerge_outcome


def test_false_fail_counts_a_hold_arm_confirmation_the_merged_change_then_passed(tmp_path):
    env = _env(tmp_path)
    root = g.premerge_dir(env)
    root.mkdir(parents=True)
    for n, issue in enumerate(["o/r#1", "o/r#2", "o/r#3", "o/r#4"]):
        rec = {"state": "confirmed", "issue": issue, "head": HEAD, "started_at": 100}
        (root / f"r{n}.json").write_text(json.dumps(rec))
    pm = [
        {"issue": "o/r#1", "created_ts": 200, "result": "PASS"},  # merged as-is, passed: false FAIL
        {"issue": "o/r#2", "created_ts": 200, "result": "FAIL"},  # failed again: upheld
        {"issue": "o/r#3", "created_ts": 50, "result": "PASS"},  # before the check: not counted
        {"issue": "o/r#4", "created_ts": 200, "result": "PASS"},  # invoke arm: the repair worked
    ]
    rep = g.premerge_report(env=env, post_merge=pm, hold_arm=lambda issue: issue != "o/r#4")
    assert (rep["confirmed_hold"], rep["false_fail"], rep["upheld"]) == (3, 1, 1)
    assert "false FAILs 1 (upheld 1) of 3 confirmed on the hold arm" in g.format_premerge_report(
        rep
    )


def test_the_pre_merge_arm_is_split_evenly_and_its_bar_is_significance_at_56():
    assert lh.HOLDBACK[lh.RAC_PRE_MERGE] == 0.5
    sides = [lh.arm(lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks", f"o/r#{n}") for n in range(400)]
    assert 170 < sides.count("invoke") < 230
    bar = lh.PREREGISTERED[lh.RAC_PRE_MERGE]
    assert (bar["per_arm"], bar["alpha"], bar["effect"]) == (56, 0.05, 0.25)
    short = {"invoke": {"judged": 3, "success": 3}, "hold": {"judged": 2, "success": 0}}
    assert "short (3 and 2 of 56 judged)" in lh.preregistered_readout(
        lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks", short, now=0
    )
    late = lh.preregistered_readout(
        lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks", short, now=1830000000
    )
    assert late.endswith("condition never arrived: 2 of 56")  # a stop rule, never a verdict
    full = {"invoke": {"judged": 56, "success": 40}, "hold": {"judged": 56, "success": 26}}
    assert lh.preregistered_readout(
        lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks", full, now=0
    ).endswith("PASS")


def test_the_review_line_carries_the_arrival_reading(monkeypatch):
    monkeypatch.setitem(lh.ARRIVAL_LINES, lh.RAC_PRE_MERGE, lambda: "; arrivals: X")
    cmp = {"invoke": {"judged": 0, "success": 0}, "hold": {"judged": 0, "success": 0}}
    line = lh._line(
        lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks", {"status": "active"}, "short", cmp, 0
    )
    assert line.endswith("; arrivals: X")
