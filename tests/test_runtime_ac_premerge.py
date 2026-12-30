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
    rep = g.premerge_report(env=env, post_merge=[], arms={"o/r#1": "hold"})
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
    own = g.spec_path("o/r#5", spec_dir=g.premerge_spec_dir("o/r#5", HEAD, env), env=env)
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("{}")  # this run's own spec exists: no authoring, no gh call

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

    own = g.spec_path("o/r#5", spec_dir=g.premerge_spec_dir("o/r#5", HEAD, env), env=env)
    own.parent.mkdir(parents=True, exist_ok=True)
    own.write_text("{}")
    rec = g.premerge_run("o/r#5", HEAD, "o/r#1", env=env, provision_mod=Broken)
    assert rec["state"] == "no_verdict" and "checkout failed" in rec["reason"]


# ---- lane_hooks closer:pre-merge (the arm) ---------------------------------------------------------

import pytest  # noqa: E402

import capabilities  # noqa: E402
import capability_advisor  # noqa: E402
import lane_hooks as lh  # noqa: E402


@pytest.fixture(autouse=True)
def _runtime_ac_restored(monkeypatch):
    """These tests cover the check as it runs when restored; its retirement (2026-12-30) has its own
    file, test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)


CONFIRMED = {
    "state": "confirmed",
    "head": HEAD,
    "head_failure": {
        "failing_nodes": ["tests/t.py::test_a"],
        "summary": ["FAILED tests/t.py::test_a"],
    },
}


def test_the_pre_merge_hook_is_unbound_and_keeps_its_caller():
    """Unbound 2026-12-20 (owner decision): the check was retired on 2026-12-16, so no arm is drawn.
    The caller entry stays, so re-binding is a data edit."""
    bindings = capability_advisor.SURFACE_BINDINGS[lh.CLOSER_PRE_MERGE_HOOK]
    assert list(bindings) == [capability_advisor.NO_BINDING] and "2026-12-16" in str(bindings)
    assert capability_advisor.CONSULT_SITES[lh.CLOSER_PRE_MERGE_HOOK]["caller"].endswith(
        "closer_core.py"
    )
    assert lh.bound_hooks()[lh.CLOSER_PRE_MERGE_HOOK] == []
    assert lh.unbound_hook(lh.CLOSER_PRE_MERGE_HOOK)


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
    # Unbound since 2026-12-20: the hook draws nothing, whatever an advisor would say.
    quiet = lh.at_decision(
        lh.CLOSER_PRE_MERGE_HOOK,
        target="o/r#1",
        repository="o/r",
        text="x",
        context={"premerge": CONFIRMED},
        advise=advise,
        record=False,
        state={},
    )
    assert not quiet.get("invoke") and not quiet.get("append")
    # The mechanism stays for a re-binding (a data edit): with the binding back, it acts as before.
    monkeypatch.setattr(lh, "unbound_hook", lambda hook: False)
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


def test_every_disposition_counted_met_matures_through_the_same_reopen_window(tmp_path):
    day = 86400
    evidence = {"disposition": "followup", "followup_kind": "evidence"}
    path = _outcomes(
        tmp_path,
        [
            {"issue": "o/r#1", "ts": 100, **evidence},  # counted met, nothing after it
            {"issue": "o/r#2", "ts": 100, **evidence},
            {"issue": "o/r#2", "ts": 100 + 3 * day, "disposition": "parked"},  # back within 14 d
            {"issue": "o/r#3", "ts": 100, "disposition": "met"},
            {"issue": "o/r#3", "ts": 100 + 3 * day, **evidence},  # also met: not a reopen
        ],
    )
    early = lh.premerge_outcome(path, post_merge=[], now=100 + 5 * day)
    assert [early(f"o/r#{i}", 50) for i in (1, 2, 3)] == [None, None, None]  # failures mature too
    late = lh.premerge_outcome(path, post_merge=[], now=100 + 15 * day)
    assert [late(f"o/r#{i}", 50) for i in (1, 2, 3)] == [True, False, True]


FAILED_AT_HEAD = {"check_ids": ["ac-1"], "command_hashes": ["h1"], "failing_nodes": ["t::a"]}


def _recheck(pr, result, ts=200, **extra):
    status = "PASS" if result == "PASS" else "FAIL"
    evidence = [
        {
            "id": "ac-1",
            "type": "command",
            "command_hash": "h1",
            "status": status,
            "returncode": 0 if status == "PASS" else 1,
            "clean_pass": status == "PASS",
        }
    ]
    failed = [{"id": "ac-1", "type": "command"}] if status == "FAIL" else []
    return {
        "pr": pr,
        "created_ts": ts,
        "result": result,
        "check_evidence": evidence,
        "failed_checks": failed,
        **extra,
    }


def _confirmed(root, name, *, pr, issue, head=HEAD, started=100):
    rec = {
        "state": "confirmed",
        "target": pr,
        "issue": issue,
        "head": head,
        "started_at": started,
        "head_failure": FAILED_AT_HEAD,
    }
    (root / f"{name}.json").write_text(json.dumps(rec))


def test_false_fail_counts_a_hold_arm_confirmation_the_merged_change_then_passed(tmp_path):
    env = _env(tmp_path)
    root = g.premerge_dir(env)
    root.mkdir(parents=True)
    for n in range(1, 6):
        _confirmed(root, f"r{n}", pr=f"o/r#{10 + n}", issue=f"o/r#{n}")
    pm = [
        _recheck("o/r#11", "PASS"),  # merged as-is, same checks passed: false FAIL
        _recheck("o/r#12", "FAIL"),  # same checks failed again: upheld
        _recheck("o/r#13", "PASS", ts=50),  # before the check: not this observation
        _recheck("o/r#14", "PASS"),  # invoke arm: the repair worked, never read here
    ]
    arms = {"o/r#1": "hold", "o/r#2": "hold", "o/r#3": "hold", "o/r#4": "invoke"}
    # o/r#5 has no RECORDED assignment: never counted on the hold arm, whatever its hash says.
    rep = g.premerge_report(env=env, post_merge=pm, arms=arms)
    assert (rep["confirmed_hold"], rep["false_fail"], rep["upheld"], rep["unclassified"]) == (
        3,
        1,
        1,
        1,
    )
    assert "false FAILs 1 (upheld 1, unclassified 1) of 3 confirmed on the hold arm" in (
        g.format_premerge_report(rep)
    )


def test_a_recheck_of_a_different_pr_on_the_same_issue_is_not_correlated(tmp_path):
    env = _env(tmp_path)
    root = g.premerge_dir(env)
    root.mkdir(parents=True)
    _confirmed(root, "r1", pr="o/r#11", issue="o/r#1")
    pm = [_recheck("o/r#99", "PASS", issue="o/r#1")]  # another PR closed the same issue
    rep = g.premerge_report(env=env, post_merge=pm, arms={"o/r#1": "hold"})
    assert (rep["false_fail"], rep["upheld"], rep["unclassified"]) == (0, 0, 1)


def test_a_recheck_of_a_different_head_on_the_same_pr_is_not_correlated(tmp_path):
    env = _env(tmp_path)
    root = g.premerge_dir(env)
    root.mkdir(parents=True)
    _confirmed(root, "r1", pr="o/r#11", issue="o/r#1")
    # The row names its merged head, and it is not the head that failed.
    pm = [_recheck("o/r#11", "PASS", head_sha="b" * 40)]
    rep = g.premerge_report(env=env, post_merge=pm, arms={"o/r#1": "hold"})
    assert (rep["false_fail"], rep["unclassified"]) == (0, 1)
    # No head on the row, but the closer asked about a later head of the same PR before the merge.
    later = {"state": "pass", "target": "o/r#11", "issue": "o/r#1", "head": "c" * 40}
    (root / "r2.json").write_text(json.dumps({**later, "started_at": 150}))
    pm = [_recheck("o/r#11", "PASS")]
    rep = g.premerge_report(env=env, post_merge=pm, arms={"o/r#1": "hold"})
    assert (rep["false_fail"], rep["unclassified"]) == (0, 1)
    # Same PR, same head, same checks: correlated.
    (root / "r2.json").unlink()
    rep = g.premerge_report(env=env, post_merge=pm, arms={"o/r#1": "hold"})
    assert (rep["false_fail"], rep["unclassified"]) == (1, 0)
    # A recheck that judged OTHER checks is not a reading of the ones that failed here.
    other = _recheck("o/r#11", "PASS")
    other["check_evidence"][0]["command_hash"] = "h2"
    rep = g.premerge_report(env=env, post_merge=[other], arms={"o/r#1": "hold"})
    assert (rep["false_fail"], rep["unclassified"]) == (0, 1)


def test_the_delay_median_is_the_true_median_on_an_even_sample(tmp_path):
    env = _env(tmp_path)
    root = g.premerge_dir(env)
    root.mkdir(parents=True)
    for n, minutes in enumerate([10, 20, 30, 50]):
        rec = {"state": "pass", "started_at": 0, "released_at": minutes * 60}
        (root / f"r{n}.json").write_text(json.dumps(rec))
    rep = g.premerge_report(env=env, post_merge=[], arms={})
    assert rep["delay_median_min"] == 25.0  # (20 + 30) / 2, not the upper middle 30


def test_simultaneous_first_asks_spawn_once(tmp_path, monkeypatch):
    """Two asks race on the first claim: the second waits for the first's claim, then sees it."""
    import threading

    env = _env(tmp_path)
    spawned = []
    inside, go = threading.Event(), threading.Event()
    real = g.premerge_applicable

    def slow_applicable(*a, **k):
        if threading.current_thread().name == "first":
            inside.set()
            go.wait(5)
        return real(*a, **k)

    monkeypatch.setattr(g, "premerge_applicable", slow_applicable)
    got = {}

    def ask(name):
        got[name] = g.premerge_status(
            "o/r#5",
            HEAD,
            issue="o/r#1",
            issue_body=NODE_ISSUE,
            env=env,
            now=1000,
            spawn=lambda *a: spawned.append(a) or 1,
        )

    first = threading.Thread(target=ask, args=("first",), name="first")
    first.start()
    assert inside.wait(5)
    second = threading.Thread(target=ask, args=("second",), name="second")
    second.start()
    second.join(0.5)  # unserialized, the second ask would claim and spawn here
    go.set()
    first.join(5)
    second.join(5)
    assert len(spawned) == 1
    assert got["first"]["state"] == got["second"]["state"] == "running"


