"""Offline acceptance and failure-path proofs for the producer."""

import hashlib
import json
import os
import random
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

import exp_abcd
import experiment_producer as producer
import synthesis_promotion

ORIGINAL_GH_CALL = producer.gh_call


def _assert_red_seatbelt_allows_devnull(profile: str) -> None:
    """#2171: pytest must write `/dev/null`; the RED profile must allow it literally."""
    assert '(literal "/dev/null")' in profile


def _red_proof_pytest_command():
    import sys

    return [
        sys.executable,
        "-m",
        "pytest",
        "tests/test_red_proof.py",
        "-q",
        "--tb=line",
    ]


def _write_failing_red_test(wt: Path) -> None:
    (wt / "tests").mkdir(exist_ok=True)
    (wt / "tests/test_red_proof.py").write_text("def test_always_fails():\n    assert False\n")


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ORCH_EXPERIMENT_PRODUCER", "1")
    monkeypatch.setenv("ORCH_CAPABILITIES_PATH", str(tmp_path / "capabilities.json"))
    monkeypatch.setattr(producer, "gh_call", lambda argv: {"error": "offline"})


def test_draw_rate_is_poisson_bounded():
    rng = random.Random(677)
    days = []
    for day in range(20_000):
        count = 0
        for hour in range(24):
            now = (day * 24 + hour + 1) * 3600
            count += producer.draw(now, now - 3600, 2, count, rng)["fire"]
        days.append(count)
    assert 1.82 <= sum(days) / len(days) <= 2.0
    assert max(days) <= 4


def test_coverage_cell_older_than_21_days_is_chosen_first():
    feed = [
        {"target": "a/b#1", "task_type": "implement"},
        {"target": "a/b#2", "task_type": "testgen"},
    ]
    cells = [
        {"task_type": "implement", "agent": "a", "age_days": 2},
        {"task_type": "testgen", "agent": "b", "age_days": 22},
    ]
    assert producer.choose_subject(feed, [], cells, random.Random(1)) == {
        "subject": feed[1],
        "reason": "coverage",
    }


def test_forum_and_stalest_challenger_keep_exact_arm_identity():
    old = {"target": "a/b#1", "task_type": "implement", "created_at": "2026-01-01"}
    assert producer.choose_subject([old], [old], [], random.Random(1))["reason"] == "forum"
    cells = [
        {"task_type": "implement", "agent": a, "age_days": age}
        for a, age in [("codex", 2), ("claude", 22), ("vibe", 4)]
    ]
    arms = producer.choose_arms("implement", ["codex", "vibe", "claude"], cells, random.Random(1))
    assert [a["agents"] for a in arms] == [["codex"], ["claude"], ["codex"]]
    assert len({a["arm_id"] for a in arms}) == 3
    assert "brief" in arms[2]


def test_pacing_skip_prints_blocking_and_drainable(capsys):
    cells = [{"age_days": 22, "pacing": "shed"}, {"age_days": 30, "pacing": "ok"}]
    result = producer.draw(3600, 0, 2, 0, random.Random(1), pools={"codex": "shed"}, cells=cells)
    assert result["fire"] is False
    assert (
        capsys.readouterr().err
        == "skipped: pacing codex=shed; coverage debt 2 cells > 21d, drainable 1\n"
    )
    producer.draw(3600, 0, 2, 0, random.Random(1), pools={"codex": "shed"}, cells=[])
    assert (
        capsys.readouterr().err
        == "skipped: pacing codex=shed; coverage debt 0 cells > 21d, drainable 0\n"
    )


def test_cadence_stamps_skips_resets_daily_cap(tmp_path):
    rng = SimpleNamespace(random=lambda: 0)
    producer.cadence_draw(86400, 2, rng, pools={"x": "shed"})
    state = producer.read_state()
    assert state["last_draw_ts"] == 86400
    assert state["launched_today"] == 0
    for hour in range(1, 6):
        if producer.cadence_draw(86400 + hour * 3600, 2, rng)["fire"]:
            producer.record_launch(86400 + hour * 3600)
    assert producer.read_state()["launched_today"] == 4
    producer.cadence_draw(2 * 86400, 2, rng)
    producer.record_launch(2 * 86400)
    assert producer.read_state()["launched_today"] == 1
    producer.cadence_draw(2 * 86400 + 3600, 2, rng, skip_reason="no_subject")
    assert producer.read_state()["last_draw_ts"] == 2 * 86400 + 3600
    assert producer.read_state()["skips"]["no_subject"] == 1


def test_member_push_is_refused(tmp_path, monkeypatch):
    """Check the actual spawn environment without launching a process or pushing."""
    monkeypatch.setattr(exp_abcd.adapters, "refuse_broad_workspace", lambda *a: None)
    monkeypatch.setattr(exp_abcd.adapters, "build_command", lambda *a, **k: ["stub-agent"])
    monkeypatch.setattr(exp_abcd, "_record_execution_start", lambda *a: 0)
    monkeypatch.setattr(exp_abcd, "_completion_cmd", lambda *a: "stub")
    monkeypatch.setattr(exp_abcd, "_wrapped", lambda *a: "stub")
    monkeypatch.setattr(exp_abcd, "_record_execution_complete", lambda *a: None)
    observed = []

    def popen(argv, **kwargs):
        observed.append(kwargs["env"])
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(exp_abcd.subprocess, "Popen", popen)
    exp_abcd._spawn("codex", "full", "test", tmp_path, tmp_path / "member.log")
    assert len(observed) == 1
    env = observed[0]
    settings = {
        env[f"GIT_CONFIG_KEY_{i}"]: env[f"GIT_CONFIG_VALUE_{i}"]
        for i in range(int(env["GIT_CONFIG_COUNT"]))
    }
    assert settings["remote.origin.pushurl"] == "file:///dev/null/orch-no-push"


def test_member_remote_assertion_stops_on_pushed_ref(monkeypatch):
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda repo: Path("/tmp/unused"))
    assert (
        exp_abcd.assert_no_member_push(
            "a/b",
            "demo",
            run_fn=lambda *a, **k: SimpleNamespace(
                returncode=0, stdout="sha refs/heads/exp/demo-x"
            ),
        )
        == "member_pushed"
    )
    assert (
        exp_abcd.assert_no_member_push(
            "a/b", "demo", run_fn=lambda *a, **k: SimpleNamespace(returncode=0, stdout="")
        )
        is None
    )


def fixture_experiment(tmp_path, monkeypatch):
    root = tmp_path / "experiment"
    root.mkdir()
    arms, members = exp_abcd._normalize_arm_members(
        producer.choose_arms(
            "implement",
            ["codex", "claude"],
            [{"task_type": "implement", "agent": a, "age_days": 30} for a in ["codex", "claude"]],
            random.Random(2),
        )
    )
    meta = {
        "producer": "experiment_producer",
        "repo": "a/b",
        "subject": "a/b#3",
        "base": "main",
        "base_sha": "base",
        "launched_ts": 1000,
        "schema_version": 2,
        "arms": arms,
        "members": members,
        "spec_provenance": "issue_body",
    }
    (root / "spec.md").write_text("Gate: `python3 -m pytest -q tests/test_fix.py::test_fix`")
    meta["spec_sha256"] = hashlib.sha256((root / "spec.md").read_bytes()).hexdigest()
    (root / "meta.json").write_text(json.dumps(meta))
    monkeypatch.setattr(
        (
            synthesis_promotion.research_subjects
            if hasattr(synthesis_promotion, "research_subjects")
            else __import__("research_subjects")
        ),
        "mark_lifecycle",
        lambda *a, **k: None,
    )
    return root, meta, {"ranking": [(m["member_id"], 9 - n) for n, m in enumerate(members)]}


def test_all_local_verifications_fail_no_pr(tmp_path, monkeypatch):
    root, meta, evaluation = fixture_experiment(tmp_path, monkeypatch)
    calls = []
    result = synthesis_promotion.deliver_producer_winner(
        root,
        meta,
        evaluation,
        verify_fn=lambda *a, **k: {"ok": False},
        git_fn=lambda *a, **k: SimpleNamespace(returncode=0, stdout="commit", stderr=""),
        gh_fn=lambda argv: calls.append(argv) or {"stdout": ""},
    )
    assert result["status"] == "no_winner"
    assert not any("push" in c or "create" in c for c in calls)
    assert calls[-1] == [
        "gh",
        "api",
        "-X",
        "DELETE",
        "repos/a/b/issues/3/labels/status%3Ain-progress",
    ]


@pytest.mark.parametrize("failure", ["collision", "unavailable", "success"])
def test_direct_winner_delivery_retry_and_collision(tmp_path, monkeypatch, failure):
    root, meta, evaluation = fixture_experiment(tmp_path, monkeypatch)
    calls, pushes = [], []

    def gh(argv):
        calls.append(argv)
        if argv[2:4] == ["-X", "POST"] and argv[4].endswith("/pulls"):
            return {
                "stdout": json.dumps({"html_url": "https://github.com/a/b/pull/9", "number": 9})
            }
        if argv[2:4] in (["-X", "POST"], ["-X", "DELETE"]):
            return {"stdout": ""}
        if "issues/3" in argv[-1]:
            return {"stdout": json.dumps({"state": "open", "labels": []})}
        if failure == "unavailable":
            return {"error": "quota"}
        return {
            "stdout": json.dumps(
                [{"number": 8, "body": "Closes #3"}] if failure == "collision" else []
            )
        }

    def run(argv, **kwargs):
        if "push" in argv:
            pushes.append(argv)
        return SimpleNamespace(returncode=0, stdout="" if "status" in argv else "commit", stderr="")

    result = synthesis_promotion.deliver_producer_winner(
        root, meta, evaluation, verify_fn=lambda *a, **k: {"ok": True}, gh_fn=gh, git_fn=run
    )
    assert (
        result["status"]
        == {
            "collision": "discarded",
            "unavailable": "github_unavailable",
            "success": "delegated_or_pr",
        }[failure]
    )
    assert len(pushes) == int(failure == "success")
    if failure == "success":
        assert pushes[0][-1] == "HEAD:refs/heads/orch/exp-experiment"
        create = next(c for c in calls if c[2:4] == ["-X", "POST"] and c[4].endswith("/pulls"))
        assert "--draft" not in create
        assert "Closes a/b#3" in (root / "producer-pr.md").read_text()
        assert "experiment:experiment" in (root / "producer-pr.md").read_text()
        assert result["member_id"] == evaluation["ranking"][0][0]


def test_missing_frozen_spec_never_evaluates(tmp_path, monkeypatch):
    root, meta, _ = fixture_experiment(tmp_path, monkeypatch)
    (root / "spec.md").unlink()
    result = exp_abcd.producer_followup(
        root,
        meta,
        now=1100,
        min_idle_s=0,
        eval_timeout=1,
        collect_fn=lambda *a: pytest.fail("collected missing spec"),
        evaluate_fn=lambda *a: pytest.fail("paid for missing spec"),
    )
    assert result["reason"] == "missing_spec_recovery_refused"


@pytest.mark.parametrize("merged,expected", [(5, "fail"), (6, "pass")])
def test_trial_expires_once_and_requires_six_merged_winners(merged, expected):
    end, verdict = producer.trial_defaults(1000, active=True)
    assert verdict == "pending"
    assert producer.trial_defaults(1000 + 20 * 86400)[0] == end
    window_end = 1000 + producer.COVERAGE_DAYS * 86400
    due = window_end + producer.WINNER_MERGE_GRACE_DAYS * 86400
    assert (
        producer.trial_verdict(window_end - 1, summary_fn=lambda: pytest.fail("early poll"))
        == "pending"
    )
    assert producer.trial_verdict(due, summary_fn=lambda: {"winner_merged": merged}) == expected


@pytest.mark.parametrize("merged,expected", [(5, "pending"), (6, "pass")])
def test_a_counted_pass_is_persisted_inside_the_grace_and_a_fail_never_is(merged, expected):
    """Launches are held from the window's end until a verdict; six merged winners end the hold
    at the first daily poll, while fewer stay pending until the grace closes (no early fail)."""
    producer.trial_defaults(1000, active=True)
    inside_grace = 1000 + producer.COVERAGE_DAYS * 86400 + 86400
    summary = lambda: {"winner_merged": merged}  # noqa: E731
    assert producer.trial_verdict(inside_grace, summary_fn=summary) == expected
    assert producer.read_state().get("trial_verdict") == expected
    assert (producer.trial_launch_hold(inside_grace) is None) == (expected == "pass")
    # Polled at most once per UTC day.
    assert (
        producer.trial_verdict(inside_grace + 60, summary_fn=lambda: pytest.fail("second poll"))
        == expected
    )


def test_verdict_flake_does_not_overwrite_pass(monkeypatch):
    producer.trial_defaults(1000, active=True)
    due = 1000 + 28 * 86400
    assert producer.trial_verdict(due, summary_fn=lambda: {"winner_merged": 6}) == "pass"
    calls = []
    monkeypatch.setattr(producer, "gh_call", lambda argv: calls.append(argv) or {"error": "flake"})

    def flaked_summary():
        producer.gh_call(["gh", "api", "stub"])
        return {"winner_merged": 0, "unknowns": ["merge_state_unknown"]}

    monkeypatch.setattr(producer, "producer_summary", flaked_summary)
    assert producer.trial_verdict(due + 86400) == "pass"
    assert calls == []
    assert producer.read_state()["trial_verdict"] == "pass"


@pytest.mark.parametrize("verdict", ["pass", "fail"])
def test_persisted_verdict_never_polls(monkeypatch, verdict):
    producer.save_state({"trial_verdict": verdict})
    monkeypatch.setattr(producer, "gh_call", lambda *a: pytest.fail("terminal verdict polled gh"))
    assert (
        producer.trial_verdict(summary_fn=lambda: pytest.fail("terminal verdict recomputed"))
        == verdict
    )


def test_unknown_verdict_retries_only_once_per_utc_day(capsys):
    producer.trial_defaults(1000, active=True)
    due = 1000 + 28 * 86400
    calls = []

    def summary():
        calls.append(True)
        return {"winner_merged": 0, "unknowns": ["merge_state_unknown", "merge_state_unknown"]}

    assert producer.trial_verdict(due, summary_fn=summary) == "pending"
    assert "unknown 2" in capsys.readouterr().err
    assert producer.read_state()["trial_unknown"] == 2
    assert producer.trial_verdict(due + 1, summary_fn=summary) == "pending"
    assert len(calls) == 1
    assert producer.read_state()["last_verdict_check"] == time.strftime("%Y%m%d", time.gmtime(due))
    next_day = (int(due) // 86400 + 1) * 86400
    assert producer.trial_verdict(next_day, summary_fn=summary) == "pending"
    assert len(calls) == 2
    assert (
        producer.trial_verdict(next_day + 86400, summary_fn=lambda: {"winner_merged": 6}) == "pass"
    )


def test_report_zero_values_are_present(monkeypatch):
    import switch_review

    monkeypatch.setattr(
        producer,
        "producer_summary",
        lambda: dict(
            launched=0,
            evaluated=0,
            winner_prs=0,
            winner_merged=0,
            cells_fresh=0,
            cells_total=0,
            skips={},
            unknowns=[],
        ),
    )
    assert (
        switch_review.experiment_producer_line()
        == "  experiment producer: launched 0, evaluated 0, winner_prs 0, winner_merged 0, post_window_launches=0, cells_fresh 0/0, skipped 0 (none); no_named_test=0 (file-only=0, ci-only=0, none=0), derived_tests=0, derive_failed=0; strategy pair unmeasured (no launch counted since the counter shipped); trial_end not_started, verdict pending, days_left 21; winner merge grace 7d"
    )


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_producer_judges_are_two_neutral_agents_and_delivery_bypasses_synthesis(
    tmp_path, monkeypatch, enabled
):
    root, meta, ranking = fixture_experiment(tmp_path, monkeypatch)
    monkeypatch.setenv("ORCH_EXPERIMENT_PRODUCER", enabled)
    meta["launched_ts"] = time.time() - 10 * 3600
    (root / "meta.json").write_text(json.dumps(meta))
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path)
    for member in meta["members"]:
        log = root / exp_abcd.exp_log_path(member["agent"], member["member_id"])
        log.write_text("done")
    monkeypatch.setattr(
        exp_abcd.research_usage_guard,
        "assess_and_record_opportunity",
        lambda **kwargs: {"eligible": True, "opportunity_id": "test"},
    )
    monkeypatch.setattr(
        exp_abcd.research_usage_guard, "update_opportunity_outcome", lambda *a, **k: None
    )
    monkeypatch.setattr(
        exp_abcd, "synthesize", lambda *a, **k: pytest.fail("producer entered synthesis")
    )
    monkeypatch.setattr(exp_abcd.judge_reliability, "summarize", lambda: {"judges": {}})
    dispatched = []

    def evaluate(repo, spec, exp_id, judges, **kwargs):
        assert Path(spec).read_text() == (root / "spec.md").read_text()
        assert len(judges) == 2
        assert not set(judges) & {m["agent"] for m in meta["members"]}
        dispatched.extend(judges)
        maps = {
            j: {chr(65 + i): member["member_id"] for i, member in enumerate(meta["members"])}
            for j in judges
        }
        (root / "eval-maps.json").write_text(json.dumps(maps))
        for j in judges:
            (root / f"eval-out-{j}.txt").write_text(json.dumps({"scores": {"A": 9, "B": 7}}))
        return {"evaluators": judges}

    delivered = []
    monkeypatch.setattr(
        exp_abcd.synthesis_promotion,
        "deliver_producer_winner",
        lambda *a, **k: delivered.append(a) or {"status": "delegated_or_pr"},
    )
    monkeypatch.setattr(exp_abcd, "assert_no_member_push", lambda *a: None)
    monkeypatch.setattr(exp_abcd, "_collected_candidate_diffs", lambda *a: {"member": "diff"})
    # Use the real followup driver, so the generic reconciliation loop is covered too.
    exp_abcd.followup(min_idle_s=0, collect_fn=lambda *a: {}, evaluate_fn=evaluate)
    assert len(dispatched) == 2
    assert len(delivered) == 1
    assert len(delivered[0][2]["ranking"]) == 2


