"""The experiment producer fields a paired-agent strategy arm (owner decision 2026-12-06).

strategy-experiments had no automatic caller while ORCH_EXPERIMENT_PRODUCER=1 ran the tick: the
producer is the tick's planner and only research_scheduler read the switch. These tests pin the
wiring end to end: plan (producer) -> launch record (tick) -> review launch and usable verdict
(exp_abcd.producer_followup) -> acted on (the delivery mirror) -> the monitor's situation count.
"""

import hashlib
import json
import random
import time

import pytest

import capabilities
import exp_abcd
import experiment_producer as producer
import feedback
import research_scheduler
import strategy_experiment
import synthesis_promotion
import tick
import value_chain_monitor

AGENTS = ["codex", "claude", "cursor", "vibe"]


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_EXPERIMENT_PRODUCER", "1")
    monkeypatch.setenv("ORCH_CAPABILITIES_PATH", str(tmp_path / "capabilities.json"))
    monkeypatch.delenv("ORCH_STRATEGY_EXPERIMENT", raising=False)
    monkeypatch.setattr(producer, "gh_call", lambda argv: {"error": "offline"})
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path / "experiments")


def _plan(monkeypatch, *, spare=4, target="a/b#1", task_type="implement", spare_by=None):
    cap = {"agents": {a: {"state": "ok"} for a in AGENTS}}
    monkeypatch.setattr(
        producer,
        "route_cells",
        lambda tasks, agents, **k: [
            {"task_type": t, "agent": a, "age_days": 25} for t in tasks for a in agents
        ],
    )
    monkeypatch.setattr(
        research_scheduler,
        "spare_capacity",
        lambda *a: {a: (spare_by or {}).get(a, spare) for a in cap["agents"]},
    )
    item = {
        "target": target,
        "task_type": task_type,
        "labels": [],
        "lane": "research",
        "body": "`pytest tests/test_fix.py::test_fix`",
    }
    return producer.build_plan(
        [item],
        cap,
        learned={task_type: {"codex": {"rank": 0}, "claude": {"rank": 1}}},
        claimed_targets=set(),
        excluded_targets=set(),
        production_reserve={},
        rng=random.Random(2),
    )


def test_flag_default_plans_a_pair_arm_for_an_eligible_implement_target(monkeypatch):
    monkeypatch.setattr(producer, "STRATEGY_PAIR_SHARE", 1.0)
    job = _plan(monkeypatch)["planned"][0]
    pair = [a for a in job["producer_arms"] if a.get("strategy") == "pair"]
    assert len(pair) == 1, job["producer_arms"]
    singles = [a for a in job["producer_arms"] if a.get("strategy") == "single"]
    incumbent, challenger = singles[0]["agents"][0], singles[1]["agents"][0]
    # The pair REUSES the incumbent single's run (owner decision 2026-12-11): its only member is the
    # challenger's review, so it adds one seat and no third agent.
    assert pair[0]["agents"] == [challenger] and pair[0]["implementer"] == incumbent
    assert pair[0]["label"] == f"pair({incumbent}+{challenger})"
    assert job["strategy_arm"] == pair[0]["arm_id"]
    assert set(job["arms"]) == {incumbent, challenger}
    _, members = exp_abcd._normalize_arm_members(job["producer_arms"])
    (review,) = [m for m in members if m["arm_id"] == pair[0]["arm_id"]]
    (single,) = [m for m in members if m["arm_id"] == singles[0]["arm_id"]]
    assert review["role"] == "review" and review["strategy"] == "pair"
    assert review["review_of_member_id"] == single["member_id"] == pair[0]["reuses_member_id"]
    # ...and the reviewed single stays a scored candidate: it is the pair's control.
    assert exp_abcd.same_arm_reviewed_implementers(members) == {}


def test_flag_zero_plans_no_pair_arm(monkeypatch):
    monkeypatch.setattr(producer, "STRATEGY_PAIR_SHARE", 1.0)
    monkeypatch.setenv("ORCH_STRATEGY_EXPERIMENT", "0")
    job = _plan(monkeypatch)["planned"][0]
    assert job["strategy_arm"] is None
    assert not [a for a in job["producer_arms"] if a.get("strategy") == "pair"]