def test_a_fast_final_result_survives_pid_publication(tmp_path):
    """The run finishes and writes its record before the asking parent publishes the PID."""
    env = _env(tmp_path)
    path = g.premerge_path("o/r#5", HEAD, env)

    def fast_spawn(*a):
        rec = json.loads(path.read_text())
        rec.update(state="pass", finished_at=1001)
        path.write_text(json.dumps(rec))
        return 4242

    got = g.premerge_status(
        "o/r#5", HEAD, issue="o/r#1", issue_body=NODE_ISSUE, env=env, now=1000, spawn=fast_spawn
    )
    stored = json.loads(path.read_text())
    assert stored["state"] == got["state"] == "pass" and "pid" not in stored
    assert stored["released_at"] == 1000


def test_a_late_run_never_overwrites_a_lost_and_released_record(tmp_path, monkeypatch):
    env = _env(tmp_path)
    kw = dict(issue="o/r#1", issue_body=NODE_ISSUE, env=env, spawn=lambda *a: 1)
    g.premerge_status("o/r#5", HEAD, now=0, **kw)
    lost = g.premerge_status("o/r#5", HEAD, now=g.PREMERGE_RUN_TIMEOUT_S, **kw)
    assert lost["state"] == "lost" and lost["released_at"] == g.PREMERGE_RUN_TIMEOUT_S
    g.spec_path("o/r#5", env=env).parent.mkdir(parents=True, exist_ok=True)
    g.spec_path("o/r#5", env=env).write_text("{}")

    class Prov:
        @staticmethod
        @contextlib.contextmanager
        def temporary_exact_head_worktree(target, head):
            yield str(tmp_path / "wt")

    hf = {"reproduced": True, "ci_collected": False, "ci_collection_source": "pr_shards"}
    monkeypatch.setattr(
        g,
        "observe_shadow_spec",
        lambda *a, **k: {"status": "executed", "verdict": "FAIL", "head_failure": hf},
    )
    late = g.premerge_run("o/r#5", HEAD, "o/r#1", env=env, provision_mod=Prov)
    stored = json.loads(g.premerge_path("o/r#5", HEAD, env).read_text())
    assert late["state"] == stored["state"] == "lost"
    assert stored["released_at"] == g.PREMERGE_RUN_TIMEOUT_S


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