def test_followup_member_push_stops_before_judging(tmp_path, monkeypatch):
    root, meta, _ = fixture_experiment(tmp_path, monkeypatch)
    for member in meta["members"]:
        (root / exp_abcd.exp_log_path(member["agent"], member["member_id"])).write_text("done")
    meta["launched_ts"] = time.time()
    result = exp_abcd.producer_followup(
        root,
        meta,
        now=time.time(),
        min_idle_s=0,
        eval_timeout=1,
        collect_fn=lambda *a: {},
        evaluate_fn=lambda *a, **k: pytest.fail("judged pushed member"),
        push_check_fn=lambda *a: "member_pushed",
    )
    assert result["status"] == "member_pushed"


@pytest.mark.parametrize("enabled", ["0", "1"])
def test_producer_guard_retains_missing_spec_and_budget_checks(tmp_path, monkeypatch, enabled):
    import sqlite3

    import research_usage_guard as guard

    db = sqlite3.connect(":memory:")
    root, meta, _ = fixture_experiment(tmp_path, monkeypatch)
    monkeypatch.setattr(exp_abcd, "exp_paths", lambda exp_id: root)
    monkeypatch.setattr(guard.capabilities, "production_heartbeat", lambda *a, **k: None)
    kwargs = dict(
        exp_id="experiment",
        repo="a/b",
        subject="a/b#3",
        spec_text="frozen",
        base_sha="base",
        conn=db,
        evaluator_count=2,
        evaluator_agents=["cursor", "vibe"],
        now=1000,
    )
    result = guard.assess_and_record_opportunity(
        **kwargs, env={"ORCH_RESEARCH_ARM": "0", "ORCH_EXPERIMENT_PRODUCER": enabled}
    )
    assert result["eligible"] is True
    assert (
        guard.assess_and_record_opportunity(
            **kwargs, is_missing_spec=True, env={"ORCH_EXPERIMENT_PRODUCER": "1"}
        )["eligible"]
        is False
    )
    meta["producer"] = "other"
    (root / "meta.json").write_text(json.dumps(meta))
    assert (
        guard.assess_and_record_opportunity(
            **{**kwargs, "exp_id": "other"}, env={"ORCH_EXPERIMENT_PRODUCER": "1"}
        )["reason"]
        == "research_arm_disabled"
    )


def test_real_subject_plan_keeps_reservations_and_pacing(tmp_path, monkeypatch):
    import research_scheduler

    cap = {"agents": {a: {"state": "ok"} for a in ["codex", "claude", "cursor", "vibe"]}}
    monkeypatch.setattr(
        producer,
        "route_cells",
        lambda tasks, agents, **k: [
            {"task_type": "implement", "agent": a, "age_days": 25} for a in agents
        ],
    )
    monkeypatch.setattr(
        research_scheduler, "spare_capacity", lambda *a: {a: 2 for a in cap["agents"]}
    )
    item = {
        "target": "a/b#1",
        "task_type": "implement",
        "labels": [],
        "lane": "research",
        "body": "`pytest tests/test_fix.py::test_fix`",
    }
    kwargs = dict(
        learned={"implement": {"codex": {"rank": 0}, "claude": {"rank": 1}}},
        claimed_targets=set(),
        excluded_targets=set(),
        production_reserve={"codex": 2},
        rng=random.Random(2),
    )
    plan = producer.build_plan([item], cap, **kwargs)
    job = plan["planned"][0]
    assert "codex" not in job["arms"]
    assert all(value == "ok" for value in job["pools"].values())
    assert (
        producer.build_plan([item], cap, **{**kwargs, "excluded_targets": {"a/b#1"}})["planned"]
        == []
    )


@pytest.mark.parametrize("verdict,expected", [("pending", "1"), ("pass", "1"), ("fail", "0")])
def test_trial_shell_is_bash32_compatible_and_self_expiring(tmp_path, verdict, expected):
    from paths import REPO_ROOT

    source = (REPO_ROOT / "orchestrate.sh").read_text()
    start = source.index("# ORCH-ANCHOR: experiment-producer-trial")
    end = source.index(
        "unset _orch_exp_trial _orch_exp_end _orch_exp_verdict _orch_exp_default", start
    ) + len("unset _orch_exp_trial _orch_exp_end _orch_exp_verdict _orch_exp_default")
    block = source[start:end]
    prelude = f'python3() {{ echo "20261020 {verdict}"; }}; date() {{ echo 20261021; }}; '
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            prelude
            + block
            + '\nprintf "%s %s" "$ORCH_EXPERIMENT_PRODUCER" "$ORCH_EXPERIMENT_RATE_PER_DAY"',
        ],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == f"{expected} 2"
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            prelude.replace(verdict, "pass") + block + '\nprintf "%s" "$ORCH_EXPERIMENT_PRODUCER"',
        ],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert result.stdout == "1"


def test_direct_winner_candidate_links_through_existing_discovery(tmp_path, monkeypatch):
    import sqlite3

    root, meta, evaluation = fixture_experiment(tmp_path, monkeypatch)
    monkeypatch.setattr(synthesis_promotion, "_accepted_source_influences", lambda *a: [])
    member = meta["members"][0]
    receipt = {
        "candidate_id": "experiment:experiment",
        "local_verify": {member["member_id"]: {"ok": True, "verified_commit": "commit"}},
    }
    state = synthesis_promotion.compile_producer_candidate(root, meta, member, receipt, "commit")
    assert state["delivery_phase"] == "candidate_ready"
    assert state["synthesis"] == {}
    db_path = tmp_path / "brain.db"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE runs (run_id TEXT)")
        db.execute("INSERT INTO runs VALUES ('keepalive:a/b#9:codex')")

    def gh(argv):
        if "search/issues" in argv:
            return {
                "incomplete_results": False,
                "total_count": 1,
                "items": [
                    {
                        "number": 9,
                        "url": "https://api.github.com/repos/a/b/issues/9",
                        "pull_request": {"url": "https://api.github.com/repos/a/b/pulls/9"},
                    }
                ],
            }
        return {
            "number": 9,
            "url": "https://api.github.com/repos/a/b/pulls/9",
            "body": "Candidate ID: `experiment:experiment`",
            "base": {"repo": {"full_name": "a/b"}},
        }

    result = synthesis_promotion.default_delivery_discovery(state, gh_fn=gh, db_path=db_path)
    assert result["status"] == "linked"
    synthesis_promotion.link_delivery(
        root,
        delivery_run_id=result["run_id"],
        delivery_ref=result["ref"],
        pr_number=result["pr_number"],
    )
    assert synthesis_promotion.load_state(root)["delivery_phase"] == "delegated_or_pr"


def test_keepalive_label_retries_and_expired_subject_is_released(tmp_path, monkeypatch):
    root, meta, _ = fixture_experiment(tmp_path, monkeypatch)
    receipt = {
        "status": "delegated_or_pr",
        "pr_url": "https://github.com/a/b/pull/9",
        "pr_number": 9,
        "winner": "cursor",
        "label_result": {"error": "quota"},
    }
    (root / "producer-delivery.json").write_text(json.dumps(receipt))
    calls = []
    result = exp_abcd.producer_followup(
        root,
        meta,
        now=time.time(),
        min_idle_s=0,
        eval_timeout=1,
        collect_fn=None,
        evaluate_fn=None,
        gh_fn=lambda argv: calls.append(argv) or {"stdout": ""},
    )
    assert calls == [
        ["gh", "api", "-X", "POST", "repos/a/b/issues/9/labels", "-f", "labels[]=agent:cursor"]
    ]
    assert "error" not in result["label_result"]
    (root / "producer-delivery.json").unlink()
    result = exp_abcd.producer_followup(
        root,
        meta,
        now=meta["launched_ts"] + 72 * 3600,
        min_idle_s=0,
        eval_timeout=1,
        collect_fn=None,
        evaluate_fn=None,
        gh_fn=lambda argv: calls.append(argv) or {"stdout": ""},
    )
    assert result["reason"] == "72h_without_pr"
    assert calls[-1] == [
        "gh",
        "api",
        "-X",
        "DELETE",
        "repos/a/b/issues/3/labels/status%3Ain-progress",
    ]


def plan_fixture(monkeypatch, *, shed=True):
    import research_scheduler
    import router

    agents = ["codex", "claude", "cursor", "vibe", "muse"]
    cap = {"agents": {a: {"state": "shed" if shed and a == "claude" else "ok"} for a in agents}}
    monkeypatch.setattr(
        router, "ROUTE_TABLE", {"implement": {"agents": [{"agent": a} for a in agents]}}
    )
    monkeypatch.setattr(router, "BACKUP_AGENTS", set())
    monkeypatch.setattr(
        producer,
        "route_cells",
        lambda *a, **k: [
            {"agent": a, "task_type": "implement", "age_days": 100 if a == "claude" else 25}
            for a in agents
        ],
    )
    monkeypatch.setattr(research_scheduler, "spare_capacity", lambda *a: {a: 5 for a in agents})
    return cap, dict(
        learned={"implement": {"codex": {"rank": 0}}},
        claimed_targets=set(),
        excluded_targets=set(),
        production_reserve={},
        rng=random.Random(2),
    )


@pytest.mark.parametrize("block", [None, "lock", "unevaluated_cap", "cooldown", "fresh_warn"])
def test_shed_agent_does_not_latch_firing_launch(tmp_path, monkeypatch, capsys, block):
    import tick

    cap, kwargs = plan_fixture(monkeypatch)
    fresh_warn = block == "fresh_warn"
    if fresh_warn:
        block = None
        cap["agents"]["claude"]["state"] = "warn"
        monkeypatch.setattr(
            producer,
            "route_cells",
            lambda *a, **k: [
                {"agent": a, "task_type": "implement", "age_days": 1} for a in cap["agents"]
            ],
        )
    item = {
        "target": "a/b#3",
        "task_type": "implement",
        "body": "`pytest tests/test_fix.py::test_fix`",
    }
    monkeypatch.setattr(tick.claims, "reap_stale", lambda: None)
    monkeypatch.setattr(tick.claims, "active_claims", lambda: {})
    monkeypatch.setattr(tick.claims, "claim", lambda *a: True)
    monkeypatch.setattr(tick.claims, "release", lambda *a: None)
    monkeypatch.setattr(tick.capabilities, "production_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(tick.research_subjects, "assess_candidate", lambda **k: {"eligible": True})
    monkeypatch.setattr(tick.research_subjects, "record_subject", lambda *a, **k: None)
    monkeypatch.setattr(tick.research_subjects, "record_event", lambda *a, **k: None)
    monkeypatch.setattr(producer, "issue_status", lambda *a, **k: {"stdout": ""})
    monkeypatch.setattr(exp_abcd, "exp_paths", lambda exp_id: tmp_path / exp_id)
    monkeypatch.setattr(
        tick.research_subjects,
        "subject_identity",
        lambda *a, **k: {"subject_id": "s", "subject_family_id": "f"},
    )
    if block == "lock":
        monkeypatch.setattr(producer, "issue_status", lambda *a, **k: {"error": "no lock"})
    elif block:
        monkeypatch.setattr(
            tick.research_subjects,
            "assess_candidate",
            lambda **k: {"eligible": False, "reason": block},
        )
    rng = random.Random(2)
    rng.random = lambda: 0
    launched = []
    result = tick.research_tick(
        [item],
        cap,
        dry_run=False,
        learned=kwargs["learned"],
        rng=rng,
        issue_body_fn=lambda *a: item["body"],
        prepare_fn=lambda *a, **k: launched.append(a) or {"launched": [], "base_sha": "base"},
    )
    if block:
        assert result["active"] is False
        assert not launched
        state = producer.read_state()
        assert state["launched_today"] == 0
        assert state["skips"]["lock_add_failed" if block == "lock" else block] == 1
        return
    assert result["active"] is True
    assert len(launched) == 1
    arms = launched[0][3]
    assert {a for arm in arms for a in arm["agents"]} <= {"codex", "cursor", "vibe", "muse"}
    assert "claude" not in {a for arm in arms for a in arm["agents"]}
    assert (
        "coverage debt 0 cells > 21d, drainable 0"
        if fresh_warn
        else "coverage debt 5 cells > 21d, drainable 4"
    ) in capsys.readouterr().err
    assert producer.read_state()["launched_today"] == 1


def test_producer_named_test_admission_and_derivation(tmp_path, monkeypatch):
    assert producer.named_test("`pytest -q`") is None
    cap, kwargs = plan_fixture(monkeypatch)
    plan = producer.build_plan([{"target": "a/b#3", "body": "Implement a feature"}], cap, **kwargs)
    assert plan["planned"] == []
    assert {"target": "a/b#3", "reason": "no_named_test", "test_class": "none"} in plan["skipped"]
    for body in ("Run `tests/test_x.py`", "Run tests/test_x.py"):
        assert producer.named_test(body) == "pytest tests/test_x.py"
        admitted = producer.build_plan([{"target": "a/b#3", "body": body}], cap, **kwargs)
        assert admitted["planned"][0]["target"] == "a/b#3"
    body = "## Acceptance Criteria\n- [ ] The feature is fixed."
    admitted = producer.build_plan([{"target": "a/b#3", "body": body}], cap, **kwargs)
    assert admitted["planned"][0]["target"] == "a/b#3"
    package = tmp_path / "package.json"
    package.write_text(json.dumps({"scripts": {"test": "vitest run"}, "packageManager": "pnpm@9"}))
    assert (
        producer.named_test("Run `.github/scripts/x.test.js`", tmp_path)
        == "pnpm test -- .github/scripts/x.test.js"
    )
    package.write_text("{}")
    assert producer.named_test("Run `x.test.js`", tmp_path) is None
    (tmp_path / "x.test.js").write_text("const test = require('node:test');")
    assert producer.named_test("Run `x.test.js`", tmp_path) == "node --test x.test.js"
    frontend = tmp_path / "frontend"
    frontend.mkdir()
    (frontend / "package.json").write_text(json.dumps({"scripts": {"test": "vitest run"}}))
    js_command = producer.named_test("Run frontend/src/map.test.tsx", tmp_path)
    assert js_command == "npm --prefix frontend test -- src/map.test.tsx"
    assert producer.named_test_paths(js_command) == ["frontend/src/map.test.tsx"]
    assert producer.named_test(f"`{js_command}`") == js_command
    from synthesis_promotion import _safe_command

    assert _safe_command(["node", "--test", "x.test.js"])
    assert _safe_command(["npm", "--prefix", "frontend", "test", "--", "src/map.test.tsx"])
    assert not _safe_command(["npm", "--prefix", "../other", "test"])
    producer_derivation_proof(tmp_path, monkeypatch)


def test_refused_duplicate_judging_releases_the_subject_once(tmp_path, monkeypatch):
    root, meta, _ = fixture_experiment(tmp_path, monkeypatch)
    delivery_path = root / "producer-delivery.json"
    evaluation_path = root / "producer-evaluation.json"
    for member in meta["members"]:
        log = root / exp_abcd.exp_log_path(member["agent"], member["member_id"])
        log.write_text("done")
        os.utime(log, (1800, 1800))
    judging_attempts = []

    def refuse_judging(**kwargs):
        assert not evaluation_path.exists()
        judging_attempts.append(kwargs["candidate_diffs"])
        return {
            "decision": "duplicate",
            "eligible": False,
            "reason": "duplicate_signature_failed",
            "opportunity_id": 1,
        }

    monkeypatch.setattr(
        exp_abcd.research_usage_guard, "assess_and_record_opportunity", refuse_judging
    )
    calls = []

    def release(target, locked, *, gh_fn):
        receipt = json.loads(delivery_path.read_text())
        assert receipt["status"] == "no_winner"
        assert receipt["reason"] == "judging refused: duplicate_signature_failed"
        calls.append((target, locked))
        return {"stdout": ""}

    monkeypatch.setattr(producer, "issue_status", release)
    kwargs = dict(
        min_idle_s=100,
        eval_timeout=1,
        collect_fn=lambda *a: {"diffs": {"member": {"diff": "diff"}}},
        evaluate_fn=lambda *a, **k: pytest.fail("judging refused"),
        push_check_fn=lambda *a: None,
    )
    results = [
        exp_abcd.producer_followup(root, meta, now=now, **kwargs) for now in (2000, 2100, 2200)
    ]
    assert calls == [("a/b#3", False)]
    assert judging_attempts == [{"member": "diff"}]
    assert [result["status"] for result in results] == ["no_winner"] * 3
    assert not evaluation_path.exists()
    receipt = json.loads(delivery_path.read_text())
    assert receipt["status"] == "no_winner"
    assert receipt["reason"] == "judging refused: duplicate_signature_failed"
    assert receipt["lock_released_ts"] == 2000


@pytest.mark.parametrize("status", ["merged", "no_winner", "discarded", "expired"])
def test_five_terminal_followups_release_once(tmp_path, monkeypatch, status):
    root, meta, _ = fixture_experiment(tmp_path, monkeypatch)
    meta["launched_ts"] = time.time()
    (root / "meta.json").write_text(json.dumps(meta))
    (root / "producer-delivery.json").write_text(json.dumps({"status": status}))
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path)
    calls = []
    monkeypatch.setattr(producer, "issue_status", lambda *a, **k: calls.append(a) or {"stdout": ""})
    monkeypatch.setattr(
        synthesis_promotion, "load_state", lambda *a: pytest.fail("legacy reconciliation")
    )
    for _ in range(5):
        exp_abcd.followup(collect_fn=lambda *a: pytest.fail("collected terminal experiment"))
    assert calls == [("a/b#3", False)]
    assert json.loads((root / "producer-delivery.json").read_text())["lock_released_ts"] > 0