def test_the_pair_never_blocks_the_singles_when_seats_are_short(monkeypatch):
    monkeypatch.setattr(producer, "STRATEGY_PAIR_SHARE", 1.0)
    # Claude's spare is gone: hunger does not seat it, so the pair fields on other singles and never
    # changes pools or arms relative to planning without a pair.
    plan = _plan(monkeypatch, spare=2, spare_by={"claude": 0})
    job = plan["planned"][0]
    assert "claude" not in job["arms"]
    assert job["strategy_arm"] and job["strategy_arm_dropped"] is None
    monkeypatch.setattr(producer, "STRATEGY_PAIR_SHARE", 0.0)
    unpaired = _plan(monkeypatch, spare=2, spare_by={"claude": 0})["planned"][0]
    assert job["pools"] == unpaired["pools"] and job["arms"] == unpaired["arms"], job
    assert not any(row.get("target") == "a/b#1" for row in plan["skipped"])


def test_only_implement_subjects_with_two_distinct_singles_get_a_pair():
    arms = [
        {"arm_id": "agent-codex", "agents": ["codex"], "strategy": "single"},
        {"arm_id": "agent-claude", "agents": ["claude"], "strategy": "single"},
    ]
    assert producer.strategy_pair_arm("implement", arms, "a/b#1", share=1.0)
    assert producer.strategy_pair_arm("testgen", arms, "a/b#1", share=1.0) is None
    assert producer.strategy_pair_arm("implement", arms[:1], "a/b#1", share=1.0) is None
    assert producer.strategy_pair_arm("implement", arms, "a/b#1", share=0.0) is None
    assert (
        producer.strategy_pair_arm(
            "implement", arms, "a/b#1", share=1.0, env={"ORCH_STRATEGY_EXPERIMENT": "0"}
        )
        is None
    )


def test_the_share_is_stable_per_subject_and_near_half():
    drawn = [producer._strategy_share_drawn(f"o/r#{n}", 0.5) for n in range(2000)]
    assert 0.45 <= sum(drawn) / len(drawn) <= 0.55
    assert drawn == [producer._strategy_share_drawn(f"o/r#{n}", 0.5) for n in range(2000)]


def _pair_experiment(tmp_path, monkeypatch):
    arms = [
        {"arm_id": "agent-codex", "agents": ["codex"], "strategy": "single"},
        {"arm_id": "agent-claude", "agents": ["claude"], "strategy": "single"},
    ]
    arms.append(producer.strategy_pair_arm("implement", arms, "a/b#3", share=1.0))
    arms, members = exp_abcd._normalize_arm_members(arms)
    root = tmp_path / "exps" / "exp-pair"
    root.mkdir(parents=True)
    meta = {
        "producer": "experiment_producer",
        "repo": "a/b",
        "subject": "a/b#3",
        "base": "main",
        "base_sha": "base",
        "launched_ts": int(time.time()),
        "task_type": "implement",
        "schema_version": 2,
        "arms": arms,
        "members": members,
        "agents": ["codex", "claude"],
        "spec_provenance": "issue_body",
    }
    (root / "spec.md").write_text("Gate: `python3 -m pytest -q tests/test_fix.py::test_fix`")
    meta["spec_sha256"] = hashlib.sha256((root / "spec.md").read_bytes()).hexdigest()
    (root / "meta.json").write_text(json.dumps(meta))
    return root, meta, members


def _followup(root, meta, review_state, collected):
    return exp_abcd.producer_followup(
        root,
        meta,
        now=time.time() + 5,  # the member logs are written now, and must read idle
        min_idle_s=0,
        eval_timeout=1,
        collect_fn=lambda *a: collected.append(a) or {"diffs": {}},
        evaluate_fn=lambda *a, **k: pytest.fail("no diffs, no judges"),
        push_check_fn=lambda *a: None,
        gh_fn=lambda argv: {"stdout": ""},
        review_fn=lambda repo, exp_id: review_state,
    )


def test_producer_followup_launches_the_reviewer_before_judging(tmp_path, monkeypatch):
    root, meta, members = _pair_experiment(tmp_path, monkeypatch)
    for m in members:
        if m.get("role") != "review":
            (root / exp_abcd.exp_log_path(m["agent"], m["member_id"])).write_text("done")
    collected = []
    pending = {"launched": ["r"], "pending": [], "failed": []}
    assert _followup(root, meta, pending, collected)["status"] == "pair_review_pending"
    assert collected == [], "judged before the pair's candidate existed"
    reviewer = next(m for m in members if m.get("role") == "review")
    failed = {"launched": [], "pending": [], "failed": [{"member_id": reviewer["member_id"]}]}
    result = _followup(root, meta, failed, collected)
    # A failed review drops the pair; the singles proceed instead of waiting on a log forever.
    assert collected and result["status"] == "no_winner", result
    assert result["pair_review_failed"] == failed["failed"]