def _arm(successes: int, judged: int) -> dict:
    return {"judged": judged, "success": successes}


def _cmp(invoke: tuple[int, int], hold: tuple[int, int]) -> dict:
    """compare()'s shape: counts per arm, and the judged results in assignment order."""
    return {
        "invoke": _arm(*invoke),
        "hold": _arm(*hold),
        "results": {
            side: [True] * ok + [False] * (judged - ok)
            for side, (ok, judged) in (("invoke", invoke), ("hold", hold))
        },
    }


def test_the_first_fisher_decision_freezes_at_56_per_arm():
    hook, cid = lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks"
    entry: dict = {}
    first = lh.preregistered_readout(hook, cid, _cmp((40, 56), (26, 56)), now=0, entry=entry)
    assert first.endswith("PASS") and entry["preregistered"]["invoke"] == [40, 56]
    # Later observations (more judged, all failures on the invoke arm) cannot change it.
    more = _cmp((40, 80), (50, 80))
    assert lh.preregistered_readout(hook, cid, more, now=10, entry=entry) == first
    # And the decision itself reads only the first 56 of each arm, in assignment order.
    tail_heavy = {
        "invoke": _arm(40, 80),
        "hold": _arm(50, 80),
        "results": {"invoke": [True] * 40 + [False] * 40, "hold": [False] * 30 + [True] * 50},
    }
    fresh: dict = {}
    lh.preregistered_readout(hook, cid, tail_heavy, now=0, entry=fresh)
    assert (fresh["preregistered"]["invoke"], fresh["preregistered"]["hold"]) == (
        [40, 56],
        [26, 56],
    )