def test_terminal_release_retries_until_success(tmp_path, monkeypatch):
    root, meta, _ = fixture_experiment(tmp_path, monkeypatch)
    (root / "producer-delivery.json").write_text(json.dumps({"status": "discarded"}))
    calls = []

    def release(*a, **k):
        calls.append(a)
        return {"error": "temporary"} if len(calls) == 1 else {"stdout": ""}

    monkeypatch.setattr(producer, "issue_status", release)
    for _ in range(5):
        exp_abcd.producer_followup(
            root, meta, now=2000, min_idle_s=0, eval_timeout=1, collect_fn=None, evaluate_fn=None
        )
    assert len(calls) == 2
    assert json.loads((root / "producer-delivery.json").read_text())["lock_released_ts"] == 2000


@pytest.mark.parametrize(
    "failure", [ValueError("broken followup"), RuntimeError("broken followup")]
)
def test_producer_exception_never_falls_through(tmp_path, monkeypatch, failure):
    root, meta, _ = fixture_experiment(tmp_path, monkeypatch)
    meta["launched_ts"] = time.time()
    (root / "meta.json").write_text(json.dumps(meta))
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path)

    def broken(*a, **k):
        raise failure

    monkeypatch.setattr(exp_abcd, "producer_followup", broken)
    monkeypatch.setattr(
        synthesis_promotion, "load_state", lambda *a: pytest.fail("load_state called")
    )
    result = exp_abcd.followup()
    receipt = json.loads((root / "producer-delivery.json").read_text())
    assert receipt["error"] == "broken followup"
    assert receipt["ts"] > 0
    assert result["processed"][0]["error"] == "broken followup"


def test_producer_scan_uses_meta_age_not_directory_mtime(tmp_path, monkeypatch):
    root, meta, _ = fixture_experiment(tmp_path, monkeypatch)
    meta["launched_ts"] = time.time() - (producer.PRODUCER_FOLLOWUP_DAYS + 1) * 86400
    (root / "meta.json").write_text(json.dumps(meta))
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path)
    monkeypatch.setattr(
        exp_abcd, "producer_followup", lambda *a, **k: pytest.fail("old producer scanned")
    )
    monkeypatch.setattr(
        synthesis_promotion, "load_state", lambda *a: pytest.fail("legacy reconciliation")
    )
    assert exp_abcd.followup()["processed"] == []


@pytest.mark.parametrize("timeout", [True, False])
@pytest.mark.parametrize("evaluated", [True, False])
def test_remote_unknown_never_delivers_and_retries(tmp_path, monkeypatch, timeout, evaluated):
    root, meta, ranking = fixture_experiment(tmp_path, monkeypatch)
    for member in meta["members"]:
        (root / exp_abcd.exp_log_path(member["agent"], member["member_id"])).write_text("done")
    if evaluated:
        (root / "producer-evaluation.json").write_text(json.dumps(ranking))
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda *a: tmp_path)
    checks = []

    def remote(*a, **k):
        checks.append(a)
        if timeout:
            raise subprocess.TimeoutExpired("git ls-remote", 60)
        return SimpleNamespace(returncode=1, stdout="", stderr="remote down")

    for _ in range(2):
        result = exp_abcd.producer_followup(
            root,
            meta,
            now=1100,
            min_idle_s=-(10**10),
            eval_timeout=1,
            collect_fn=lambda *a: pytest.fail("collected unknown remote"),
            evaluate_fn=lambda *a: pytest.fail("judged unknown remote"),
            deliver_fn=lambda *a, **k: pytest.fail("delivered unknown remote"),
            push_check_fn=lambda *a: exp_abcd.assert_no_member_push(*a, run_fn=remote),
        )
        assert result["status"] == "remote_unknown"
    assert len(checks) == 2


@pytest.mark.parametrize("merged,verdict", [(6, "pass"), (5, "fail")])
def test_report_writes_due_trial_verdict(monkeypatch, merged, verdict):
    import switch_review

    now = time.time()
    producer.trial_defaults(
        now - (producer.COVERAGE_DAYS + producer.WINNER_MERGE_GRACE_DAYS) * 86400 - 1, active=True
    )
    monkeypatch.setattr(
        producer,
        "producer_summary",
        lambda: dict(
            launched=6,
            evaluated=6,
            winner_prs=6,
            winner_merged=merged,
            cells_fresh=0,
            cells_total=0,
            skips={},
            unknowns=[],
        ),
    )
    line = switch_review.experiment_producer_line()
    assert f"verdict {verdict}, days_left 0" in line
    assert "winner merge grace 7d" in line
    assert producer.read_state()["trial_verdict"] == verdict


def test_shadow_does_not_start_trial():
    producer.trial_defaults(1000)
    assert "trial_start" not in producer.read_state()
    producer.trial_defaults(2000, active=True)
    assert producer.read_state()["trial_start"] == 2000
    producer.trial_defaults(3000, active=True)
    assert producer.read_state()["trial_start"] == 2000


def test_merge_grace_counts_only_trial_launches(tmp_path):
    from datetime import datetime, timezone

    start = 1000
    producer.trial_defaults(start, active=True)
    end = start + producer.COVERAGE_DAYS * 86400
    merge_end = end + producer.WINNER_MERGE_GRACE_DAYS * 86400
    merged_at = {}
    for n, (launched, merged) in enumerate(
        [
            (start, end + 1),
            (end, merge_end),
            (end - 1, merge_end + 1),
            (start - 1, end),
            (end + 1, end + 2),
        ]
    ):
        root = tmp_path / str(n)
        root.mkdir()
        (root / "meta.json").write_text(
            json.dumps({"producer": "experiment_producer", "repo": "a/b", "launched_ts": launched})
        )
        (root / "producer-delivery.json").write_text(
            json.dumps({"pr_url": "url", "pr_number": n, "scored_arms": 2})
        )
        merged_at[n] = datetime.fromtimestamp(merged, timezone.utc).isoformat()

    def gh(argv):
        return {"stdout": json.dumps({"merged_at": merged_at[int(argv[-1].rsplit("/", 1)[1])]})}

    result = producer.producer_summary(tmp_path, gh_fn=gh)
    assert result["post_window_launches"] == 1
    assert result["launched"] == 3
    assert result["winner_merged"] == 2


def test_rest_lock_mutations_and_missing_label_is_success(monkeypatch):
    add, delete = [], []
    producer.issue_status("a/b#3", True, gh_fn=lambda a: add.append(a) or {})
    producer.issue_status("a/b#3", False, gh_fn=lambda a: delete.append(a) or {})
    assert add == [
        [
            "gh",
            "api",
            "-X",
            "POST",
            "repos/a/b/issues/3/labels",
            "-f",
            "labels[]=status:in-progress",
        ]
    ]
    assert delete == [
        ["gh", "api", "-X", "DELETE", "repos/a/b/issues/3/labels/status%3Ain-progress"]
    ]
    monkeypatch.setattr(
        producer.subprocess,
        "run",
        lambda *a, **k: SimpleNamespace(returncode=1, stderr="gh: Not Found (HTTP 404)", stdout=""),
    )
    # Exercise real gh_call, bypassing the suite's injected offline boundary.
    from unittest.mock import patch

    with patch.object(producer, "gh_call", ORIGINAL_GH_CALL):
        assert "error" not in producer.issue_status("a/b#3", False)
        assert "error" in producer.issue_status("a/b#3", True)


def test_verification_gets_named_nodes_and_rejects_worktree_changes(tmp_path, monkeypatch):
    root, meta, ranking = fixture_experiment(tmp_path, monkeypatch)
    calls = []
    statuses = {}

    def git_run(argv, **kwargs):
        wt = argv[2]
        if "status" in argv:
            statuses[wt] = statuses.get(wt, 0) + 1
            out = "" if statuses[wt] == 1 else "?? generated.txt"
        else:
            out = "commit"
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    def verify(*a, **kwargs):
        calls.append(kwargs)
        return {"ok": True}

    result = synthesis_promotion.deliver_producer_winner(
        root,
        meta,
        ranking,
        verify_fn=verify,
        git_fn=git_run,
        gh_fn=lambda argv: {"stdout": ""},
    )
    assert result["status"] == "no_winner"
    assert calls and all(k["test_paths"] == ["tests/test_fix.py::test_fix"] for k in calls)
    assert all(
        v["error"] == "verification_changed_worktree" for v in result["local_verify"].values()
    )


def test_local_verify_copies_named_node_file(tmp_path, monkeypatch):
    import local_verify

    wt = tmp_path / "work"
    (wt / "tests").mkdir(parents=True)
    (wt / "tests/test_fix.py").write_text("def test_fix(): assert True\n")
    monkeypatch.setattr(local_verify, "_changed_paths", lambda *a: ["src/fix.py"])
    monkeypatch.setattr(local_verify, "_extract_base", lambda *a: None)
    runs = []

    def run(command, cwd, timeout):
        runs.append(cwd)
        assert (cwd / "tests/test_fix.py").exists()
        return {
            "ok": len(runs) == 1,
            "returncode": 0 if len(runs) == 1 else 1,
            "stdout_tail": "1 failed",
            "stderr_tail": "",
        }

    monkeypatch.setattr(local_verify, "_run", run)
    selected = []

    def nodes(root, command, paths, timeout):
        selected.extend(paths)
        return {"verdict": "PASS", "hollow_nodes": [], "counts": {"nodes": 1}}

    monkeypatch.setattr(local_verify, "_analyse_nodes", nodes)
    result = local_verify.verify(
        wt,
        test_cmd="pytest tests/test_fix.py::test_fix",
        test_paths=["tests/test_fix.py::test_fix"],
    )
    assert result["copied_test_paths"] == ["tests/test_fix.py"]
    assert selected == ["tests/test_fix.py::test_fix"]


def test_build_plan_skip_line_has_zero_drainable_for_absent_feed_classes(monkeypatch, capsys):
    import router

    cap, kwargs = plan_fixture(monkeypatch)
    for row in cap["agents"].values():
        row["state"] = "warn"
    cap["agents"]["codex"]["state"] = "ok"
    monkeypatch.setattr(
        router,
        "ROUTE_TABLE",
        {
            "implement": {"agents": [{"agent": "claude"}]},
            "testgen": {"agents": [{"agent": "codex"}]},
        },
    )
    monkeypatch.setattr(
        producer,
        "route_cells",
        lambda *a, **k: [
            {"task_type": "implement", "agent": "claude", "age_days": 25},
            {"task_type": "testgen", "agent": "codex", "age_days": 25},
        ],
    )
    item = {"target": "a/b#3", "body": "`pytest tests/test_fix.py`", "task_type": "implement"}
    plan = producer.build_plan([item], cap, **kwargs)
    assert plan["planned"] == []
    assert capsys.readouterr().err == (
        "pacing claude=warn, cursor=warn, muse=warn, vibe=warn; "
        "coverage debt 2 cells > 21d, drainable 0\n"
    )


def test_no_named_test_skip_recorded_once_per_issue_per_utc_day(monkeypatch):
    import tick

    cap, _ = plan_fixture(monkeypatch, shed=False)
    monkeypatch.setattr(tick.claims, "reap_stale", lambda: None)
    monkeypatch.setattr(tick.claims, "active_claims", lambda: {})
    events = []
    monkeypatch.setattr(tick.research_subjects, "record_event", lambda *a, **k: events.append(k))
    clock = [86400.0]
    monkeypatch.setattr(producer.time, "time", lambda: clock[0])
    items = [{"target": f"a/b#{n}", "body": "No named test"} for n in (3, 4)]
    for _ in range(2):
        tick.research_tick(items, cap, dry_run=False)
    assert producer.read_state()["skips"]["no_named_test"] == 2
    assert len(events) == 4  # two issue rejections plus one no_subject per tick
    assert producer.read_state()["skips"]["no_subject"] == 2
    clock[0] = 2 * 86400
    tick.research_tick(items, cap, dry_run=False)
    assert producer.read_state()["skips"]["no_named_test"] == 4
    assert producer.read_state()["no_named_test_classes"] == {"none": 4}
    assert producer.record_skip("no_named_test", target="a/b#5", test_class="ci-only")
    assert not producer.record_skip("no_named_test", target="a/b#5", test_class="ci-only")
    assert producer.read_state()["no_named_test_classes"] == {"none": 4, "ci-only": 1}


@pytest.mark.parametrize(
    "response", [{"error": "flake"}, {"stdout": '{"merge_state_unknown": true}'}]
)
def test_unknown_winner_merge_never_fails_trial(tmp_path, monkeypatch, response):
    producer.trial_defaults(1000, active=True)
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path)
    for n in range(2):
        root = tmp_path / str(n)
        root.mkdir()
        (root / "meta.json").write_text(
            json.dumps(
                {
                    "producer": "experiment_producer",
                    "repo": "a/b",
                    "launched_ts": 1000,
                }
            )
        )
        (root / "producer-delivery.json").write_text(json.dumps({"pr_url": "url", "pr_number": n}))
    calls = []
    monkeypatch.setattr(producer, "gh_call", lambda argv: calls.append(argv) or response)
    assert producer.trial_verdict(1000 + 28 * 86400) == "pending"
    assert len(calls) == 2
    assert producer.read_state()["trial_unknown"] == 2


def test_trial_defaults_failure_is_visible_and_defaults_off():
    from paths import REPO_ROOT

    source = (REPO_ROOT / "orchestrate.sh").read_text()
    block = source[
        source.index("# ORCH-ANCHOR: experiment-producer-trial") : source.index(
            "# ORCH-ANCHOR: heartbeat-producers"
        )
    ]
    result = subprocess.run(
        [
            "/bin/bash",
            "-c",
            "python3() { return 1; }; " + block + '\nprintf "%s" "$ORCH_EXPERIMENT_PRODUCER"',
        ],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert result.stdout == "0"
    assert "ERROR: experiment producer --trial-defaults failed; defaulting off" in result.stderr


def test_corrupt_non_producer_meta_never_holds_the_verdict(tmp_path, monkeypatch):
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path)
    (tmp_path / "legacy").mkdir()
    (tmp_path / "legacy" / "meta.json").write_text("{not json")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "meta.json").write_text(json.dumps({"producer": "research"}))
    summary = producer.producer_summary(tmp_path, gh_fn=lambda argv: pytest.fail("polled"))
    assert summary["unknowns"] == []
    assert summary["unreadable_meta"] == 1