def test_a_scored_pair_candidate_is_usable_and_heartbeats_success(tmp_path, monkeypatch):
    root, meta, members = _pair_experiment(tmp_path, monkeypatch)
    beats = []
    monkeypatch.setattr(
        capabilities, "production_heartbeat", lambda *a, **k: beats.append((a, k)) or True
    )
    reviewer = next(m for m in members if m.get("role") == "review")
    singles = [m for m in members if m.get("strategy") == "single"]
    scored = {"ranking": [(reviewer["member_id"], 8), (singles[0]["member_id"], 6)]}
    out = exp_abcd._producer_strategy_verdict(root, meta, scored, ["cursor", "vibe"])
    assert out["scored_pair_arms"] == out["pair_arms"]
    ((args, kwargs),) = beats
    assert args == ("strategy-experiments", "success")
    assert "experiment_id" not in kwargs["metadata"], "the monitor drops experiment_id events"
    beats.clear()
    unscored = {"ranking": [(m["member_id"], 6) for m in singles]}
    assert (
        exp_abcd._producer_strategy_verdict(root, meta, unscored, ["cursor"])["scored_pair_arms"]
        == []
    )
    assert beats == []
    # an experiment with no pair arm has no strategy verdict at all
    single_meta = {**meta, "arms": [a for a in meta["arms"] if a["strategy"] == "single"]}
    assert exp_abcd._producer_strategy_verdict(root, single_meta, scored, ["cursor"]) is None


def test_the_launch_records_an_invocation_and_the_strategy_receipt_input(tmp_path, monkeypatch):
    root, meta, members = _pair_experiment(tmp_path, monkeypatch)
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root.parent)
    beats = []
    monkeypatch.setattr(
        capabilities, "production_heartbeat", lambda *a, **k: beats.append((a, k)) or True
    )
    pair_id = next(a["arm_id"] for a in meta["arms"] if a["strategy"] == "pair")
    out = tick._record_producer_strategy(root.name, "a/b#3", pair_id)
    assert out["heartbeat"] is True and "error" not in out, out
    ((args, kwargs),) = beats
    assert args == ("strategy-experiments", "invocation") and kwargs["ref"] == root.name
    assert "experiment_id" not in kwargs["metadata"]
    written = json.loads((root / "strategy.json").read_text())
    by_arm = {a["arm_id"]: a for a in written["strategy_arms"]}
    reviewer = next(m for m in members if m.get("role") == "review")
    # the receipt keys the pair's score by its reviewer's artifact, the candidate evaluate scores
    assert by_arm[pair_id]["final_artifact_id"] == reviewer["member_id"]
    assert strategy_experiment.strategy_metadata_path(root.name, root.parent).exists()


@pytest.mark.parametrize("winner_strategy,edges", [("pair", 2), ("single", 1)])
def test_a_delivered_pair_candidate_is_acted_on(monkeypatch, winner_strategy, edges):
    recorded = []
    monkeypatch.setattr(feedback, "_resolve_capability_versions", lambda ids: [f"{ids[0]}@v1"])
    monkeypatch.setattr(
        feedback,
        "record_influence_edge",
        lambda **k: recorded.append(k) or {"edge_id": f"e{len(recorded)}"},
    )
    state = {
        "producer": "experiment_producer",
        "experiment_id": "exp-pair",
        "delivery": {"run_id": "keepalive:a/b#9"},
        "winner": {"member_id": "m-win"},
        "lineage": {"members": [{"member_id": "m-win", "strategy": winner_strategy}]},
    }
    out = synthesis_promotion._mirror_producer_delivery(state, "merged")
    assert len(out["edge_ids"]) == edges
    # synthesis-promotion delivered it too, and keeps its own key (2026-12-13).
    assert [r["capability_id"] for r in recorded] == [
        "abcd-experiment",
        "synthesis-promotion",
        *(["strategy-experiments"] if winner_strategy == "pair" else []),
    ]
    assert len(out["promotion_edge_ids"]) == 1
    assert {r["target_run_id"] for r in recorded} == {"keepalive:a/b#9"}