def test_a_trial_that_stopped_short_stays_short():
    hook, cid = lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks"
    entry: dict = {}
    short = _cmp((3, 3), (0, 2))
    late = lh.preregistered_readout(hook, cid, short, now=1830000000, entry=entry)
    assert late.endswith("condition never arrived: 2 of 56")
    full = _cmp((40, 56), (26, 56))
    assert lh.preregistered_readout(hook, cid, full, now=1840000000, entry=entry) == late
    # But a sample that HAS 56 per arm is read whenever the first read runs: the criterion decides,
    # the date only ends a wait (owner rule 2026-12-12), and the first 56 per arm are the same N.
    assert lh.preregistered_readout(hook, cid, full, now=1840000000, entry={}).endswith("PASS")


def test_preregistered_readout_does_not_freeze_a_maturation_skewed_pool(tmp_path):
    """Failures used to judge at 48 h while successes waited out the 14-day reopen window, so the
    first read at 56 judged per arm froze recent failures in place of pending successes (a true
    34/56 vs 21/56, p=0.011 froze as 24/56 vs 15/56, p=0.056 NOT MET)."""
    day = 86400
    t0 = 1_800_000_000
    rows, events = [], []
    for arm in ("invoke", "hold"):
        for i in range(80):
            target = f"o/r#{arm}-{i}"
            ts = t0 if i < 40 else t0 + 18 * day
            events.append(
                {
                    "timestamp": ts,
                    "metadata": {
                        "lane_hook": lh.CLOSER_PRE_MERGE_HOOK,
                        "arm": arm,
                        "target": target,
                    },
                }
            )
            met = i % 5 < 3 if arm == "invoke" else i % 8 < 3
            rows.append(
                {
                    "issue": target,
                    "ts": ts + day,
                    "disposition": "met" if met else "followup",
                    "pr": 1,
                }
            )
    path = _outcomes(tmp_path, rows)
    ledger = {"runtime-ac-checks": {"event_history": events}}
    hook, cid = lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks"
    entry: dict = {}
    early = lh.compare(
        hook,
        cid,
        outcome=lh.premerge_outcome(path, post_merge=[], now=t0 + 20 * day),
        ledger=ledger,
        now=t0 + 20 * day,
    )
    assert "short" in lh.preregistered_readout(hook, cid, early, now=0, entry=entry)
    assert "preregistered" not in entry
    late = lh.compare(
        hook,
        cid,
        outcome=lh.premerge_outcome(path, post_merge=[], now=t0 + 40 * day),
        ledger=ledger,
        now=t0 + 40 * day,
    )
    final = lh.preregistered_readout(hook, cid, late, now=0, entry=entry)
    assert final.endswith("PASS") and entry["preregistered"]["invoke"] == [34, 56]
    assert entry["preregistered"]["hold"] == [21, 56]