def test_unresolved_unknown_resolves_to_a_persisted_fail(capsys):
    producer.trial_defaults(1000, active=True)
    stuck = lambda: {"winner_merged": 2, "unknowns": ["merge_state_unknown"]}  # noqa: E731
    due = 1000 + (producer.COVERAGE_DAYS + producer.WINNER_MERGE_GRACE_DAYS) * 86400
    assert producer.trial_verdict(due, summary_fn=stuck) == "pending"
    state = producer.read_state()
    bound = due + producer.UNRESOLVED_UNKNOWN_DAYS * 86400
    assert state["resolves_on"] == time.strftime("%Y%m%d", time.gmtime(bound))
    assert "resolves fail on" in capsys.readouterr().err
    assert producer.trial_verdict(bound - 86400, summary_fn=stuck) == "pending"
    assert producer.trial_verdict(bound, summary_fn=stuck) == "fail"
    assert producer.read_state()["trial_reason"] == "unresolved_unknown"
    assert producer.trial_verdict(bound + 86400 * 400, summary_fn=stuck) == "fail"


def test_six_merged_pass_even_with_unknowns():
    producer.trial_defaults(1000, active=True)
    due = 1000 + (producer.COVERAGE_DAYS + producer.WINNER_MERGE_GRACE_DAYS) * 86400
    summary = lambda: {"winner_merged": 6, "unknowns": ["merge_state_unknown"]}  # noqa: E731
    assert producer.trial_verdict(due, summary_fn=summary) == "pass"


@pytest.mark.parametrize(
    "offset,verdict,launches,receipt",
    [
        (-1, "pending", True, ""),
        (0, "pending", False, "verdict pending (resolves by 20260212); launches held"),
        (1, "pending", False, "verdict pending (resolves by 20260212); launches held"),
        (1, "pass", True, ""),
        (
            1,
            "fail",
            False,
            "trial verdict fail (unresolved_unknown); launches stopped — owner decision",
        ),
    ],
)
def test_trial_window_gates_real_plan(monkeypatch, capsys, offset, verdict, launches, receipt):
    import research_scheduler

    start = 1767225600  # 2026-01-01 UTC
    producer.trial_defaults(start, active=True)
    state = producer.read_state()
    state.update(trial_verdict=verdict, trial_reason="unresolved_unknown")
    producer.save_state(state)
    end = producer.trial_window_end(state)
    monkeypatch.setattr(producer.time, "time", lambda: end + offset)
    # A stale shell fallback must never move the persisted trial's window.
    monkeypatch.setenv("ORCH_EXPERIMENT_TRIAL_END", "20990101")
    monkeypatch.setattr(
        producer,
        "route_cells",
        lambda *a, **k: [
            {"task_type": "implement", "agent": agent, "age_days": 25}
            for agent in ["codex", "claude"]
        ],
    )
    monkeypatch.setattr(research_scheduler, "spare_capacity", lambda *a: {"codex": 2, "claude": 2})
    monkeypatch.setattr(
        __import__("capacity"), "experiment_pacing", lambda *a: {"codex": "ok", "claude": "ok"}
    )
    plan = producer.build_plan(
        [{"target": "a/b#1", "task_type": "implement", "body": "`pytest tests/test_fix.py`"}],
        {"agents": {"codex": {}, "claude": {}}},
        learned={},
        claimed_targets=set(),
        excluded_targets=set(),
        production_reserve={},
        rng=random.Random(2),
    )
    assert bool(plan["planned"]) is launches
    output = capsys.readouterr().err
    if receipt:
        assert receipt in output
    else:
        assert "launches held" not in output
        assert "launches stopped" not in output