def test_the_monitor_counts_producer_implement_launches_as_the_situation(tmp_path):
    def exp(name, **meta):
        (tmp_path / name).mkdir()
        (tmp_path / name / "meta.json").write_text(json.dumps(meta))

    now = 100 * 86400
    exp("a", producer="experiment_producer", task_type="implement", launched_ts=now - 10)
    exp("b", producer="experiment_producer", task_type="testgen", launched_ts=now - 10)
    exp("c", task_type="implement", launched_ts=now - 10)
    exp("d", producer="experiment_producer", task_type="implement", launched_ts=1)
    (tmp_path / "e").mkdir()  # unreadable meta is not a situation
    assert value_chain_monitor._producer_implement_launches(now, tmp_path) == 1
    # An absent experiments dir is unmeasured, never zero (2026-12-13): it is gitignored, so every
    # clone lacks it while the tick's tree holds the launches (EXPERIMENTS_ABSENT).
    assert value_chain_monitor._producer_implement_launches(now, tmp_path / "missing") is None
    unreadable = tmp_path / "a" / "meta.json"  # a file, not a directory: iterdir raises
    assert value_chain_monitor._producer_implement_launches(now, unreadable) is None
    assert (
        value_chain_monitor.situation_count(
            "strategy-experiments", {"producer_implement_launches": 3}
        )
        == 3
    )