def test_review_persists_the_frozen_decision(monkeypatch):
    hook, cid = lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks"
    cmps = iter(
        [
            _cmp((40, 56), (26, 56)),
            _cmp((40, 90), (60, 90)),
        ]
    )
    state: dict = {}
    kw = dict(hooks={hook: [cid]}, state=state, write=False, compare_fn=lambda h, c: next(cmps))
    monkeypatch.setitem(lh.ARRIVAL_LINES, (hook, cid), lambda: "")
    first = lh.review(now=0, **kw)["lines"][0]
    second = lh.review(now=10, **kw)["lines"][0]
    assert state[hook][cid]["preregistered"]["verdict"] == "PASS"
    assert first.endswith("PASS") and second.endswith("PASS")


def test_the_review_line_carries_the_arrival_reading(monkeypatch):
    monkeypatch.setitem(lh.ARRIVAL_LINES, lh.RAC_PRE_MERGE, lambda: "; arrivals: X")
    cmp = {"invoke": {"judged": 0, "success": 0}, "hold": {"judged": 0, "success": 0}}
    line = lh._line(
        lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks", {"status": "active"}, "short", cmp, 0
    )
    assert line.endswith("; arrivals: X")


def test_arrivals_print_even_when_the_outcome_is_unmeasured(monkeypatch):
    monkeypatch.setitem(lh.ARRIVAL_LINES, lh.RAC_PRE_MERGE, lambda: "; arrivals: X")
    line = lh._line(
        lh.CLOSER_PRE_MERGE_HOOK,
        "runtime-ac-checks",
        {"status": "active"},
        "unmeasured",
        {"unmeasured": "no closer journal"},
        0,
    )
    assert line.endswith("outcome unmeasured (no closer journal); arrivals: X")


def test_a_missing_body_decides_nothing_and_a_later_body_is_checked(tmp_path):
    env, spawned = _env(tmp_path), []
    kw = dict(issue="o/r#1", env=env, spawn=lambda *a: spawned.append(a) or 1)
    assert g.premerge_status("o/r#5", HEAD, issue_body=None, now=100, **kw)["state"] == (
        "not_applicable"
    )
    assert not g.premerge_path("o/r#5", HEAD, env).exists()
    got = g.premerge_status("o/r#5", HEAD, issue_body=NODE_ISSUE, now=200, **kw)
    assert got["state"] == "running" and len(spawned) == 1


def test_a_persisted_not_applicable_is_rechecked_when_the_issue_gains_a_check(tmp_path):
    env, spawned = _env(tmp_path), []
    kw = dict(issue="o/r#1", env=env, spawn=lambda *a: spawned.append(a) or 1)
    g.premerge_status("o/r#5", HEAD, issue_body=PROSE_ISSUE, now=100, **kw)
    assert g.premerge_path("o/r#5", HEAD, env).exists() and spawned == []
    got = g.premerge_status("o/r#5", HEAD, issue_body=NODE_ISSUE, now=200, **kw)
    assert got["state"] == "running" and len(spawned) == 1