def test_shell_trial_end_fallback_is_used_by_hold_and_accounting(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_EXPERIMENT_TRIAL_END", "20260122")
    end = producer.trial_window_end({})
    assert "trial window ended 20260122" in producer.trial_launch_hold(end)
    root = tmp_path / "late"
    root.mkdir()
    (root / "meta.json").write_text(
        json.dumps(
            {
                "producer": "experiment_producer",
                "launched_ts": end + 1,
            }
        )
    )
    assert producer.producer_summary(tmp_path)["post_window_launches"] == 1


def test_held_trial_can_resolve_and_clear_without_new_launches():
    producer.trial_defaults(1000, active=True)
    end = producer.trial_window_end(producer.read_state())
    assert "launches held" in producer.trial_launch_hold(end)
    assert (
        producer.trial_verdict(
            end + producer.WINNER_MERGE_GRACE_DAYS * 86400,
            summary_fn=lambda: {"winner_merged": 6},
        )
        == "pass"
    )
    assert producer.trial_launch_hold(end + 8 * 86400) is None


def test_failed_trial_receipt_survives_switch_off_and_drain(monkeypatch, capsys):
    import tick

    # A current-generation failed trial: the receipt must still print with the switch off.
    producer.save_state(
        {
            "trial_generation": producer.TRIAL_GENERATION,
            "trial_verdict": "fail",
            "trial_reason": "unresolved_unknown",
        }
    )
    monkeypatch.setattr(tick.claims, "reap_stale", lambda: None)
    monkeypatch.setattr(tick.claims, "active_claims", lambda: {})
    monkeypatch.setattr(
        tick.research_scheduler,
        "build_research_plan",
        lambda *a, **k: {"planned": [], "skipped": [], "candidates": []},
    )
    tick.research_tick([], {}, dry_run=False, env={"ORCH_EXPERIMENT_PRODUCER": "0"})
    assert (
        "producer: trial verdict fail (unresolved_unknown); launches stopped — owner decision"
        in capsys.readouterr().err
    )


def producer_derivation_proof(tmp_path, monkeypatch):
    """Exercise real commits, assertion RED, and comparison seeding without agent CLIs."""
    canon = tmp_path / "repo"
    canon.mkdir()

    def git(wt, *args):
        return subprocess.run(
            ["git", "-C", str(wt), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git(canon, "init", "-b", "main")
    git(canon, "config", "user.email", "test@example.com")
    git(canon, "config", "user.name", "Test")
    (canon / "feature.txt").write_text("old")
    git(canon, "add", ".")
    git(canon, "commit", "-m", "base")
    base = git(canon, "rev-parse", "HEAD")
    git(canon, "update-ref", "refs/remotes/origin/main", base)
    # A dependency visible ONLY in the consumer environment must collect in RED.
    import venv

    # Symlinks preserve the shared-library lookup for python-build-standalone interpreters.
    venv.EnvBuilder(system_site_packages=True, with_pip=False, symlinks=True).create(
        canon / ".venv"
    )
    consumer_python = canon / ".venv/bin/python"
    site = subprocess.check_output(
        [str(consumer_python), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
        text=True,
    ).strip()
    # Nested venvs inherit base packages, so expose pytest from the current runner's venv too.
    (Path(site) / "test_runner.pth").write_text(str(Path(pytest.__file__).parent.parent) + "\n")
    (Path(site) / "consumer_only_731.py").write_text("VALUE = 'fixed'\n")
    root = tmp_path / "derived-experiment"
    root.mkdir()
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda repo: canon)
    monkeypatch.setattr(exp_abcd.provision, "base_branch", lambda repo: "main")
    monkeypatch.setattr(exp_abcd, "exp_paths", lambda exp_id: root)
    monkeypatch.setattr(
        exp_abcd,
        "exp_worktree",
        lambda repo, exp_id, agent, member: tmp_path / (exp_id + "-" + member),
    )
    monkeypatch.setattr(exp_abcd.feedback, "record_run", lambda *a, **kw: None)
    # The real RED sandbox cannot nest inside Codex's sandbox. Test its command
    # and environment separately; this fixture executes only our own tiny test.
    monkeypatch.setattr(producer, "_red_sandbox", lambda argv, *a: argv)
    original_freeze = producer.freeze_test
    events = []

    def derive(agent, prompt, wt):
        assert agent == "codex" and "Acceptance Criteria" in prompt
        events.append("derive")
        (wt / "tests").mkdir()
        (wt / "tests/test_feature.py").write_text(
            "from pathlib import Path\nfrom consumer_only_731 import VALUE\ndef test_feature():\n    assert Path('feature.txt').read_text() == VALUE\n"
        )
        git(wt, "add", "tests/test_feature.py")
        git(wt, "commit", "-m", "failing acceptance test")
        (wt / "test-command.txt").write_text("pytest tests/test_feature.py")

    def freeze(*a, **kw):
        result = original_freeze(*a, **kw, derive_fn=derive)
        events.append("frozen")
        return result

    monkeypatch.setattr(producer, "freeze_test", freeze)

    def spawn(agent, mode, prompt, wt, log, **kwargs):
        assert events[0:2] == ["derive", "frozen"]
        meta = json.loads((root / "meta.json").read_text())
        assert meta["named_test"] == "pytest tests/test_feature.py"
        assert meta["test_source"] == "derived"
        assert git(wt, "rev-parse", "HEAD") == meta["test_commit"]
        assert (
            hashlib.sha256((wt / "tests/test_feature.py").read_bytes()).hexdigest()
            == meta["test_sha256"]["tests/test_feature.py"]
        )
        events.append("arm")
        return 123

    monkeypatch.setattr(exp_abcd, "_spawn", spawn)
    spec = tmp_path / "spec.md"
    spec.write_text("## Acceptance Criteria\n- [ ] feature.txt contains fixed.\n")
    arms = [{"arm_id": a, "agents": [a], "strategy": "single"} for a in ["codex", "claude"]]
    result = exp_abcd.prepare_arms(
        "a/b", str(spec), "derived", arms, producer_metadata={"producer": "experiment_producer"}
    )
    assert len(result["launched"]) == 2
    assert events == ["derive", "frozen", "arm", "arm"]
    assert result["test_source"] == "derived"
    assert not (tmp_path / "derived-test-spec").exists()
    assert not git(canon, "branch", "--list", exp_abcd.exp_branch("derived", "codex", "test-spec"))
    assert (
        git(canon, "rev-parse", "refs/experiment-tests/derived/codex")
        == json.loads((root / "meta.json").read_text())["test_commit"]
    )
    assert "1 failed" in (root / "test-spec-red.log").read_text()
    producer.record_launch(test_source="derived")
    assert producer.producer_summary(tmp_path)["derived_tests"] == 1
    meta = json.loads((root / "meta.json").read_text())
    meta["subject"] = "a/b#3"
    with monkeypatch.context() as frozen_guard:
        frozen_guard.setattr(
            exp_abcd,
            "exp_worktree",
            lambda repo, exp_id, agent, member: tmp_path / ("derived-" + member),
        )
        frozen_guard.setattr(
            __import__("research_subjects"), "mark_lifecycle", lambda *a, **k: None
        )
        for member in meta["members"]:
            test = tmp_path / ("derived-" + member["member_id"]) / "tests/test_feature.py"
            test.write_text("def test_feature(): assert True\n")
        decision = synthesis_promotion.deliver_producer_winner(
            root,
            meta,
            {"ranking": [(member["member_id"], 10) for member in meta["members"]]},
            verify_fn=lambda *a, **k: pytest.fail(
                "modified frozen test reached winner verification"
            ),
        )
        assert decision["status"] == "no_winner"

    # Missing criteria, passing tests, collection failures, implementation edits, and dirty
    # worktrees must all fail closed BEFORE a comparison process can be spawned.
    def bad_derive(kind):
        def worker(agent, prompt, wt):
            derive(agent, prompt, wt)
            path = wt / "tests/test_feature.py"
            if kind == "passing":
                path.write_text("def test_feature(): assert True\n")
            elif kind == "collection":
                path.write_text("import missing_test_dependency_731\n")
            elif kind == "implementation":
                (wt / "feature.txt").write_text("fixed")
            elif kind == "dirty":
                (wt / "uncommitted").write_text("dirty")
            if kind != "dirty":
                git(wt, "add", "tests/test_feature.py", "feature.txt")
                git(wt, "commit", "--amend", "--no-edit")

        return worker

    for kind in ["passing", "collection", "implementation", "dirty"]:
        before = events.count("arm")

        def freeze_bad(*a, **kw):
            return original_freeze(*a, **kw, derive_fn=bad_derive(kind))

        monkeypatch.setattr(producer, "freeze_test", freeze_bad)
        expected_exc = producer.TestEnvironmentError if kind == "collection" else ValueError
        with pytest.raises(expected_exc):
            exp_abcd.prepare_arms(
                "a/b", str(spec), kind, arms, producer_metadata={"producer": "experiment_producer"}
            )
        assert events.count("arm") == before
        assert not (tmp_path / (kind + "-test-spec")).exists()
        assert not git(canon, "branch", "--list", exp_abcd.exp_branch(kind, "codex", "test-spec"))
    # The real launcher boundary also fails closed on agent failure/timeout and stops
    # the worker process group before returning. No actual agent CLI is executed.
    for failure in ["worker-failure", "worker-timeout"]:
        with monkeypatch.context() as launcher:
            killed, accounted = [], []
            launcher.setattr(exp_abcd.dispatcher, "AGENT_RUNTIME_DIR", tmp_path / "agent-runtime")

            class Worker:
                pid = 731123
                waits = 0

                def wait(self, timeout=None):
                    self.waits += 1
                    if failure == "worker-timeout" and self.waits == 1:
                        raise subprocess.TimeoutExpired(["stub-agent"], timeout)
                    return 1

            def popen(argv, **kwargs):
                assert argv[:2] == ["bash", "-lc"]
                assert kwargs["start_new_session"] is True
                env = kwargs["env"]
                assert "file:///dev/null/orch-no-push" in env.values()
                return Worker()

            launcher.setattr(
                producer,
                "subprocess",
                SimpleNamespace(
                    Popen=popen,
                    TimeoutExpired=subprocess.TimeoutExpired,
                    STDOUT=subprocess.STDOUT,
                    DEVNULL=subprocess.DEVNULL,
                ),
            )
            launcher.setattr(producer.os, "killpg", lambda *a: killed.append(a))
            launcher.setattr(exp_abcd.adapters, "build_command", lambda *a, **kw: ["stub-agent"])
            launcher.setattr(
                exp_abcd.adapters, "record_ledger", lambda *a, **kw: accounted.append(kw)
            )
            launcher.setattr(producer, "freeze_test", original_freeze)
            before = events.count("arm")
            with pytest.raises(producer.FrozenTestError):
                exp_abcd.prepare_arms(
                    "a/b",
                    str(spec),
                    failure,
                    arms,
                    producer_metadata={"producer": "experiment_producer"},
                )
            assert events.count("arm") == before
            assert not (tmp_path / (failure + "-test-spec")).exists()
            assert not git(
                canon, "branch", "--list", exp_abcd.exp_branch(failure, "codex", "test-spec")
            )
            assert bool(killed) == (failure == "worker-timeout")
            assert len(accounted) == 1
    spec.write_text("No test or acceptance criteria")
    monkeypatch.setattr(producer, "freeze_test", original_freeze)
    with pytest.raises(ValueError, match="no_named_test"):
        exp_abcd.prepare_arms(
            "a/b", str(spec), "no-test", arms, producer_metadata={"producer": "experiment_producer"}
        )


def test_producer_derive_failure_dedup_and_day_rollover(monkeypatch):
    cap, kwargs = plan_fixture(monkeypatch)
    now = 1800000000
    monkeypatch.setattr(producer.time, "time", lambda: now)
    item = {"target": "a/b#3", "body": "## Acceptance Criteria\n- [ ] Fixed"}
    assert producer.record_skip("derive_failed", target=item["target"])
    assert not producer.record_skip("derive_failed", target=item["target"])
    assert producer.build_plan([item], cap, **kwargs)["planned"] == []
    state = producer.read_state()
    assert state["derive_failed"] == 1 and not state.get("skips")
    import switch_review

    assert "derive_failed=1" in switch_review.experiment_producer_line()
    now += 86400
    assert producer.build_plan([item], cap, **kwargs)["planned"]
    assert producer.record_skip("derive_failed", target=item["target"])
    assert producer.read_state()["derive_failed"] == 2


def test_producer_red_runner_and_isolation(tmp_path, monkeypatch):
    import os
    import sys

    canon = tmp_path / "consumer"
    python = canon / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(sys.executable)
    assert producer._pytest_runner(canon) == [str(python), "-m", "pytest"]
    python.unlink()
    with pytest.raises(ValueError, match="selected consumer interpreter is unavailable"):
        producer._pytest_runner(canon)
    python.parent.rmdir()
    python.parent.parent.rmdir()
    (canon / "uv.lock").touch()
    assert producer._pytest_runner(canon) == ["uv", "run", "--project", str(canon), "pytest"]
    (canon / "uv.lock").unlink()
    assert producer._pytest_runner(canon)[0] == "/opt/anaconda3/bin/python3"
    for key in (
        "GH_TOKEN",
        "META_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "GIT_CONFIG_VALUE_9",
        "PYTHONPATH",
    ):
        monkeypatch.setenv(key, "secret")
    env = producer._red_environment("codex", tmp_path)
    assert all(env.get(k) != "secret" for k in os.environ)
    assert env["HOME"] == str(tmp_path)
    assert env["GIT_CONFIG_VALUE_0"] == "file:///dev/null/orch-no-push"
    sandbox = tmp_path / "sandbox-exec"
    sandbox.touch()
    monkeypatch.setattr(exp_abcd.adapters, "SANDBOX_EXEC", str(sandbox))
    argv = producer._red_sandbox(["pytest", "tests/test_x.py"], canon, canon, tmp_path)
    assert argv[:2] == [str(sandbox), "-p"]
    assert "(deny network*)" in argv[2] and "(deny file-write*)" in argv[2]
    assert "(deny file-read*" in argv[2]
    _assert_red_seatbelt_allows_devnull(argv[2])
    assert argv[-2:] == ["pytest", "tests/test_x.py"]


def test_the_real_sandbox_runs_a_failing_test(tmp_path, monkeypatch):
    """RED proof must allow /dev/null; on macOS run pytest inside sandbox-exec."""
    import sys

    import adapters

    native_sandbox = adapters.SANDBOX_EXEC
    sandbox_stub = tmp_path / "sandbox-exec"
    sandbox_stub.touch()
    monkeypatch.setattr(exp_abcd.adapters, "SANDBOX_EXEC", str(sandbox_stub))

    canon = tmp_path / "canon"
    wt = tmp_path / "wt"
    wt.mkdir(parents=True)
    canon.mkdir()
    _write_failing_red_test(wt)
    pytest_cmd = _red_proof_pytest_command()
    argv = producer._red_sandbox(pytest_cmd, wt, canon, tmp_path)
    _assert_red_seatbelt_allows_devnull(argv[2])

    if sys.platform != "darwin":
        pytest.skip(
            "real sandbox-exec RED proof runs only on macOS (Linux CI checks the profile only)"
        )
    assert Path(native_sandbox).is_file(), f"sandbox-exec missing at {native_sandbox!r} on macOS"

    monkeypatch.setattr(exp_abcd.adapters, "SANDBOX_EXEC", native_sandbox)
    argv = producer._red_sandbox(pytest_cmd, wt, canon, tmp_path)
    env = producer._red_environment("codex", tmp_path)
    result = subprocess.run(argv, cwd=wt, env=env, capture_output=True, text=True, timeout=120)
    combined = result.stdout + result.stderr
    assert result.returncode == 1, combined
    assert "PermissionError" not in combined
    assert "1 failed" in combined or "AssertionError" in combined


def test_the_red_proof_runs_in_a_worktree_under_home(tmp_path, monkeypatch):
    """The real worktrees lie under HOME, which the sandbox hides. pytest still asks for the folders above."""
    import adapters

    home = tmp_path.resolve() / "home"
    wt = home / "worktrees/exp/wt"
    wt.mkdir(parents=True)
    (home / "secret").write_text("secret")
    _write_failing_red_test(wt)
    monkeypatch.setenv("HOME", str(home))
    real_sandbox = Path(adapters.SANDBOX_EXEC).is_file()
    if not real_sandbox:  # Linux: only the profile can be checked
        stub = tmp_path / "sandbox-exec"
        stub.touch()
        monkeypatch.setattr(exp_abcd.adapters, "SANDBOX_EXEC", str(stub))
    root = tmp_path / "root"
    root.mkdir()
    argv = producer._red_sandbox(_red_proof_pytest_command(), wt, wt, root)
    for parent in (wt.parent, wt.parents[1], home):
        assert f'(allow file-read-metadata (literal "{parent}"))' in argv[2]
        assert f'(allow file-read* (literal "{parent}"))' not in argv[2]
    if not real_sandbox:
        return
    result = subprocess.run(
        argv,
        cwd=wt,
        env=producer._red_environment("codex", root),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 1 and "1 failed" in result.stdout, result.stdout + result.stderr
    for command in (["/bin/cat", str(home / "secret")], ["/bin/ls", str(home)]):
        refused = subprocess.run([*argv[:3], *command], capture_output=True, text=True, timeout=30)
        assert refused.returncode and "secret" not in refused.stdout, command


def test_the_sandbox_can_start_a_linked_interpreter_under_home(tmp_path, monkeypatch):
    """A consumer's .venv links to a uv interpreter under HOME, whose folder is a link as well."""
    home = tmp_path / "home"
    real = home / "uv/cpython-3.14.3/bin/python3.14"
    real.parent.mkdir(parents=True)
    real.touch()
    library = real.parents[1] / "lib"
    (library / "python3.14").mkdir(parents=True)
    (library / "libpython3.14.dylib").touch()
    alias = home / "uv/cpython-3.14"
    alias.symlink_to(real.parents[1])
    canon = home / "repo"
    python = canon / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.symlink_to(alias / "bin/python3.14")
    stub = tmp_path / "sandbox-exec"
    stub.touch()
    monkeypatch.setattr(exp_abcd.adapters, "SANDBOX_EXEC", str(stub))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(producer.Path, "home", classmethod(lambda cls: home))
    profile = producer._red_sandbox([str(python), "-m", "pytest"], canon, canon, tmp_path)[2]
    for link in (python, alias):
        assert f'(allow file-read* (literal "{link}"))' in profile
    prefix = real.parents[1]
    for path in (real, real.parent, prefix):
        assert f'(allow file-read* (literal "{path}"))' in profile
    for path in (library / "python3.14", library / "libpython3.14.dylib"):
        assert f'(allow file-read* (subpath "{path}"))' in profile
    # #2313/#2316: globbed lib allows open the whole tree (~experiment_producer.py:1229-1230).
    assert f'(allow file-read* (subpath "{prefix / "lib"}"))' not in profile
    assert f'(subpath "{library}")' not in profile
    assert f'(subpath "{prefix}")' not in profile
    assert f'(subpath "{home / "uv"}")' not in profile
    assert 'file-write* (subpath "' + str(real.parents[1]) not in profile


def test_a_runner_in_a_broad_home_folder_does_not_open_that_folder(tmp_path):
    """~/.local/bin/python: Python's own files may be read, other programs' data under ~/.local may not."""
    import adapters

    real_sandbox = Path(adapters.SANDBOX_EXEC).is_file()
    home = tmp_path / "home"
    program = home / ".local/bin/python3"
    for path, text in (
        (program, '#!/bin/sh\ncat "$1"\n'),
        (home / ".local/lib/python3/os.py", "library"),
        (home / ".local/share/tool/credentials", "secret"),
        (home / ".local/lib/tool/credentials", "secret"),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    program.chmod(0o755)
    canon = tmp_path / "repo"
    canon.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("HOME", str(home))
        patch.setattr(producer.Path, "home", classmethod(lambda cls: home))
        if not real_sandbox:
            stub = tmp_path / "sandbox-exec"
            stub.touch()
            patch.setattr(exp_abcd.adapters, "SANDBOX_EXEC", str(stub))
        argv = producer._red_sandbox([str(program)], canon, canon, canon)
    for folder in (home / ".local", home / ".local/lib"):
        assert f'(subpath "{folder}")' not in argv[2]
    # #2313/#2316: no broad read allow for all of ~/.local (~experiment_producer.py:1229-1230).
    assert f'(allow file-read* (subpath "{home / ".local"}"))' not in argv[2]

    def read(path):
        return subprocess.run([*argv, str(path)], capture_output=True, text=True, timeout=30).stdout

    if real_sandbox:  # macOS: ask the sandbox itself
        assert read(home / ".local/lib/python3/os.py") == "library"
        assert read(home / ".local/share/tool/credentials") == ""
        assert read(home / ".local/lib/tool/credentials") == ""


def test_red_sandbox_dev_null_deliberate_break_and_restore(tmp_path, monkeypatch):
    """Deliberate-break receipt (#2171): omit the /dev/null seatbelt allow and the RED profile guard fails."""
    import exp_abcd

    sandbox = tmp_path / "sandbox-exec"
    sandbox.touch()
    monkeypatch.setattr(exp_abcd.adapters, "SANDBOX_EXEC", str(sandbox))
    canon = tmp_path / "canon"
    wt = tmp_path / "wt"
    wt.mkdir(parents=True)
    canon.mkdir()
    quote = exp_abcd.adapters._seatbelt_quote
    devnull_allow = f"(allow file-read* file-write* (literal {quote('/dev/null')}))"

    def red_profile():
        argv = producer._red_sandbox(["pytest", "tests/test_red_proof.py"], wt, canon, tmp_path)
        return argv[2]

    assert devnull_allow in red_profile()

    real_red_sandbox = producer._red_sandbox

    def red_sandbox_without_devnull(argv, wt_path, canon_path, root):
        built = real_red_sandbox(argv, wt_path, canon_path, root)
        broken_profile = built[2].replace(devnull_allow, "")
        return [built[0], built[1], broken_profile, *built[3:]]

    monkeypatch.setattr(producer, "_red_sandbox", red_sandbox_without_devnull)
    broken = red_profile()
    assert devnull_allow not in broken
    # Profile guard shared with test_the_real_sandbox_runs_a_failing_test.
    with pytest.raises(AssertionError):
        _assert_red_seatbelt_allows_devnull(broken)

    monkeypatch.setattr(producer, "_red_sandbox", real_red_sandbox)
    assert devnull_allow in red_profile()


@pytest.mark.parametrize("written", [True, False])
def test_a_runner_crash_is_not_a_red_proof(tmp_path, monkeypatch, written):
    """A missing junit report is a crash, not 'did not fail by assertion'."""
    import exp_abcd

    canon = tmp_path / "repo"
    canon.mkdir()

    def git(wt, *args):
        return subprocess.run(
            ["git", "-C", str(wt), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git(canon, "init", "-b", "main")
    git(canon, "config", "user.email", "test@example.com")
    git(canon, "config", "user.name", "Test")
    (canon / "feature.txt").write_text("old")
    git(canon, "add", ".")
    git(canon, "commit", "-m", "base")
    base_sha = git(canon, "rev-parse", "HEAD")
    root = tmp_path / "exp-root"
    root.mkdir()
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda repo: canon)
    monkeypatch.setattr(
        exp_abcd,
        "exp_worktree",
        lambda repo, exp_id, agent, member: tmp_path / f"{exp_id}-{member}",
    )
    monkeypatch.setattr(producer, "_red_sandbox", lambda argv, *a: argv)
    monkeypatch.setattr(exp_abcd.feedback, "record_run", lambda *a, **kw: None)

    def derive(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_feature.py").write_text("def test_feature():\n    assert False\n")
        git(wt, "add", "tests/test_feature.py")
        git(wt, "commit", "-m", "failing test")
        (wt / "test-command.txt").write_text("pytest tests/test_feature.py")

    real_run = producer.subprocess.run
    long_stdout = "\n".join(f"line-{i}" for i in range(30)) if written else ""

    def crashing_red_run(argv, **kwargs):
        if any(isinstance(part, str) and part.startswith("--junitxml=") for part in argv):
            return producer.subprocess.CompletedProcess(argv, 134, long_stdout, "")
        return real_run(argv, **kwargs)

    monkeypatch.setattr(producer.subprocess, "run", crashing_red_run)

    spec = "## Acceptance Criteria\n- [ ] fixed\n"
    with pytest.raises(ValueError, match=r"test runner crashed \(exit 134\)") as excinfo:
        producer.freeze_test(
            "a/b",
            spec,
            "crash-exp",
            "codex",
            base_sha,
            root=root,
            derive_fn=derive,
        )
    assert "did not collect and fail by assertion" not in str(excinfo.value)
    red_log = (root / "test-spec-red.log").read_text()
    assert red_log == long_stdout
    crash_reason = str(excinfo.value)
    if written:
        assert "line-9" not in crash_reason
        assert "line-10" in crash_reason and "line-29" in crash_reason
    else:
        assert crash_reason.endswith("(no output)")

    spec_file = tmp_path / "crash-spec.md"
    spec_file.write_text(spec)
    git(canon, "update-ref", "refs/remotes/origin/main", base_sha)
    monkeypatch.setattr(exp_abcd.provision, "base_branch", lambda repo: "main")
    monkeypatch.setattr(exp_abcd, "exp_paths", lambda exp_id: tmp_path / f"edir-{exp_id}")
    arms = [{"arm_id": "codex", "agents": ["codex"], "strategy": "single"}]
    real_freeze = producer.freeze_test

    def freeze_with_derive(*args, derive_fn=None, **kwargs):
        return real_freeze(*args, derive_fn=derive_fn or derive, **kwargs)

    monkeypatch.setattr(producer, "freeze_test", freeze_with_derive)
    with pytest.raises(producer.FrozenTestError, match="test runner crashed") as excinfo:
        exp_abcd.prepare_arms(
            "a/b",
            str(spec_file),
            "crash-prepare",
            arms,
            producer_metadata={"producer": "experiment_producer"},
        )
    assert "did not collect and fail by assertion" not in str(excinfo.value)
    assert ("line-29" if written else "(no output)") in str(excinfo.value)


def test_generation_bump_starts_a_fresh_trial_once(tmp_path, monkeypatch, capsys):
    """T4: First trial is 'no verdict'. On first ACTIVE producer tick after deploy,
    archive old trial fields under previous_trials and start fresh trial with same
    parameters, clearing trial_verdict so producer defaults ON."""
    # Start with an old generation (1) and a terminal verdict
    producer.save_state(
        {
            "trial_generation": 1,
            "trial_start": 1000,
            "trial_end": "20260101",
            "trial_verdict": "fail",
            "trial_reason": "insufficient_merged_winners",
            "trial_metrics": {"winner_merged": 3},
            "trial_unknown": 0,
            "pending_since": "20260101",
            "resolves_on": "20260102",
            "last_verdict_check": "20260101",
            "launched_today": 2,
            "day": "20260101",
            "last_draw_ts": 1000,
            "cells_fresh": 5,
            "cells_total": 10,
            "skips": {"reason": 1},
        }
    )

    # Verify old state has generation 1 and fail verdict
    state = producer.read_state()
    assert state["trial_generation"] == 1
    assert state["trial_verdict"] == "fail"
    assert "previous_trials" not in state

    # First active tick should bump generation
    now = 2000
    trial_end, verdict = producer.trial_defaults(now=now, active=True)

    # Check that generation was bumped
    state = producer.read_state()
    assert state["trial_generation"] == 2
    assert state["trial_start"] == now
    assert "trial_verdict" not in state  # Cleared to default ON
    assert "previous_trials" in state
    assert len(state["previous_trials"]) == 1

    # Check archived trial
    archived = state["previous_trials"][0]
    assert archived["trial_verdict"] == "fail"
    assert archived["trial_reason"] == "insufficient_merged_winners"
    assert archived["trial_generation"] == 1

    # Verify message was printed
    captured = capsys.readouterr()
    assert "generation bump from 1 to 2" in captured.err

    # Second active tick should NOT bump again
    producer.trial_defaults(now=now + 100, active=True)
    state = producer.read_state()
    assert state["trial_generation"] == 2  # Still 2, not bumped again
    assert len(state["previous_trials"]) == 1  # No additional archives

    # Shadow call (active=False) should not bump
    producer.save_state({"trial_generation": 1})
    producer.trial_defaults(now=now, active=False)
    state = producer.read_state()
    assert state["trial_generation"] == 1  # Not bumped for shadow

    # Generation 2 calling again should not bump
    producer.save_state({"trial_generation": 2, "trial_end": "20260102", "trial_verdict": "pass"})
    producer.trial_defaults(now=now, active=True)
    state = producer.read_state()
    assert state["trial_generation"] == 2  # Still 2
    assert state["trial_verdict"] == "pass"  # Preserved existing verdict


def test_generation_bump_runs_when_old_verdict_is_fail(tmp_path, monkeypatch, capsys):
    """T5: Generation bump must run on every ACTIVE tick, regardless of ORCH_EXPERIMENT_PRODUCER.

    With state holding trial_verdict="fail" and producer env OFF, an active tick
    must still bump the generation and clear the verdict so orchestrate.sh computes ON.
    """
    monkeypatch.setenv("ORCH_EXPERIMENT_PRODUCER", "0")  # Producer switch OFF
    # Start with an old generation (1) and a terminal fail verdict
    producer.save_state(
        {
            "trial_generation": 1,
            "trial_start": 1000,
            "trial_end": "20260101",
            "trial_verdict": "fail",
        }
    )

    # Verify old state has generation 1 and fail verdict
    state = producer.read_state()
    assert state["trial_generation"] == 1
    assert state["trial_verdict"] == "fail"

    # Drive the real tick entry point with the producer switch OFF (dry_run=False is an active
    # tick). Stop it right after its trial step: everything later plans research launches, which
    # this test does not cover.
    import tick

    class _StopAfterTrialStep(Exception):
        pass

    def _stop(*_args, **_kwargs):
        raise _StopAfterTrialStep

    monkeypatch.setattr(tick.claims, "reap_stale", lambda *a, **k: None)
    monkeypatch.setattr(tick.claims, "active_claims", _stop)
    with pytest.raises(_StopAfterTrialStep):
        tick.research_tick([], {}, dry_run=False, env={"ORCH_EXPERIMENT_PRODUCER": "0"})

    # Check that generation was bumped and a fresh trial started
    state = producer.read_state()
    assert state["trial_generation"] == 2
    assert state["trial_start"] != 1000
    # Verdict must be cleared so orchestrate.sh defaults ON
    assert "trial_verdict" not in state
    # orchestrate.sh reads `--trial-defaults` and turns the producer ON for "pending" or "pass".
    assert producer.trial_defaults()[1] in {"pending", "pass"}

    # Evaluate orchestrate.sh's own default calculation, not a Python re-statement of it:
    # run the trial block between its anchors against this same producer state, with no
    # explicit ORCH_EXPERIMENT_PRODUCER so the shell default is what gets exported.
    import os

    from paths import MODULE_DIR, REPO_ROOT

    source = (REPO_ROOT / "orchestrate.sh").read_text()
    block = source[
        source.index("# ORCH-ANCHOR: experiment-producer-trial") : source.index(
            "# ORCH-ANCHOR: heartbeat-producers"
        )
    ]
    shell_env = {
        key: value
        for key, value in os.environ.items()
        if key not in {"ORCH_EXPERIMENT_PRODUCER", "ORCH_EXPERIMENT_TRIAL_END"}
    }
    shell_env["ORCH"] = str(MODULE_DIR)
    result = subprocess.run(
        ["/bin/bash", "-c", block + '\nprintf "%s" "$ORCH_EXPERIMENT_PRODUCER"'],
        env=shell_env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "1"

    # Verify message was printed
    captured = capsys.readouterr()
    assert "generation bump from 1 to 2" in captured.err


def test_projected_pacing_seats_field_arms_but_real_cutoffs_do_not(tmp_path, monkeypatch):
    """Owner 2026-11-11: a warn/shed that is only a PROJECTION may field an arm; a cutoff may not."""
    import capacity
    import research_scheduler

    cap, kwargs = plan_fixture(monkeypatch, shed=False)
    cap["agents"] = {
        # #668 pacing projection: shed from a 6h burn, with provider headroom left.
        "claude": {"state": "shed", "pacing": {"state": "shed", "used_fraction": 0.53}},
        # #668 pacing projection: warn.
        "codex": {"state": "warn", "pacing": {"state": "warn", "used_fraction": 0.8}},
        # Local soft budget with no usage API (gemini).
        "gemini": {"state": "warn", "policy": "weekly-soft-cap", "pacing": {}},
        # Real cutoff: an active cooldown marker, even with a projection-looking row.
        "cursor": {"state": "shed", "pacing": {"state": "shed"}},
        # Real cutoff: failed auth outranks a pacing dict.
        "vibe": {"state": "shed", "policy": "auth-failed", "pacing": {"state": "shed"}},
        # Non-ok with no projection behind it: fail closed.
        "muse": {"state": "warn"},
    }
    monkeypatch.setattr(capacity, "SHED_DIR", tmp_path)
    (tmp_path / "cursor").write_text(json.dumps({"expires_at": time.time() + 3600}))
    # Status-aware like the real spare_capacity: a seat still read as warn/shed has no spare.
    monkeypatch.setattr(
        research_scheduler,
        "spare_capacity",
        lambda state: {a: 2 if row["status"] == "ok" else 0 for a, row in state.items()},
    )

    arm = producer.arm_pacing(cap)
    assert {a for a, s in arm.items() if s == "ok"} == {"claude", "codex", "gemini"}, arm

    item = {"target": "a/b#9", "task_type": "implement", "body": "`pytest tests/test_x.py`"}
    plan = producer.build_plan([item], cap, **kwargs)
    job = plan["planned"][0]
    assert set(job["arms"]) <= {"claude", "codex", "gemini"}, job
    assert all(state == "ok" for state in job["pools"].values()), job["pools"]
    assert job["projected"] and set(job["projected"]) == set(job["arms"]), job
    cells = {c["agent"]: c["arm"] for c in plan["producer_cells"]}
    assert cells["cursor"] != "ok" and cells["vibe"] != "ok" and cells["muse"] != "ok", cells

    draw = producer.draw(0, -86400, 2, 0, random.Random(0), pools=job["pools"])
    assert draw["reason"] in {"draw", "no_draw"}, draw


def test_exempt_backup_fields_arms_while_other_backups_stay_out(monkeypatch):
    """EXPERIMENT_BACKUP_ARMS lets a listed backup seat field arms; any other backup stays out."""
    import router

    cap, kwargs = plan_fixture(monkeypatch, shed=False)
    cap["agents"] = {a: {"state": "ok"} for a in ("muse", "spare", "vibe")}
    monkeypatch.setattr(
        router,
        "ROUTE_TABLE",
        {"implement": {"agents": [{"agent": a} for a in ("muse", "spare", "vibe")]}},
    )
    monkeypatch.setattr(router, "BACKUP_AGENTS", {"spare", "muse"})
    monkeypatch.setattr(
        producer,
        "route_cells",
        lambda *a, **k: [
            {"agent": a, "task_type": "implement", "age_days": 25}
            for a in ("muse", "spare", "vibe")
        ],
    )
    item = {"target": "a/b#9", "task_type": "implement", "body": "`pytest tests/test_x.py`"}
    plan = producer.build_plan([item], cap, **kwargs)
    assert {c["agent"] for c in plan["producer_cells"]} == {"muse", "vibe"}, plan
    assert set(plan["planned"][0]["arms"]) == {"muse", "vibe"}, plan


def test_empty_feed_with_a_blocked_seat_reports_no_subject_not_pacing(monkeypatch):
    """2026-11-11: six ticks with eligible=0 were tallied as `pacing cursor=...` skips."""
    cap, kwargs = plan_fixture(monkeypatch, shed=True)  # claude: bare shed -> blocked
    plan = producer.build_plan([], cap, **kwargs)
    assert plan["skipped"][-1]["reason"] == "no_subject", plan["skipped"]

    # An admitted subject whose class has no route cell is also no_subject, not pacing.
    orphan = {"target": "a/b#4", "task_type": "testgen", "body": "`pytest tests/test_x.py`"}
    plan = producer.build_plan([orphan], cap, **kwargs)
    assert plan["skipped"][-1]["reason"] == "no_subject", plan["skipped"]

    # When pacing really empties the feed class, the skip still names pacing.
    for row in cap["agents"].values():
        row["state"] = "shed"
    item = {"target": "a/b#3", "task_type": "implement", "body": "`pytest tests/test_x.py`"}
    plan = producer.build_plan([item], cap, **kwargs)
    assert plan["skipped"][-1]["reason"].startswith("pacing "), plan["skipped"]


VIBE_402 = (
    "Error: API error from mistral (model: mistral-vibe-cli-latest): LLM backend error [mistral]\n"
    "  status: 402 Payment Required\n  reason: Payment Required\n"
    '  body_excerpt: {"object":"error","message":"Vibe budget exhausted.",'
    '"type":"billing_vibe_budget_exhausted","code":"2304","raw_status_code":402}\n'
)


def _judged(tmp_path, monkeypatch, *, shed=(), refuse=()):
    """One producer evaluation of the codex+claude fixture; returns (judges seated, incidents recorded)."""
    import capacity
    import rate_incidents

    root, meta, _ = fixture_experiment(tmp_path, monkeypatch)
    meta["launched_ts"] = time.time() - 10 * 3600
    (root / "meta.json").write_text(json.dumps(meta))
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path)
    for member in meta["members"]:
        (root / exp_abcd.exp_log_path(member["agent"], member["member_id"])).write_text("done")
    shed_dir = tmp_path / "capacity-shed"
    shed_dir.mkdir()
    for agent in shed:
        (shed_dir / agent).write_text(json.dumps({"expires_at": time.time() + 86400}))
    monkeypatch.setattr(capacity, "SHED_DIR", shed_dir)
    monkeypatch.setattr(
        exp_abcd.research_usage_guard,
        "assess_and_record_opportunity",
        lambda **kwargs: {"eligible": True, "opportunity_id": "test"},
    )
    monkeypatch.setattr(
        exp_abcd.research_usage_guard, "update_opportunity_outcome", lambda *a, **k: None
    )
    monkeypatch.setattr(exp_abcd.judge_reliability, "summarize", lambda: {"judges": {}})
    monkeypatch.setattr(exp_abcd, "assert_no_member_push", lambda *a: None)
    monkeypatch.setattr(exp_abcd, "_collected_candidate_diffs", lambda *a: {"member": "diff"})
    monkeypatch.setattr(
        exp_abcd.synthesis_promotion,
        "deliver_producer_winner",
        lambda *a, **k: {"status": "delegated_or_pr"},
    )
    incidents = []
    monkeypatch.setattr(rate_incidents, "record_incident", lambda **kw: incidents.append(kw) or {})
    seated = []

    def evaluate(repo, spec, exp_id, judges, **kwargs):
        seated.extend(judges)
        maps = {
            j: {chr(65 + i): m["member_id"] for i, m in enumerate(meta["members"])} for j in judges
        }
        (root / "eval-maps.json").write_text(json.dumps(maps))
        for j in judges:
            out = VIBE_402 if j in refuse else json.dumps({"scores": {"A": 9, "B": 7}})
            (root / f"eval-out-{j}.txt").write_text(out)
        return {"evaluators": judges}

    exp_abcd.followup(min_idle_s=0, collect_fn=lambda *a: {}, evaluate_fn=evaluate)
    return seated, incidents


def test_a_judge_capacity_has_cut_is_not_seated(tmp_path, monkeypatch):
    """#720: vibe answered 402 on 10 of 10 producer judge seats (11-15..11-24) while shed; skip it."""
    seated, _ = _judged(tmp_path, monkeypatch, shed=("vibe",))
    assert seated == ["cursor", "gemini"]


def test_a_judges_billing_refusal_is_recorded_so_capacity_sheds_it(tmp_path, monkeypatch):
    """A producer judge's 402 never reached the incident ledger, so vibe's 24 h shed lapsed and it was
    seated again. The refusal is now recorded like an offload's."""
    seated, incidents = _judged(tmp_path, monkeypatch, refuse=("vibe",))
    assert seated == ["cursor", "vibe"]
    assert [(i["agent"], i["category"], i["surface"]) for i in incidents] == [
        ("vibe", "quota", "exp_abcd.producer_judge")
    ]
    assert incidents[0]["extra"]["subcategory"] == "billing_exhausted"


def _init_uv_clone(tmp_path: Path, name: str, pyproject: str) -> tuple[Path, str]:
    canon = tmp_path / name
    canon.mkdir(parents=True)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(canon), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (canon / "feature.txt").write_text("old", encoding="utf-8")
    (canon / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (canon / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base_sha = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", base_sha)
    return canon, base_sha


def _write_fake_python(path: Path, *, has_pytest: bool) -> None:
    import sys

    path.parent.mkdir(parents=True, exist_ok=True)
    if has_pytest:
        script = f'#!/bin/sh\nexec "{sys.executable}" "$@"\n'
    else:
        script = (
            f'#!/bin/sh\nexec "{sys.executable}" -S -c '
            "\"raise ModuleNotFoundError('No module named \\'pytest\\'')\"\n"
        )
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)


def _write_fake_uv(bin_dir: Path, events_file: Path, *, fail_output: str | None = None) -> Path:
    import sys

    bin_dir.mkdir(parents=True, exist_ok=True)
    uv_bin = bin_dir / "uv"
    if fail_output is not None:
        script = (
            f"#!{sys.executable}\n"
            "import json, sys\n"
            f"with open({str(events_file)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'event': 'uv', 'argv': sys.argv[1:]}) + '\\n')\n"
            f"sys.stderr.write({fail_output!r})\n"
            "raise SystemExit(1)\n"
        )
    else:
        script = (
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            f"with open({str(events_file)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(json.dumps({'event': 'uv', 'argv': sys.argv[1:]}) + '\\n')\n"
            "args = sys.argv[1:]\n"
            "project = pathlib.Path(args[args.index('--project') + 1])\n"
            "py = project / '.venv' / 'bin' / 'python'\n"
            "py.parent.mkdir(parents=True, exist_ok=True)\n"
            f"py.write_text('#!/bin/sh\\nexec \"{sys.executable}\" \"$@\"\\n', encoding='utf-8')\n"
            "py.chmod(0o755)\n"
        )
    uv_bin.write_text(script, encoding="utf-8")
    uv_bin.chmod(0o755)
    return uv_bin


def test_the_sandbox_shows_only_the_names_of_the_parent_folders(tmp_path, monkeypatch):
    """#2316: each parent folder of wt and canon under HOME gets one literal file-read-metadata
    entry and no file-read* allow entry (no file contents, no directory listing)."""
    import re
    from collections import Counter

    import adapters

    quote = adapters._seatbelt_quote
    metadata_rule_re = re.compile(r'\(allow file-read-metadata \(literal "(?:\\.|[^"\\])*"\)\)')

    def metadata_literal(path: Path) -> str:
        return f"(allow file-read-metadata (literal {quote(str(path))}))"

    def metadata_rules(profile: str) -> list[str]:
        return metadata_rule_re.findall(profile)

    home = tmp_path.resolve() / "home"
    layout = home / "layout"
    canon = layout / "repos/group/clone"
    wt = layout / "work/trees/exp-wt"
    root = tmp_path / "exp-root"
    for directory in (canon, wt, root):
        directory.mkdir(parents=True)
    stub = tmp_path / "sandbox-exec"
    stub.touch()
    monkeypatch.setattr(exp_abcd.adapters, "SANDBOX_EXEC", str(stub))
    monkeypatch.setenv("HOME", str(home))

    profile = producer._red_sandbox(["pytest", "tests/test_x.py"], wt, canon, root)[2]
    expected_parents = [
        home,
        layout,
        layout / "repos",
        layout / "repos/group",
        layout / "work",
        layout / "work/trees",
    ]
    assert Counter(metadata_rules(profile)) == Counter(
        metadata_literal(parent) for parent in expected_parents
    )
    for parent in expected_parents:
        assert f'(allow file-read* (literal "{parent}"))' not in profile
        assert f'(allow file-read* (subpath "{parent}"))' not in profile
        assert f'(allow file-read* file-write* (subpath "{parent}"))' not in profile
        assert f'(allow file-read-metadata (subpath "{parent}"))' not in profile
        if parent != home:
            assert f'file-read* (literal "{parent}")' not in profile
            assert f'file-read* (subpath "{parent}")' not in profile

    assert f'(allow file-read-metadata (literal "{home.parent}"))' not in profile
    assert f'(allow file-read-metadata (literal "{canon}"))' not in profile
    assert f'(allow file-read-metadata (literal "{wt}"))' not in profile

    outside_canon = tmp_path / "outside/canon"
    outside_wt = tmp_path / "outside/wt"
    outside_canon.mkdir(parents=True)
    outside_wt.mkdir(parents=True)
    outside_profile = producer._red_sandbox(
        ["pytest", "tests/test_x.py"], outside_wt, outside_canon, root
    )[2]
    assert "file-read-metadata" not in outside_profile


@pytest.mark.parametrize(
    "case,extra,expect_uv",
    [
        ("missing_venv", "dev", True),
        ("venv_without_pytest", "test", True),
        ("venv_with_pytest", "dev", False),
    ],
)
def test_a_clone_without_pytest_is_prepared_before_the_sandbox(
    tmp_path, monkeypatch, case, extra, expect_uv
):
    """#2316: uv-locked clones lacking .venv or pytest run uv sync with the pytest extra outside
    the sandbox and with a timeout before _red_sandbox; clones that import pytest skip it."""
    pyproject = (
        '[project]\nname = "demo"\nversion = "0.1.0"\n'
        f'[project.optional-dependencies]\napp = ["click"]\n{extra} = ["pytest>=8.0", "ruff"]\n'
    )
    canon, base_sha = _init_uv_clone(tmp_path, f"clone-{case}", pyproject)
    if case == "venv_without_pytest":
        _write_fake_python(canon / ".venv/bin/python", has_pytest=False)
    elif case == "venv_with_pytest":
        _write_fake_python(canon / ".venv/bin/python", has_pytest=True)

    events_file = tmp_path / f"events-{case}.jsonl"
    fake_bin = tmp_path / f"bin-{case}"
    _write_fake_uv(fake_bin, events_file)
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))

    root = tmp_path / f"exp-{case}"
    root.mkdir()
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda repo: canon)
    monkeypatch.setattr(
        exp_abcd,
        "exp_worktree",
        lambda repo, exp_id, agent, member: tmp_path / f"{exp_id}-{member}",
    )

    real_run = producer.subprocess.run
    uv_timeouts: list[object] = []

    def spy_run(argv, **kwargs):
        if argv and Path(str(argv[0])).name == "uv" and len(argv) > 1 and argv[1] == "sync":
            uv_timeouts.append(kwargs.get("timeout"))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(producer.subprocess, "run", spy_run)

    def record_sandbox(argv, wt, c, r):
        with events_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "sandbox", "argv": argv}) + "\n")
        return argv

    monkeypatch.setattr(producer, "_red_sandbox", record_sandbox)

    def derive(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_feature.py").write_text(
            "def test_feature():\n    assert False\n", encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(wt), "add", "tests/test_feature.py"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-m", "failing test"], check=True)
        (wt / "test-command.txt").write_text("pytest tests/test_feature.py", encoding="utf-8")

    receipt = producer.freeze_test(
        "stranske/Demo",
        "## Acceptance Criteria\n- [ ] feature works\n",
        f"prep-{case}",
        "codex",
        base_sha,
        root=root,
        derive_fn=derive,
    )
    events = [
        json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line
    ]
    uv_events = [e for e in events if e["event"] == "uv"]
    sandbox_events = [e for e in events if e["event"] == "sandbox"]
    assert len(sandbox_events) == 1
    assert receipt["test_runner"] == [str(canon / ".venv/bin/python"), "-m", "pytest"]

    if expect_uv:
        assert len(uv_events) == 1
        assert uv_events[0]["argv"] == [
            "sync",
            "--frozen",
            "--project",
            str(canon),
            "--extra",
            extra,
        ]
        assert [e["event"] for e in events] == ["uv", "sandbox"]
        assert len(uv_timeouts) == 1 and isinstance(uv_timeouts[0], (int, float))
        assert uv_timeouts[0] > 0
    else:
        assert uv_events == []
        assert [e["event"] for e in events] == ["sandbox"]
        assert uv_timeouts == []


def test_uv_locked_clone_without_pytest_extra_skips_preparation(tmp_path, monkeypatch):
    """#2316: uv.lock without a pytest optional-dep/group skips prep; runner path classifies startup."""
    pyproject = (
        '[project]\nname = "demo"\nversion = "0.1.0"\n'
        '[project.optional-dependencies]\napp = ["click"]\n'
    )
    canon, base_sha = _init_uv_clone(tmp_path, "clone-no-pytest-extra", pyproject)
    _write_fake_python(canon / ".venv/bin/python", has_pytest=False)
    events_file = tmp_path / "events-no-extra.jsonl"
    fake_bin = tmp_path / "bin-no-extra"
    _write_fake_uv(fake_bin, events_file, fail_output="uv must not run\n")
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))

    root = tmp_path / "exp-no-extra"
    root.mkdir()
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda repo: canon)
    monkeypatch.setattr(
        exp_abcd,
        "exp_worktree",
        lambda repo, exp_id, agent, member: tmp_path / f"{exp_id}-{member}",
    )

    def record_sandbox(argv, wt, c, r):
        with events_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "sandbox", "argv": argv}) + "\n")
        return argv

    monkeypatch.setattr(producer, "_red_sandbox", record_sandbox)

    def derive(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_feature.py").write_text(
            "def test_feature():\n    assert False\n", encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(wt), "add", "tests/test_feature.py"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-m", "failing test"], check=True)
        (wt / "test-command.txt").write_text("pytest tests/test_feature.py", encoding="utf-8")

    with pytest.raises(ValueError, match="test runner crashed"):
        producer.freeze_test(
            "stranske/Demo",
            "## Acceptance Criteria\n- [ ] feature works\n",
            "prep-no-extra",
            "codex",
            base_sha,
            root=root,
            derive_fn=derive,
        )
    events = [
        json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line
    ]
    assert [
        e for e in events if e.get("event") == "uv" and e.get("argv", [None])[0] == "sync"
    ] == []
    assert [e["event"] for e in events] == ["sandbox"]


def test_a_failed_preparation_has_its_own_reason(tmp_path, monkeypatch):
    """#2316: failed uv environment preparation raises TestEnvironmentError naming the repo and
    last line of output, propagates out of prepare_arms unwrapped, and is not stored as
    derive_failed by tick.research_tick."""
    import tick

    pyproject = (
        '[project]\nname = "paem"\nversion = "0.1.0"\n'
        '[project.optional-dependencies]\ndev = ["pytest>=8.0"]\n'
    )
    repo = "stranske/Portable-Alpha-Extension-Model"
    canon, base_sha = _init_uv_clone(tmp_path, "clone-fail", pyproject)
    events_file = tmp_path / "events-fail.jsonl"
    fake_bin = tmp_path / "bin-fail"
    _write_fake_uv(
        fake_bin,
        events_file,
        fail_output="Resolved 12 packages\nerror: Failed to download wheel\nCaused by: offline lockfile error\n\n",
    )
    monkeypatch.setenv("PATH", str(fake_bin) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda r: canon)
    monkeypatch.setattr(exp_abcd.provision, "base_branch", lambda r: "main")
    monkeypatch.setattr(
        exp_abcd,
        "exp_worktree",
        lambda r, exp_id, agent, member: tmp_path / f"{exp_id}-{member}",
    )
    monkeypatch.setattr(exp_abcd, "exp_paths", lambda exp_id: tmp_path / f"edir-{exp_id}")

    spec = "## Acceptance Criteria\n- [ ] fixed\n"
    root = tmp_path / "exp-fail"
    root.mkdir()
    with pytest.raises(producer.TestEnvironmentError) as excinfo:
        producer.freeze_test(
            repo,
            spec,
            "prep-fail",
            "codex",
            base_sha,
            root=root,
            derive_fn=lambda *a: pytest.fail("derivation should not run after env prep failure"),
        )
    assert not isinstance(excinfo.value, producer.FrozenTestError)
    assert not isinstance(excinfo.value, ValueError)
    msg = str(excinfo.value)
    assert repo in msg
    assert "Caused by: offline lockfile error" in msg
    assert "Resolved 12 packages" not in msg

    spec_file = tmp_path / "spec.md"
    spec_file.write_text(spec, encoding="utf-8")
    arms = [{"arm_id": "codex", "agents": ["codex"], "strategy": "single"}]
    with pytest.raises(producer.TestEnvironmentError) as prepare_exc:
        exp_abcd.prepare_arms(
            repo,
            str(spec_file),
            "prep-fail-arms",
            arms,
            producer_metadata={"producer": "experiment_producer"},
        )
    assert not isinstance(prepare_exc.value, producer.FrozenTestError)
    assert repo in str(prepare_exc.value)
    assert "Caused by: offline lockfile error" in str(prepare_exc.value)

    cap, kwargs = plan_fixture(monkeypatch, shed=False)
    item = {"target": f"{repo}#7", "task_type": "implement", "body": spec}
    monkeypatch.setattr(tick.claims, "reap_stale", lambda: None)
    monkeypatch.setattr(tick.claims, "active_claims", lambda: {})
    monkeypatch.setattr(tick.claims, "claim", lambda *a: True)
    monkeypatch.setattr(tick.claims, "release", lambda *a: None)
    monkeypatch.setattr(tick.capabilities, "production_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(tick.research_subjects, "assess_candidate", lambda **k: {"eligible": True})
    monkeypatch.setattr(tick.research_subjects, "record_subject", lambda *a, **k: None)
    monkeypatch.setattr(tick.research_subjects, "record_event", lambda *a, **k: None)
    monkeypatch.setattr(
        tick.research_subjects,
        "subject_identity",
        lambda *a, **k: {"subject_id": "s", "subject_family_id": "f"},
    )
    monkeypatch.setattr(producer, "issue_status", lambda *a, **k: {"stdout": ""})
    rng = random.Random(2)
    rng.random = lambda: 0

    tick_result = tick.research_tick(
        [item],
        cap,
        dry_run=False,
        learned=kwargs["learned"],
        rng=rng,
        issue_body_fn=lambda *a: spec,
        prepare_fn=exp_abcd.prepare_arms,
    )
    assert tick_result["active"] is False
    assert tick_result["planned"][0]["active_status"] == "failed"
    assert repo in tick_result["planned"][0]["error"]
    assert "Caused by: offline lockfile error" in tick_result["planned"][0]["error"]
    state = producer.read_state()
    assert state.get("derive_failed", 0) == 0
    assert f"{repo}#7" not in state.get("derive_failed_issues", [])

    # Timeout during uv sync also raises TestEnvironmentError naming the repository.
    real_run = producer.subprocess.run

    def timeout_uv(argv, **kw):
        if argv and Path(str(argv[0])).name == "uv" and len(argv) > 1 and argv[1] == "sync":
            raise subprocess.TimeoutExpired(argv, kw.get("timeout", 1), output="", stderr="stalled")
        return real_run(argv, **kw)

    monkeypatch.setattr(producer.subprocess, "run", timeout_uv)
    with pytest.raises(producer.TestEnvironmentError) as timeout_exc:
        producer.freeze_test(
            repo,
            spec,
            "prep-timeout",
            "codex",
            base_sha,
            root=root,
            derive_fn=lambda *a: pytest.fail("derivation should not run after env prep timeout"),
        )
    assert repo in str(timeout_exc.value)
    assert "stalled" in str(timeout_exc.value)


def _init_src_layout_repo(tmp_path: Path, name: str, *, with_src: bool = True) -> tuple[Path, str]:
    canon = tmp_path / name
    canon.mkdir(parents=True)

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(canon), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    git("init", "-b", "main")
    git("config", "user.email", "test@example.com")
    git("config", "user.name", "Test")
    (canon / "README.md").write_text("demo\n", encoding="utf-8")
    if with_src:
        pkg = canon / "src" / "demo_pkg"
        pkg.mkdir(parents=True)
        (pkg / "__init__.py").write_text('VALUE = "from-worktree"\n', encoding="utf-8")
    git("add", ".")
    git("commit", "-m", "base")
    base_sha = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", base_sha)
    return canon, base_sha


def test_the_fallback_interpreter_finds_a_package_under_src(tmp_path, monkeypatch):
    """#2394: in a src/-layout repo with no lock file, the fallback interpreter imports from
    the frozen worktree's src/ (never canon's src/) and reaches an assertion failure."""
    import sys

    canon, base_sha = _init_src_layout_repo(tmp_path, "src-demo", with_src=True)
    # Advance canon's src/ beyond base_sha so importing canon/src would pass instead of failing.
    (canon / "src" / "demo_pkg" / "__init__.py").write_text(
        'VALUE = "from-canon"\n', encoding="utf-8"
    )
    subprocess.run(["git", "-C", str(canon), "add", "src/demo_pkg/__init__.py"], check=True)
    subprocess.run(["git", "-C", str(canon), "commit", "-m", "canon moved"], check=True)
    assert not (canon / "uv.lock").exists()
    assert not (canon / ".venv").exists()

    monkeypatch.setattr(producer, "FALLBACK_PYTHON", sys.executable)
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda repo: canon)
    monkeypatch.setattr(
        exp_abcd,
        "exp_worktree",
        lambda repo, exp_id, agent, member: tmp_path / f"{exp_id}-{member}",
    )
    monkeypatch.setattr(producer, "_red_sandbox", lambda argv, *a: argv)

    seen_envs: list[dict[str, str]] = []
    real_run = producer.subprocess.run

    def spy_run(argv, **kwargs):
        if any(isinstance(part, str) and part.startswith("--junitxml=") for part in argv):
            seen_envs.append(dict(kwargs.get("env") or {}))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(producer.subprocess, "run", spy_run)

    def derive(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_demo.py").write_text(
            "import demo_pkg\n\n"
            "def test_demo():\n"
            '    assert demo_pkg.VALUE == "from-canon"\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(wt), "add", "tests/test_demo.py"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-m", "failing test"], check=True)
        (wt / "test-command.txt").write_text("pytest tests/test_demo.py", encoding="utf-8")

    root = tmp_path / "exp-src"
    root.mkdir()
    wt_expected = (tmp_path / "src-demo-exp-test-spec").resolve()
    receipt = producer.freeze_test(
        "stranske/Demo",
        "## Acceptance Criteria\n- [ ] demo_pkg.VALUE is updated\n",
        "src-demo-exp",
        "codex",
        base_sha,
        root=root,
        derive_fn=derive,
    )
    assert receipt["named_test"] == "pytest tests/test_demo.py"
    assert receipt["test_source"] == "derived"
    assert receipt["test_runner"] == [sys.executable, "-m", "pytest"]
    assert receipt["test_pythonpath"] == ["src"]
    assert "1 failed" in (root / "test-spec-red.log").read_text(encoding="utf-8")
    assert len(seen_envs) == 1
    assert seen_envs[0].get("PYTHONPATH") == str(wt_expected / "src")
    assert seen_envs[0].get("PYTHONPATH") != str((canon / "src").resolve())

    # When the frozen worktree has no src/ (even if canon has src/), PYTHONPATH is not set.
    no_src_canon, no_src_base = _init_src_layout_repo(tmp_path, "no-src-demo", with_src=False)
    (no_src_canon / "src" / "demo_pkg").mkdir(parents=True)
    (no_src_canon / "src" / "demo_pkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda repo: no_src_canon)
    seen_envs.clear()

    def derive_plain(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_plain.py").write_text(
            "def test_plain():\n    assert False\n", encoding="utf-8"
        )
        subprocess.run(["git", "-C", str(wt), "add", "tests/test_plain.py"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-m", "failing test"], check=True)
        (wt / "test-command.txt").write_text("pytest tests/test_plain.py", encoding="utf-8")

    no_src_root = tmp_path / "exp-no-src"
    no_src_root.mkdir()
    no_src_receipt = producer.freeze_test(
        "stranske/NoSrc",
        "## Acceptance Criteria\n- [ ] plain check fails\n",
        "no-src-exp",
        "codex",
        no_src_base,
        root=no_src_root,
        derive_fn=derive_plain,
    )
    assert "test_pythonpath" not in no_src_receipt
    assert len(seen_envs) == 1
    assert "PYTHONPATH" not in seen_envs[0]

    # Non-fallback runners (.venv / uv) do not add src/ to PYTHONPATH.
    assert (
        producer._fallback_src_path([str(canon / ".venv/bin/python"), "-m", "pytest"], canon)
        is None
    )
    assert (
        producer._fallback_src_path(["uv", "run", "--project", str(canon), "pytest"], canon) is None
    )


def test_a_missing_module_is_an_environment_failure(tmp_path, monkeypatch):
    """#2394: a missing module during RED collection/execution is classified as a
    TestEnvironmentError naming the module, not 'did not collect and fail by assertion'."""
    import sys

    import tick

    repo = "stranske/Travel-Plan-Permission"
    canon, base_sha = _init_src_layout_repo(tmp_path, "missing-mod-repo", with_src=False)
    monkeypatch.setattr(producer, "FALLBACK_PYTHON", sys.executable)
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda r: canon)
    monkeypatch.setattr(exp_abcd.provision, "base_branch", lambda r: "main")
    monkeypatch.setattr(
        exp_abcd,
        "exp_worktree",
        lambda r, exp_id, agent, member: tmp_path / f"{exp_id}-{member}",
    )
    monkeypatch.setattr(exp_abcd, "exp_paths", lambda exp_id: tmp_path / f"edir-{exp_id}")
    monkeypatch.setattr(producer, "_red_sandbox", lambda argv, *a: argv)

    def derive_missing(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_missing.py").write_text(
            "import travel_plan_permission\n\n"
            "def test_missing():\n"
            "    assert travel_plan_permission is not None\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(wt), "add", "tests/test_missing.py"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-m", "missing import test"], check=True)
        (wt / "test-command.txt").write_text("pytest tests/test_missing.py", encoding="utf-8")

    spec = "## Acceptance Criteria\n- [ ] package imports cleanly\n"
    root = tmp_path / "exp-missing"
    root.mkdir()
    with pytest.raises(producer.TestEnvironmentError) as excinfo:
        producer.freeze_test(
            repo,
            spec,
            "missing-mod-direct",
            "codex",
            base_sha,
            root=root,
            derive_fn=derive_missing,
        )
    assert not isinstance(excinfo.value, producer.FrozenTestError)
    assert not isinstance(excinfo.value, ValueError)
    msg = str(excinfo.value)
    assert "environment failure" in msg.lower()
    assert "travel_plan_permission" in msg
    assert "did not collect and fail by assertion" not in msg

    real_freeze = producer.freeze_test

    def freeze_with_derive(*args, derive_fn=None, **kwargs):
        return real_freeze(*args, derive_fn=derive_fn or derive_missing, **kwargs)

    monkeypatch.setattr(producer, "freeze_test", freeze_with_derive)

    spec_file = tmp_path / "spec.md"
    spec_file.write_text(spec, encoding="utf-8")
    arms = [{"arm_id": "codex", "agents": ["codex"], "strategy": "single"}]
    with pytest.raises(producer.TestEnvironmentError) as prepare_exc:
        exp_abcd.prepare_arms(
            repo,
            str(spec_file),
            "missing-mod-prepare",
            arms,
            producer_metadata={"producer": "experiment_producer"},
        )
    assert not isinstance(prepare_exc.value, producer.FrozenTestError)
    assert "environment failure" in str(prepare_exc.value).lower()
    assert "travel_plan_permission" in str(prepare_exc.value)
    assert "did not collect and fail by assertion" not in str(prepare_exc.value)

    # Through tick.research_tick, the stored rejection reason classifies it as an environment
    # failure naming the module and does not record derive_failed.
    cap, kwargs = plan_fixture(monkeypatch, shed=False)
    item = {"target": f"{repo}#1900", "task_type": "implement", "body": spec}
    recorded_events: list[dict] = []
    monkeypatch.setattr(tick.claims, "reap_stale", lambda: None)
    monkeypatch.setattr(tick.claims, "active_claims", lambda: {})
    monkeypatch.setattr(tick.claims, "claim", lambda *a: True)
    monkeypatch.setattr(tick.claims, "release", lambda *a: None)
    monkeypatch.setattr(tick.capabilities, "production_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(tick.research_subjects, "assess_candidate", lambda **k: {"eligible": True})
    monkeypatch.setattr(tick.research_subjects, "record_subject", lambda *a, **k: None)
    monkeypatch.setattr(
        tick.research_subjects,
        "record_event",
        lambda decision, **kw: recorded_events.append({"decision": decision, **kw}),
    )
    monkeypatch.setattr(
        tick.research_subjects,
        "subject_identity",
        lambda *a, **k: {"subject_id": "s", "subject_family_id": "f"},
    )
    monkeypatch.setattr(producer, "issue_status", lambda *a, **k: {"stdout": ""})
    rng = random.Random(2)
    rng.random = lambda: 0

    tick_result = tick.research_tick(
        [item],
        cap,
        dry_run=False,
        learned=kwargs["learned"],
        rng=rng,
        issue_body_fn=lambda *a: spec,
        prepare_fn=exp_abcd.prepare_arms,
    )
    assert tick_result["active"] is False
    assert tick_result["planned"][0]["active_status"] == "failed"
    stored_error = tick_result["planned"][0]["error"]
    assert "environment failure" in stored_error.lower()
    assert "travel_plan_permission" in stored_error
    assert "did not collect and fail by assertion" not in stored_error

    rejected = [ev for ev in recorded_events if ev["decision"] == "rejected"]
    assert len(rejected) == 1
    event_error = rejected[0]["metadata"]["error"]
    assert "environment failure" in event_error.lower()
    assert "travel_plan_permission" in event_error
    assert "did not collect and fail by assertion" not in event_error

    state = producer.read_state()
    assert state.get("derive_failed", 0) == 0
    assert f"{repo}#1900" not in state.get("derive_failed_issues", [])

    # A missing module raised inside a test body is also classified as an environment failure.
    def derive_runtime_missing(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_runtime_missing.py").write_text(
            "def test_runtime_missing():\n"
            "    import missing_runtime_dep\n"
            "    assert missing_runtime_dep is not None\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(wt), "add", "tests/test_runtime_missing.py"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-m", "runtime missing import"], check=True)
        (wt / "test-command.txt").write_text(
            "pytest tests/test_runtime_missing.py", encoding="utf-8"
        )

    runtime_root = tmp_path / "exp-runtime-missing"
    runtime_root.mkdir()
    with pytest.raises(producer.TestEnvironmentError) as runtime_exc:
        real_freeze(
            repo,
            spec,
            "missing-mod-runtime",
            "codex",
            base_sha,
            root=runtime_root,
            derive_fn=derive_runtime_missing,
        )
    assert "environment failure" in str(runtime_exc.value).lower()
    assert "missing_runtime_dep" in str(runtime_exc.value)
    assert "did not collect and fail by assertion" not in str(runtime_exc.value)

    # A missing module in one test must still raise TestEnvironmentError even when another test in
    # the same file fails by assertion.
    def derive_mixed_missing(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_mixed_missing.py").write_text(
            "def test_assert_failure():\n"
            "    assert False\n\n"
            "def test_missing_dep():\n"
            "    import missing_mixed_dep\n"
            "    assert missing_mixed_dep is not None\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(wt), "add", "tests/test_mixed_missing.py"], check=True)
        subprocess.run(
            ["git", "-C", str(wt), "commit", "-m", "mixed assertion and missing dep"], check=True
        )
        (wt / "test-command.txt").write_text("pytest tests/test_mixed_missing.py", encoding="utf-8")

    mixed_root = tmp_path / "exp-mixed-missing"
    mixed_root.mkdir()
    with pytest.raises(producer.TestEnvironmentError) as mixed_exc:
        real_freeze(
            repo,
            spec,
            "missing-mod-mixed",
            "codex",
            base_sha,
            root=mixed_root,
            derive_fn=derive_mixed_missing,
        )
    assert "environment failure" in str(mixed_exc.value).lower()
    assert "missing_mixed_dep" in str(mixed_exc.value)
    assert "did not collect and fail by assertion" not in str(mixed_exc.value)

    # An assertion-only failure whose assertion text mentions ModuleNotFoundError is still accepted.
    def derive_assertion_mentioning_missing(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_assertion_only.py").write_text(
            "def test_assertion_only():\n"
            '    output = "other error"\n'
            "    assert \"ModuleNotFoundError: No module named 'not_missing'\" in output\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(wt), "add", "tests/test_assertion_only.py"], check=True)
        subprocess.run(
            ["git", "-C", str(wt), "commit", "-m", "assertion mentioning missing mod"], check=True
        )
        (wt / "test-command.txt").write_text(
            "pytest tests/test_assertion_only.py", encoding="utf-8"
        )

    assertion_root = tmp_path / "exp-assertion-only"
    assertion_root.mkdir()
    receipt = real_freeze(
        repo,
        spec,
        "assertion-only-mention",
        "codex",
        base_sha,
        root=assertion_root,
        derive_fn=derive_assertion_mentioning_missing,
    )
    assert receipt["named_test"] == "pytest tests/test_assertion_only.py"
    assert receipt["test_source"] == "derived"


def test_missing_submodule_of_worktree_package_keeps_derive_failed(tmp_path, monkeypatch):
    """#2394 review: a missing submodule of an existing worktree package (e.g. demo_pkg.exporter
    not yet implemented on the base) is a bad derivation, not an environment failure, so it keeps
    derive_failed accounting and the same-day retry limit."""
    import sys

    import tick

    repo = "stranske/Demo"
    canon, base_sha = _init_src_layout_repo(tmp_path, "submod-repo", with_src=True)
    monkeypatch.setattr(producer, "FALLBACK_PYTHON", sys.executable)
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda r: canon)
    monkeypatch.setattr(exp_abcd.provision, "base_branch", lambda r: "main")
    monkeypatch.setattr(
        exp_abcd,
        "exp_worktree",
        lambda r, exp_id, agent, member: tmp_path / f"{exp_id}-{member}",
    )
    monkeypatch.setattr(exp_abcd, "exp_paths", lambda exp_id: tmp_path / f"edir-{exp_id}")
    monkeypatch.setattr(producer, "_red_sandbox", lambda argv, *a: argv)

    def derive_unimplemented_submodule(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_exporter.py").write_text(
            "from demo_pkg.exporter import to_csv\n\n"
            "def test_exporter():\n"
            '    assert to_csv([]) == "id\\n"\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(wt), "add", "tests/test_exporter.py"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-m", "import new submodule"], check=True)
        (wt / "test-command.txt").write_text("pytest tests/test_exporter.py", encoding="utf-8")

    spec = "## Acceptance Criteria\n- [ ] demo_pkg.exporter.to_csv returns a header row\n"
    root = tmp_path / "exp-submod"
    root.mkdir()
    with pytest.raises(ValueError, match="did not collect and fail by assertion") as excinfo:
        producer.freeze_test(
            repo,
            spec,
            "submod-direct",
            "codex",
            base_sha,
            root=root,
            derive_fn=derive_unimplemented_submodule,
        )
    assert not isinstance(excinfo.value, producer.TestEnvironmentError)

    # Through exp_abcd.prepare_arms and tick.research_tick, this is a FrozenTestError and records
    # derive_failed so build_plan blocks retrying the same issue on later ticks the same UTC day.
    real_freeze = producer.freeze_test

    def freeze_submod(*args, derive_fn=None, **kwargs):
        return real_freeze(*args, derive_fn=derive_fn or derive_unimplemented_submodule, **kwargs)

    monkeypatch.setattr(producer, "freeze_test", freeze_submod)

    cap, kwargs = plan_fixture(monkeypatch, shed=False)
    item = {"target": f"{repo}#1901", "task_type": "implement", "body": spec}
    monkeypatch.setattr(tick.claims, "reap_stale", lambda: None)
    monkeypatch.setattr(tick.claims, "active_claims", lambda: {})
    monkeypatch.setattr(tick.claims, "claim", lambda *a: True)
    monkeypatch.setattr(tick.claims, "release", lambda *a: None)
    monkeypatch.setattr(tick.capabilities, "production_heartbeat", lambda *a, **k: None)
    monkeypatch.setattr(tick.research_subjects, "assess_candidate", lambda **k: {"eligible": True})
    monkeypatch.setattr(tick.research_subjects, "record_subject", lambda *a, **k: None)
    monkeypatch.setattr(tick.research_subjects, "record_event", lambda *a, **k: None)
    monkeypatch.setattr(
        tick.research_subjects,
        "subject_identity",
        lambda *a, **k: {"subject_id": "s", "subject_family_id": "f"},
    )
    monkeypatch.setattr(producer, "issue_status", lambda *a, **k: {"stdout": ""})
    rng = random.Random(2)
    rng.random = lambda: 0

    tick_result = tick.research_tick(
        [item],
        cap,
        dry_run=False,
        learned=kwargs["learned"],
        rng=rng,
        issue_body_fn=lambda *a: spec,
        prepare_fn=exp_abcd.prepare_arms,
    )
    assert tick_result["active"] is False
    assert tick_result["planned"][0]["active_status"] == "failed"
    assert "did not collect and fail by assertion" in tick_result["planned"][0]["error"]

    state = producer.read_state()
    assert state.get("derive_failed") == 1
    assert f"{repo}#1901" in state.get("derive_failed_issues", [])
    assert producer.build_plan([item], cap, **kwargs)["planned"] == []

    # Contrast: a missing submodule of a package NOT in the worktree (e.g. an external namespace
    # package) or a submodule that DOES exist in the worktree stays an environment failure.
    assert not producer._is_missing_worktree_submodule("external_ns.sub", canon)
    (canon / "src" / "demo_pkg" / "existing.py").write_text("X = 1\n", encoding="utf-8")
    assert not producer._is_missing_worktree_submodule("demo_pkg.existing", canon)
    assert producer._is_missing_worktree_submodule("demo_pkg.exporter", canon)


def test_deliver_producer_winner_verifies_src_layout_arm_with_same_import_path(
    tmp_path, monkeypatch
):
    """#2394 review: a derived test proven with worktree src/ on PYTHONPATH must be judged by
    deliver_producer_winner -> local_verify.verify under each worktree's own src/ so a correct
    fix passes green, fails red against the base, and delivers a PR."""
    import sys

    import local_verify

    canon, base_sha = _init_src_layout_repo(tmp_path, "deliver-src-demo", with_src=True)
    (canon / ".gitignore").write_text(".pytest_cache/\n__pycache__/\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(canon), "add", ".gitignore"], check=True)
    subprocess.run(["git", "-C", str(canon), "commit", "-m", "add gitignore"], check=True)
    base_sha = subprocess.run(
        ["git", "-C", str(canon), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "-C", str(canon), "update-ref", "refs/remotes/origin/main", base_sha], check=True
    )
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(canon), "remote", "add", "origin", str(remote)], check=True)
    subprocess.run(["git", "-C", str(canon), "push", "-u", "origin", "main"], check=True)

    monkeypatch.setattr(producer, "FALLBACK_PYTHON", sys.executable)
    monkeypatch.setattr(exp_abcd.provision, "ensure_canonical", lambda repo: canon)
    monkeypatch.setattr(exp_abcd.provision, "base_branch", lambda repo: "main")
    monkeypatch.setattr(
        exp_abcd,
        "exp_worktree",
        lambda repo, exp_id, agent, member: tmp_path / f"{exp_id}-{member or agent}",
    )
    monkeypatch.setattr(producer, "_red_sandbox", lambda argv, *a: argv)
    monkeypatch.setattr(__import__("research_subjects"), "mark_lifecycle", lambda *a, **k: None)

    def derive(agent, prompt, wt):
        (wt / "tests").mkdir(parents=True, exist_ok=True)
        (wt / "tests/test_demo.py").write_text(
            "import demo_pkg\n\n" "def test_demo():\n" '    assert demo_pkg.VALUE == "fixed"\n',
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(wt), "add", "tests/test_demo.py"], check=True)
        subprocess.run(["git", "-C", str(wt), "commit", "-m", "failing test"], check=True)
        (wt / "test-command.txt").write_text("pytest tests/test_demo.py", encoding="utf-8")

    root = tmp_path / "exp-deliver-src"
    root.mkdir()
    spec = "## Acceptance Criteria\n- [ ] demo_pkg.VALUE equals fixed\n"
    (root / "spec.md").write_text(spec, encoding="utf-8")
    frozen = producer.freeze_test(
        "stranske/Demo",
        spec,
        root.name,
        "codex",
        base_sha,
        root=root,
        derive_fn=derive,
    )
    assert frozen["test_pythonpath"] == ["src"]

    # Seed an arm worktree from the frozen test commit and apply the fix in src/demo_pkg.
    arm_wt = tmp_path / f"{root.name}-codex-1"
    subprocess.run(
        [
            "git",
            "-C",
            str(canon),
            "worktree",
            "add",
            "-b",
            "arm-codex-1",
            str(arm_wt),
            frozen["test_commit"],
        ],
        check=True,
        capture_output=True,
    )
    (arm_wt / "src" / "demo_pkg" / "__init__.py").write_text('VALUE = "fixed"\n', encoding="utf-8")
    subprocess.run(["git", "-C", str(arm_wt), "add", "src/demo_pkg/__init__.py"], check=True)
    subprocess.run(["git", "-C", str(arm_wt), "commit", "-m", "fix demo_pkg"], check=True)

    # Without pythonpath, local_verify fails on green because demo_pkg is not importable.
    without_src = local_verify.verify(
        arm_wt,
        base_ref=base_sha,
        test_cmd=frozen["named_test"],
        test_paths=producer.named_test_paths(frozen["named_test"]),
    )
    assert without_src["ok"] is False
    assert "demo_pkg" in (
        (without_src.get("green") or {}).get("stdout_tail", "")
        + (without_src.get("green") or {}).get("stderr_tail", "")
    )

    # Through deliver_producer_winner with real local_verify.verify, the winning arm passes green,
    # fails red on the extracted base's src/, attributes the node cleanly, and opens the PR.
    meta = {
        "exp_id": root.name,
        "repo": "stranske/Demo",
        "subject": "stranske/Demo#42",
        "base": "main",
        "base_sha": base_sha,
        "launched_ts": 1000,
        "schema_version": 2,
        "arms": [{"arm_id": "codex", "agents": ["codex"], "strategy": "single"}],
        "members": [
            {"member_id": "codex-1", "arm_id": "codex", "agent": "codex", "role": "implement"}
        ],
        "spec_provenance": "issue_body",
        "spec_sha256": hashlib.sha256(spec.encode()).hexdigest(),
        **frozen,
    }
    (root / "meta.json").write_text(json.dumps(meta), encoding="utf-8")

    def fake_gh(argv):
        if argv[2:4] == ["-X", "POST"] and argv[4].endswith("/pulls"):
            return {
                "stdout": json.dumps(
                    {"html_url": "https://github.com/stranske/Demo/pull/99", "number": 99}
                )
            }
        if argv[2:4] in (["-X", "POST"], ["-X", "DELETE"]):
            return {"stdout": ""}
        if "issues/42" in argv[-1]:
            return {"stdout": json.dumps({"state": "open", "labels": []})}
        return {"stdout": json.dumps([])}

    decision = synthesis_promotion.deliver_producer_winner(
        root,
        meta,
        {"ranking": [("codex-1", 10)]},
        gh_fn=fake_gh,
    )
    assert decision["status"] == "delegated_or_pr", decision
    assert decision["pr_number"] == 99
    lv = decision["local_verify"]["codex-1"]
    assert lv["ok"] is True
    assert lv["verdict"] == "PASS"
    assert lv["node_verdict"] == "PASS"
    assert lv["hollow_nodes"] == []

    # Escaping or symlinked pythonpath entries are ignored by local_verify.
    outside = tmp_path / "outside"
    outside.mkdir()
    link = arm_wt / "src_link"
    link.symlink_to(outside)
    assert local_verify._resolve_pythonpath_entries(
        arm_wt, ["../outside", str(outside), "src_link", "src"]
    ) == [str((arm_wt / "src").resolve())]