def test_orchestrate_exports_the_switch_on_by_default_and_zero_turns_it_off():
    import subprocess

    from paths import REPO_ROOT

    source = (REPO_ROOT / "orchestrate.sh").read_text()
    line = next(
        row for row in source.splitlines() if row.startswith("export ORCH_STRATEGY_EXPERIMENT=")
    )
    for given, want in ((None, "1"), ("0", "0"), ("1", "1")):
        prefix = "" if given is None else f"ORCH_STRATEGY_EXPERIMENT={given}; "
        got = subprocess.run(
            [
                "bash",
                "-c",
                f"unset ORCH_STRATEGY_EXPERIMENT; {prefix}{line}; "
                'printf %s "$ORCH_STRATEGY_EXPERIMENT"',
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        assert got == want, (given, got)
    assert capabilities.KNOWN_GATES["strategy-experiments"]["flags_defaults"] == {
        "ORCH_STRATEGY_EXPERIMENT": "1"
    }


def test_every_launched_subject_carries_one_pair_state_and_the_review_prints_the_funnel(
    monkeypatch,
):
    """Drawn-but-dropped used to vanish (Workflows#5852, 2026-12-09): each plan now names its state."""
    import switch_review

    monkeypatch.setattr(producer, "STRATEGY_PAIR_SHARE", 1.0)
    assert _plan(monkeypatch)["planned"][0]["strategy_pair"] == "fielded"
    assert _plan(monkeypatch, spare=1)["planned"][0]["strategy_pair"] == "no_spare"
    monkeypatch.setattr(producer, "STRATEGY_PAIR_SHARE", 0.0)
    assert _plan(monkeypatch)["planned"][0]["strategy_pair"] == "not_drawn"
    monkeypatch.setenv("ORCH_STRATEGY_EXPERIMENT", "0")
    assert _plan(monkeypatch)["planned"][0]["strategy_pair"] == "off"
    monkeypatch.delenv("ORCH_STRATEGY_EXPERIMENT")

    assert "unmeasured" in switch_review.strategy_pair_text(producer.read_state())
    for word in ("fielded", "no_spare", "no_spare", "not_drawn"):
        assert producer.record_strategy_pair(word)
    assert not producer.record_strategy_pair(None)
    assert not producer.record_strategy_pair("bogus")
    text = switch_review.strategy_pair_text(producer.read_state())
    assert text.startswith("strategy pair over 4 launches: fielded 1, no_spare 2, not_drawn 1")


def test_every_subject_is_drawn_and_a_lost_pair_test_stops_the_pairs(monkeypatch):
    assert all(producer._strategy_share_drawn(f"a/b#{n}") for n in range(300))
    assert _plan(monkeypatch)["planned"][0]["strategy_pair"] == "fielded"
    monkeypatch.setattr(strategy_experiment, "pair_test", lambda: {"verdict": "fail"})
    job = _plan(monkeypatch)["planned"][0]
    assert job["strategy_arm"] is None and job["strategy_pair"] == "test_lost"
    assert "test_lost" in producer.STRATEGY_PAIR_STATES


def test_an_unreadable_pair_test_is_printed_and_the_pairs_continue(monkeypatch, capsys):
    def unreadable():
        raise OSError("experiments directory gone")

    monkeypatch.setattr(strategy_experiment, "pair_test", unreadable)
    assert _plan(monkeypatch)["planned"][0]["strategy_pair"] == "fielded"
    assert "pair test unread (OSError: experiments directory gone)" in capsys.readouterr().err


def test_the_tick_counts_the_pair_state_of_each_launch():
    """The launch site, not the planner, counts: a planned job that never launches is not a subject."""
    import inspect

    src = inspect.getsource(tick)
    assert src.count("experiment_producer.record_strategy_pair(" + "job.get(") == 1


def test_the_pair_needs_one_seat_beyond_the_singles(monkeypatch):
    """2 of 2 drawn pairs were dropped as no_spare while the pair needed a second implementer seat.

    With the incumbent's brief arm (two incumbent seats) and two seats per agent, the singles fit and
    so does the pair's one review: before 2026-12-11 this exact plan dropped the pair."""
    monkeypatch.setattr(producer, "STRATEGY_PAIR_SHARE", 1.0)
    job = _plan(monkeypatch, spare=2)["planned"][0]
    assert any("brief" in a for a in job["producer_arms"]), job["producer_arms"]
    assert job["strategy_pair"] == "fielded" and job["strategy_arm"], job


def test_a_metered_challenger_fields_the_pair_on_its_one_spare_seat(monkeypatch):
    """The 2026-12-13 break: every metered agent has ONE spare seat (research_scheduler.TIER_SPARE),
    and the producer summed the challenger's single and its later review into two, so 2 of 2 drawn
    pairs were dropped as no_spare. The review is a second stage that waits for the challenger's own
    single (exp_abcd._own_implementation_running), so one seat holds both, one at a time."""
    monkeypatch.setattr(producer, "STRATEGY_PAIR_SHARE", 1.0)
    # rng 2 adds the incumbent's brief arm, so the incumbent (codex) needs two seats; all others one
    job = _plan(monkeypatch, spare=1, spare_by={"codex": 2})["planned"][0]
    assert job["strategy_pair"] == "fielded" and job["strategy_arm"], job
    assert set(job["pools"].values()) == {"ok"}, job["pools"]
    assert producer.seat_need(job["producer_arms"]) == {"codex": 2, "claude": 1}
    # DELIBERATE BREAK: summing the stages (the pre-2026-12-13 rule) drops this exact pair again.
    from collections import Counter

    monkeypatch.setattr(
        producer, "seat_need", lambda arms: Counter(a for arm in arms for a in arm["agents"])
    )
    job = _plan(monkeypatch, spare=1, spare_by={"codex": 2})["planned"][0]
    assert job["strategy_pair"] == "no_spare", job


def test_only_a_same_arm_review_replaces_its_implementer():
    members = [
        {"member_id": "s1", "arm_id": "agent-codex"},
        {"member_id": "s2", "arm_id": "agent-claude"},
        {"member_id": "r", "arm_id": "pair-x", "role": "review", "review_of_member_id": "s1"},
        {"member_id": "i", "arm_id": "old-pair"},
        {"member_id": "r2", "arm_id": "old-pair", "role": "review", "review_of_member_id": "i"},
    ]
    assert exp_abcd.same_arm_reviewed_implementers(members) == {"r2": "i"}


def test_collect_and_evaluate_share_the_same_arm_rule():
    import inspect

    source = inspect.getsource(exp_abcd)
    # collect: a reviewed implementer is dropped only through the shared rule
    assert (
        source.count("for reviewer_id, implementer_id in " + "same_arm_reviewed_implementers(") == 1
    )
    # evaluate: the excluded implementers are exactly the shared rule's
    assert source.count("set(same_arm_reviewed_implementers(" + "members).values())") == 1


def test_the_pairs_cost_includes_the_reused_implementer_run():
    import strategy_experiment

    arm = {
        "arm_id": "pair-codex-claude",
        "strategy": "pair",
        "reuses_member_id": "s1",
        "members": [{"member_id": "r"}],
    }
    out = strategy_experiment.attempt_identity("exp-1", arm)
    assert out["attempt_run_ids"] == ["exp-1:member:s1", "exp-1:member:r"]
    assert out["final_artifact_id"] == "r"


def test_the_real_review_step_reads_a_producer_experiments_string_subject(tmp_path, monkeypatch):
    # The producer writes `subject` as the plain `owner/repo#N` string. launch_pending_reviews read
    # only the strategy experiments' dict shape, so it raised at every followup of a producer pair:
    # stranske/trip-planner#2147, the first one, had all three members finished and was never judged.
    # Every other test here stubs review_fn, which is how that went unseen.
    root, meta, members = _pair_experiment(tmp_path, monkeypatch)
    assert isinstance(meta["subject"], str)
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root.parent)
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda repo: tmp_path / "canon")
    (root / "done").mkdir()
    for m in members:
        (root / exp_abcd.exp_log_path(m["agent"], m["member_id"])).write_text("done")
        run = exp_abcd._member_run_id(root.name, m)
        (root / "done" / f"{run}.json").write_text(
            json.dumps({"run_id": run, "rc_of": "agent", "rc": 0})
        )
    state = exp_abcd.launch_pending_reviews(meta["repo"], root.name)
    assert state == {"launched": [], "pending": [], "failed": [], "claim_error": None}