def test_an_unreadable_record_is_an_error_never_a_new_claim(tmp_path):
    env, spawned = _env(tmp_path), []
    path = g.premerge_path("o/r#5", HEAD, env)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    got = g.premerge_status(
        "o/r#5",
        HEAD,
        issue="o/r#1",
        issue_body=NODE_ISSUE,
        env=env,
        now=100,
        spawn=lambda *a: spawned.append(a) or 1,
    )
    assert got["state"] == "error" and spawned == [] and path.read_text() == "{not json"


def test_a_spawn_failure_releases_the_claim_instead_of_deferring_the_merge(tmp_path):
    env = _env(tmp_path)

    def boom(*a):
        raise OSError("no fork")

    kw = dict(issue="o/r#1", issue_body=NODE_ISSUE, env=env)
    assert g.premerge_status("o/r#5", HEAD, now=100, spawn=boom, **kw)["state"] == "error"
    again = g.premerge_status("o/r#5", HEAD, now=110, spawn=lambda *a: 1, **kw)
    assert again["state"] == "lost" and again.get("error") == "spawn: OSError"


def test_the_run_authors_its_own_spec_from_the_named_issue_never_the_stale_shared_one(
    tmp_path, monkeypatch
):
    env = _env(tmp_path)
    g.premerge_status(
        "o/r#5", HEAD, issue="o/r#1", issue_body=NODE_ISSUE, env=env, now=10, spawn=lambda *a: 1
    )
    shared = g.spec_path("o/r#5", env=env)
    shared.parent.mkdir(parents=True, exist_ok=True)
    shared.write_text('{"stale": "names another check and another issue"}')
    monkeypatch.setattr(g.feedback, "record_runtime_ac_gate_event", lambda **k: {})
    calls, seen = [], {}

    def gh(args):
        calls.append(args[-1])
        assert (
            args[-1] == "repos/o/r/issues/1"
        ), args  # the closer's issue; never the PR body's link
        return json.dumps({"body": NODE_ISSUE})

    class Prov:
        @staticmethod
        @contextlib.contextmanager
        def temporary_exact_head_worktree(target, head):
            yield str(tmp_path / "wt")

    def observe(target, run_id, *, spec_dir=None, **k):
        seen["spec"] = json.loads(g.spec_path(target, spec_dir=spec_dir, env=env).read_text())
        return {"status": "executed", "verdict": "PASS"}

    monkeypatch.setattr(g, "observe_shadow_spec", observe)
    rec = g.premerge_run("o/r#5", HEAD, "o/r#1", env=env, provision_mod=Prov, gh=gh)
    assert rec["state"] == "pass" and calls == ["repos/o/r/issues/1"]
    assert "stale" not in seen["spec"]
    assert seen["spec"]["verification"]["source_issue"] == "o/r#1"
    assert json.loads(shared.read_text()) == {"stale": "names another check and another issue"}


def test_a_recheck_that_only_errored_on_the_original_check_is_not_upheld(tmp_path):
    env = _env(tmp_path)
    root = g.premerge_dir(env)
    root.mkdir(parents=True)
    _confirmed(root, "r1", pr="o/r#11", issue="o/r#1")
    # The original check's raw status is FAIL, but the producer did not classify it as a delivery
    # failure (collection error): only another check is in failed_checks.
    row = _recheck("o/r#11", "FAIL", failed_checks=[{"id": "ac-2", "type": "command"}])
    rep = g.premerge_report(env=env, post_merge=[row], arms={"o/r#1": "hold"})
    assert (rep["false_fail"], rep["upheld"], rep["unclassified"]) == (0, 0, 1)