def test_subject_target_reads_both_meta_shapes():
    assert exp_abcd.subject_target({"subject": "o/r#4"}) == "o/r#4"
    assert exp_abcd.subject_target({"subject": {"target": "o/r#5"}}) == "o/r#5"
    assert exp_abcd.subject_target({"subject": {}}) is None
    assert exp_abcd.subject_target({}) is None


def test_strategy_experiments_heartbeat_path_from_tick_is_reachable_in_audit(tmp_path, monkeypatch):
    """Regression for #2347: tick.py must reach strategy_experiment.py's invocation heartbeat.

    Before the fix, strategy_experiment.py only emitted a heartbeat inside main() while tick.py
    called record_producer_strategy() and emitted the heartbeat itself, so the activation audit
    flagged strategy-experiments as heartbeat_off_path.
    """
    import capability_activation_audit as audit

    ledger = tmp_path / "audit-capabilities.json"
    capabilities.seed_declared(ledger)
    cap = capabilities.load_declared(ledger)["strategy-experiments"]

    hb = audit.heartbeat_reachable(cap)
    assert hb["status"] == "reachable", hb
    assert "tick.py:record_producer_launch" in hb["via"], hb
    assert "record_producer_launch" in hb["functions"], hb

    row = audit.audit_capability(
        "strategy-experiments",
        cap,
        emittable=set(),
        templates=set(),
        label_index={"repos": {}},
    )
    assert row["reachable"] is True, row
    assert row["defects"] == [], row
    assert "heartbeat_off_path" not in row["defects"], row

    root, meta, _members = _pair_experiment(tmp_path, monkeypatch)
    monkeypatch.setattr(exp_abcd, "EXP_DIR", root.parent)
    pair_id = next(a["arm_id"] for a in meta["arms"] if a["strategy"] == "pair")
    beats = []
    monkeypatch.setattr(
        capabilities, "production_heartbeat", lambda *a, **k: beats.append((a, k)) or True
    )
    launch_calls = []
    real_launch = strategy_experiment.record_producer_launch

    def spy_launch(*args, **kwargs):
        launch_calls.append((args, kwargs))
        return real_launch(*args, **kwargs)

    monkeypatch.setattr(strategy_experiment, "record_producer_launch", spy_launch)
    out = tick._record_producer_strategy(root.name, "a/b#7", pair_id)
    assert len(launch_calls) == 1
    assert out["heartbeat"] is True and "error" not in out, out
    assert beats == [
        (
            ("strategy-experiments", "invocation"),
            {
                "ref": root.name,
                "metadata": {
                    "source": "experiment_producer",
                    "target": "a/b#7",
                    "arm_id": pair_id,
                },
            },
        )
    ]


def test_record_producer_launch_isolates_metadata_and_heartbeat_errors(tmp_path, monkeypatch):
    beats = []
    monkeypatch.setattr(
        capabilities, "production_heartbeat", lambda *a, **k: beats.append((a, k)) or True
    )
    out_missing = strategy_experiment.record_producer_launch(
        "missing-exp", "a/b#8", "arm-pair", exp_dir=tmp_path
    )
    assert "error" in out_missing and out_missing["heartbeat"] is True, out_missing
    assert len(beats) == 1

    root, meta, _members = _pair_experiment(tmp_path, monkeypatch)
    pair_id = next(a["arm_id"] for a in meta["arms"] if a["strategy"] == "pair")

    def boom(*_args, **_kwargs):
        raise RuntimeError("ledger unavailable")

    monkeypatch.setattr(capabilities, "production_heartbeat", boom)
    out_hb_err = strategy_experiment.record_producer_launch(
        root.name, "a/b#8", pair_id, exp_dir=root.parent
    )
    assert out_hb_err["metadata"] == str(root / "strategy.json"), out_hb_err
    assert "RuntimeError: ledger unavailable" in out_hb_err["heartbeat_error"], out_hb_err