def test_the_outcome_reader_sees_only_evidence_up_to_the_review_clock(tmp_path):
    day = 86400
    path = _outcomes(
        tmp_path,
        [
            {"issue": "o/r#1", "ts": 100, "disposition": "met", "pr": 5},
            {"issue": "o/r#1", "ts": 100 + 20 * day, "disposition": "followup"},  # after the review
        ],
    )
    pm = [
        {
            "issue": "o/r#1",
            "created_ts": 100 + 20 * day,
            "result": "FAIL",
            "main_tip": {"verdict": "reproduces"},
        }
    ]  # also after the review
    at_day_5 = lh.premerge_outcome(path, post_merge=pm, now=100 + 5 * day)
    assert at_day_5("o/r#1", 50) is None  # still maturing as of the review, not yet judged
    at_day_15 = lh.premerge_outcome(path, post_merge=pm, now=100 + 15 * day)
    assert at_day_15("o/r#1", 50) is True  # the later evidence is invisible to this review
    assert lh.premerge_outcome(path, post_merge=pm, now=100 + 21 * day)("o/r#1", 50) is False
    # A not-met disposition inside the 14-day window but after the review clock is not seen yet.
    path2 = _outcomes(
        tmp_path,
        [
            {"issue": "o/r#2", "ts": 100, "disposition": "met", "pr": 6},
            {"issue": "o/r#2", "ts": 100 + 10 * day, "disposition": "followup"},
        ],
    )
    assert lh.premerge_outcome(path2, post_merge=[], now=100 + 8 * day)("o/r#2", 50) is None
    assert lh.premerge_outcome(path2, post_merge=[], now=100 + 11 * day)("o/r#2", 50) is None
    assert lh.premerge_outcome(path2, post_merge=[], now=100 + 15 * day)("o/r#2", 50) is False


def test_compare_hands_its_clock_to_a_reader_that_takes_one(monkeypatch):
    seen = []

    def factory(now=None):
        seen.append(now)
        return lambda target, since: None

    monkeypatch.setitem(lh.HOOK_OUTCOME_READERS, lh.CLOSER_PRE_MERGE_HOOK, factory)
    lh.compare(lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks", ledger={}, now=12345)
    assert seen == [12345]
    assert lh._takes_now(lh.closer_outcome) is False  # readers without a clock are called bare


def test_a_frozen_verdict_survives_a_later_review_and_a_veto_through_the_state_file(
    tmp_path, monkeypatch
):
    hook, cid = lh.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks"
    path = tmp_path / "lane-hooks.json"
    monkeypatch.setitem(lh.ARRIVAL_LINES, (hook, cid), lambda: "")
    cmps = iter([_cmp((40, 56), (26, 56)), _cmp((40, 90), (60, 90))])
    kw = dict(hooks={hook: [cid]}, path=path, compare_fn=lambda h, c: next(cmps))
    lh.review(now=0, **kw)  # writes the state file under the lock
    lh.veto("closer:other", "x", path=path)  # another writer in between
    second = lh.review(now=10, **kw)["lines"][0]  # reloads from the file, never a passed dict
    assert second.endswith("PASS")
    assert lh.load_state(path)[hook][cid]["preregistered"]["invoke"] == [40, 56]
    assert lh.load_state(path)["closer:other"]["x"]["status"] == "vetoed"


def test_the_documented_pause_starts_no_premerge_run(tmp_path):
    """ORCH_RUN_RUNTIME_AC=0 pauses pre-merge: status answers off and spawns nothing."""
    spawned = []
    got = g.premerge_status(
        "o/r#5",
        HEAD,
        issue="o/r#1",
        issue_body=NODE_ISSUE,
        env=_env(tmp_path, ORCH_RUN_RUNTIME_AC="0"),
        spawn=lambda *a: spawned.append(a) or 1,
    )
    assert got == {"state": "off"} and spawned == []


def test_a_paused_premerge_run_executes_nothing(tmp_path, monkeypatch):
    """premerge_run with ORCH_RUN_RUNTIME_AC=0 writes a no_verdict record and does not call
    observe_shadow_spec."""
    observed_specs = []
    original_observe = g.observe_shadow_spec

    def track_observe(*args, **kwargs):
        observed_specs.append((args, kwargs))
        return original_observe(*args, **kwargs)

    monkeypatch.setattr(g, "observe_shadow_spec", track_observe)
    result = g.premerge_run(
        "o/r#5",
        HEAD,
        "o/r#1",
        env=_env(tmp_path, ORCH_RUN_RUNTIME_AC="0"),
    )
    assert observed_specs == []
    assert result["state"] == "no_verdict"
    assert "paused by ORCH_RUN_RUNTIME_AC=0" in result.get("reason", "")
