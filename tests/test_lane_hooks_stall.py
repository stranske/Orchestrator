"""closer:stall (2026-12-07): stall-watcher, redirect-policy, redirect-plan and
live-keepalive-supervisor at the closer's stalled-PR continuation, and the breaks fixed for them."""

from __future__ import annotations

import json

import capability_advisor
import keepalive_supervisor
import lane_hooks as lh
import redirect_plan
import redirect_policy

STALL_FOUR = ["live-keepalive-supervisor", "redirect-plan", "redirect-policy", "stall-watcher"]
KEEPALIVE = (
    '<!-- keepalive-state:v1 {"iteration": 5, "max_iterations": 12, "last_action": "stop", '
    '"last_reason": "no-progress", "failure": {"count": 1}, "consecutive_zero_activity_rounds": 3, '
    '"rounds_without_task_completion": 2, "gate_conclusion": "failure", "tasks": {"total": 4, '
    '"unchecked": 2}, "attempted_tasks": [{"task": "wire the reader into src/x.py"}]} -->'
)


def _ctx(**stall) -> dict:
    base = {"pr": "o/r#15", "attempt": 0, "agents": [], "next_agent": "cursor", "pr_labels": []}
    return {"target": "o/r#5", "paths": ["src/x.py"], "stall": {**base, **stall}}


def test_the_stall_hook_binds_the_four_with_preparers_a_caller_and_its_own_reader():
    assert sorted(lh.bound_hooks()["closer:stall"]) == STALL_FOUR
    assert set(STALL_FOUR) <= set(lh.PREPARERS) and set(STALL_FOUR) <= set(lh.LANE_FIT)
    assert capability_advisor.CONSULT_SITES["closer:stall"]["caller"].endswith("closer_core.py")
    assert lh.HOOK_OUTCOME_READERS["closer:stall"] is lh.stall_outcome
    out = lh.coverage(ledger={}, hooks=lh.bound_hooks(), own={})
    rows = {r["capability"]: r for r in out["rows"]}
    for cid in STALL_FOUR:  # wired: bound + invoker; arms arrive with the first stalled PR
        assert rows[cid]["stops_at"] == "no_arm_yet" and "closer:stall" in rows[cid]["hooks"]


def test_stall_outcome_counts_a_merged_stalled_pr_and_a_parked_one(tmp_path):
    log = tmp_path / "outcomes.jsonl"
    rows = [
        {"issue": "o/r#1", "disposition": "met", "ts": 200},
        {"issue": "o/r#2", "disposition": "followup", "ts": 200},
        {"issue": "o/r#3", "disposition": "parked", "ts": 200},
        {"issue": "o/r#4", "disposition": "obsolete", "ts": 200},
        {"issue": "o/r#6", "disposition": "parked", "ts": 50},  # before the stall: not this one
    ]
    log.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    read = lh.stall_outcome(log)
    assert [read(f"o/r#{n}", 100) for n in (1, 2, 3, 4, 5, 6)] == [
        True,
        True,
        False,
        None,
        None,
        None,
    ]


def test_the_lane_stall_fact_meets_the_stalled_worker_precondition():
    """The closer adds `agent:auto`, none of STALL_LABELS, so without its own stall fact both
    redirect capabilities were auto-declined at the one decision point that exists for them."""
    probe = capability_advisor._probe_stalled_worker
    assert probe({"labels": ["agent:auto"]})[0] is False
    ok, why = probe({"labels": ["agent:auto"], "lane_stall": "head unchanged 1 h"})
    assert ok is True and "head unchanged" in why
    assert "lane_stall" in capability_advisor.PR_CONTEXT_FIELDS
    merged = capability_advisor._merge_pr_facts_from_context(
        {"lane_stall": "x"}, {"labels": []}, "t", pr=15
    )
    assert merged["lane_stall"] == "x"


def test_every_stall_preparer_is_none_without_a_stall_context():
    for cid in STALL_FOUR:
        assert lh.PREPARERS[cid]({"target": "o/r#5", "issue_body": "x"}) is None, cid


def test_stall_watcher_reads_the_last_local_attempt_and_only_then(tmp_path):
    log = tmp_path / "attempt.log"
    log.write_text("working\nHTTP 401 Unauthorized: invalid api key\n")
    text = lh.stall_watch_block(_ctx(log=str(log), attempt=1, agents=["vibe"]))
    assert "(stall-watcher)" in text and "vibe" in text and "auth:" in text, text
    assert "401 Unauthorized" in text
    assert lh.stall_watch_block(_ctx()) is None  # first continuation: no local attempt yet
    assert lh.stall_watch_block(_ctx(log=str(tmp_path / "gone.log"), attempt=1)) is None


def test_stall_report_falls_back_when_the_local_log_path_is_missing(tmp_path):
    """#1617: a stale stall['log'] pointer must not poison policy/plan with state=missing."""
    missing = tmp_path / "rotated-away.log"
    with_keepalive = _ctx(
        log=str(missing),
        attempt=2,
        agents=["vibe", "codex"],
        keepalive_comment=KEEPALIVE,
        pr_labels=["agents:keepalive"],
    )
    report, history = lh.stall_report(with_keepalive)
    assert report["source"] == "keepalive-state" and report["state"] != "missing"
    assert len(history) == 2
    policy = lh.stall_recovery_note(with_keepalive)
    assert policy and "classification errors" not in policy
    assert (
        "Decision: decompose" in policy
    )  # attempt history + keepalive escalation, not inspect (low)
    plan = lh.stall_recovery_note(with_keepalive)
    assert plan and "prior log lines below" not in plan

    closer_only = _ctx(log=str(missing), attempt=2, agents=["vibe", "codex"])
    report2, _ = lh.stall_report(closer_only)
    assert report2["source"] == "closer" and report2["state"] == "stalled"
    assert "Decision: decompose" in lh.stall_recovery_note(closer_only)


def test_inspect_plan_omits_prior_log_phrase_when_the_log_path_is_absent(tmp_path):
    """#1617: attempt=1 with a stale log pointer must not promise log lines that were cleared."""
    plan = lh.stall_recovery_note(_ctx(log=str(tmp_path / "gone.log"), attempt=1, agents=["vibe"]))
    assert plan and "failing checks" in plan
    assert "prior log lines below" not in plan
    assert "classification errors" not in plan


def test_stall_report_falls_back_when_classify_lane_returns_missing(tmp_path, monkeypatch):
    """#1617: classify_lane may return state=missing while the log file still exists; discard it."""
    log = tmp_path / "attempt.log"
    log.write_text("")

    def fake_classify_lane(**_kwargs):
        return {
            "state": "missing",
            "recommended_action": "inspect",
            "signals": {},
            "hints": [],
            "drift": {"severity": "none", "findings": []},
            "errors": ["classification failed"],
        }

    import watch

    monkeypatch.setattr(watch, "classify_lane", fake_classify_lane)
    with_keepalive = _ctx(
        log=str(log),
        attempt=2,
        agents=["vibe", "codex"],
        keepalive_comment=KEEPALIVE,
        pr_labels=["agents:keepalive"],
    )
    report, history = lh.stall_report(with_keepalive)
    assert report["source"] == "keepalive-state" and report["state"] != "missing"
    assert len(history) == 2
    policy = lh.stall_recovery_note(with_keepalive)
    assert policy and "classification errors" not in policy
    assert "Decision: decompose" in policy
    assert lh.stall_watch_block(with_keepalive) is None


def test_redirect_policy_decides_from_the_closers_history(tmp_path):
    log = tmp_path / "attempt.log"
    log.write_text("429 Too Many Requests\n")
    text = lh.stall_recovery_note(_ctx(log=str(log), attempt=1, agents=["vibe"]))
    assert "Decision: redirect" in text and "rate_limit" in text, text
    quiet = tmp_path / "quiet.log"
    quiet.write_text("thinking\n")
    twice = lh.stall_recovery_note(_ctx(log=str(quiet), attempt=2, agents=["vibe", "codex"]))
    assert "Decision: decompose" in twice and "stalled 2 times" in twice, twice
    assert "Decision: inspect" in lh.stall_recovery_note(_ctx())  # the closer's decision alone


def test_the_recovery_note_is_one_text_for_both_capabilities(tmp_path):
    log = tmp_path / "attempt.log"
    log.write_text("429 Too Many Requests\n")
    text = lh.stall_recovery_note(_ctx(log=str(log), attempt=1, agents=["vibe"]))
    assert text.startswith("## Recovery note for this stalled PR") and "Decision: redirect" in text
    prepare = lh.hook_preparers("closer:stall")
    assert prepare["redirect-policy"] is prepare["redirect-plan"] is lh.stall_recovery_note
    assert "429" not in text  # the log lines are stall-watcher's block, not repeated here
    inspect = lh.stall_recovery_note(_ctx())  # inspect: a brief too, since the dispatch applies it
    assert "naming what blocked the previous attempt" in inspect, inspect
    # After two stalls the pair used to disagree: finish the tasks in turn, or split and hand back.
    twice = lh.stall_recovery_note(_ctx(attempt=2, agents=["vibe", "codex"]))
    assert "smallest remaining task" in twice and "2-3" not in twice, twice


def test_keepalive_supervisor_reads_the_prs_keepalive_state_after_the_closers_takeover():
    ctx = _ctx(keepalive_comment=KEEPALIVE, pr_labels=["agents:keepalive", "agent:auto"])
    text = lh.keepalive_supervisor_block(ctx)
    assert "(live-keepalive-supervisor)" in text and "Rounds: 5 of 12" in text, text
    assert "wire the reader into src/x.py" in text and "no-progress" in text
    # Its reading of keepalive's record (3 idle rounds, 2 without a task), not the takeover's verdict.
    assert "Supervisor's reading (churn)" in text and "recovery verdict" not in text, text
    # The keepalive report is what redirect-policy reads on a first continuation, too: keepalive's
    # own record (3 idle rounds, no failure past its threshold), not the closer's takeover.
    assert "Decision: inspect" in lh.stall_recovery_note(ctx)
    assert lh.keepalive_supervisor_block(_ctx(pr_labels=["agents:keepalive"])) is None
    no_label = _ctx(keepalive_comment=KEEPALIVE, pr_labels=["agent:auto"])
    assert lh.keepalive_supervisor_block(no_label) is None  # not keepalive's PR: ineligible


def test_at_decision_puts_the_invoke_arms_blocks_into_the_append(tmp_path):
    answer = {
        "experiment_id": "advice:t",
        "capabilities": [{"capability_id": c, "bound": True} for c in STALL_FOUR],
    }
    log = tmp_path / "attempt.log"
    log.write_text("429 Too Many Requests\n")
    ctx = _ctx(
        log=str(log),
        attempt=1,
        agents=["vibe"],
        keepalive_comment=KEEPALIVE,
        pr_labels=["agents:keepalive"],
    )
    got = lh.at_decision(
        "closer:stall",
        target="o/r#5",
        repository="o/r",
        text="t",
        context=ctx,
        advise=lambda *a, **k: answer,
        record=False,
        state={},
    )
    assert sorted(got["invoke"] + got["hold"]) == STALL_FOUR, got
    for cid in STALL_FOUR:
        recovery = cid.startswith("redirect-")
        mark = "## Recovery note" if recovery else f"({cid})"
        assert got["append"].count(mark) == (1 if cid in got["invoke"] else 0), (cid, got)


# ---- the breaks fixed so the four can produce a usable result (CLAUDE.md §6, 2026-10-04) ----


def test_an_escalated_report_gets_an_applyable_verdict_not_the_default_inspect():
    report = {"state": "escalated", "recommended_action": "inspect", "hints": []}
    decision = redirect_policy.decide(report)
    assert decision["action"] == "redirect" and "defaulted" not in decision["reason"]
    assert decision["action"] in redirect_plan.APPLY_ACTIONS
    assert redirect_policy.decide(report, [{"state": "stalled"}] * 2)["action"] == "decompose"


def test_an_escalated_keepalive_pr_reaches_a_redirect_proposal():
    signals = {
        "target": "o/r#7",
        "pr_state": "open",
        "labels": ["agents:keepalive", "needs-human"],
        "consecutive_no_progress": 3,
        "failure_count": 3,
        "failure_threshold": 3,
    }
    plan = keepalive_supervisor.plan_for_signals(signals)
    assert plan["report"]["policy_decision"]["action"] == "redirect", plan["shadow_decision"]
    assert plan["next_step"] == "review_redirectagent_proposal"


def test_the_plan_cli_without_a_worker_prints_the_blocked_plan_not_a_traceback(tmp_path, capsys):
    report = tmp_path / "r.json"
    report.write_text(
        json.dumps(
            {
                "target": "o/r#1",
                "state": "stalled",
                "policy_decision": {"action": "redirect", "reason": "auth"},
            }
        )
    )
    assert redirect_plan.main(["--report-json", str(report), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["action"] == "inspect" and out["blocked_action"] == "redirect", out
    assert "concrete next agent" in out["blocker"]


# ---- the supervisor's reading of why keepalive stopped (2026-12-10) ----
# In all 12 continuations that carried the block (2026-12-07..12-10) its verdict read "redirect: the
# lane's driver escalated (gave up)", decided by the closer's own takeover.


def _payload(**over) -> dict:
    base = {
        "iteration": 5,
        "max_iterations": 12,
        "last_action": "review",
        "last_reason": "progress-review-4",
        "tasks": {"total": 6, "unchecked": 3},
        "attempted_tasks": [{"task": "wire the reader into src/x.py"}],
    }
    return {**base, **over}


def _reading(payload: dict, labels=("agents:keepalive",)) -> dict:
    import keepalive_shadow

    signals = keepalive_shadow.normalize_signals("o/r#15", payload, pr_state="open", labels=labels)
    return keepalive_supervisor.stop_reading(signals, payload)


def test_the_reading_names_why_keepalive_stopped_one_cause_each():
    cases = {
        "never_ran": _payload(
            iteration=0, last_action="stop", last_reason="no-checklists", tasks={"total": 0}
        ),
        "external_action": _payload(
            attempted_tasks=[
                {"task": "Run `maint-68-sync-consumer-repos.yml` to regenerate the sync PR"},
                {"task": "Maint 68 promote at `844b30b1` (blocked for agents — sync-core)"},
            ],
            failure={"count": 5},
        ),
        "tasks_done": _payload(tasks={"total": 15, "unchecked": 0}),
        "gate_wait": _payload(last_action="wait", gate_conclusion="action_required"),
        "runs_failed": _payload(failure={"count": 4}, last_reason="agent-run-failed-repeat"),
        "churn": _payload(rounds_without_task_completion=2),
        "no_activity": _payload(consecutive_zero_activity_rounds=3),
        "budget_out": _payload(
            iteration=13, last_action="stop", last_reason="round-budget-exhausted"
        ),
        "no_cause": _payload(),
    }
    got = {key: _reading(p) for key, p in cases.items()}
    assert {k: v["reading"] for k, v in got.items()} == {k: k for k in cases}
    # keepalive's own "blocked for agents" task is the one quoted, not the first match
    assert "blocked for agents" in got["external_action"]["cause"]
    assert "cannot perform it" in got["external_action"]["directive"]
    assert (
        "15 tasks" in got["tasks_done"]["cause"] and "action_required" in got["gate_wait"]["cause"]
    )
    # A task that only mentions sync-core in code is not an outside action.
    code = _payload(attempted_tasks=[{"task": "fix sync-core's parser in sync_core.py"}])
    assert _reading(code)["reading"] == "no_cause"


def test_the_block_prints_the_reading_and_drops_keepalives_no_focus_placeholder():
    comment = (
        "<!-- keepalive-state:v1 "
        + json.dumps(
            _payload(
                attempted_tasks=[{"task": "no-focus"}, {"task": "wire the reader"}],
                tasks={"total": 15, "unchecked": 0},
            )
        )
        + " -->"
    )
    text = lh.keepalive_supervisor_block(
        _ctx(keepalive_comment=comment, pr_labels=["agents:keepalive"])
    )
    assert "Supervisor's reading (tasks_done)" in text, text
    assert "- wire the reader" in text and "no-focus" not in text, text


# ---- redirect-policy / redirect-plan on keepalive's own record (2026-12-10) ----
# Their keepalive-state branch passed the closer's takeover as escalation: 10 of 10 redirect-policy
# decisions there read "redirect: the lane's driver escalated" (2026-12-07..12-10).


def _comment(**over) -> str:
    return "<!-- keepalive-state:v1 " + json.dumps(_payload(**over)) + " -->"


def test_the_keepalive_branch_decides_from_keepalives_record_not_the_takeover():
    def decision(labels=("agents:keepalive",), attempt=0, **over):
        ctx = _ctx(keepalive_comment=_comment(**over), pr_labels=list(labels), attempt=attempt)
        text = lh.stall_recovery_note(ctx)
        return text.split("Decision: ", 1)[1].split(" ", 1)[0], text

    live, text = decision()  # keepalive's last round was live; the closer judged it stalled
    assert live == "inspect" and "escalated" not in text, text
    failed, text = decision(failure={"count": 4}, last_reason="agent-run-failed-repeat")
    assert failed == "redirect" and "fatal" in text, text
    # Only keepalive's own escalation still reads as escalated.
    own, text = decision(labels=("agents:keepalive", "agent:needs-attention"))
    assert own == "redirect" and "escalated" in text, text
    assert decision(attempt=2)[0] == "decompose"  # the closer's own history still counts
    churn, _ = decision(rounds_without_task_completion=3)
    assert churn == "inspect"
    plan = lh.stall_recovery_note(
        _ctx(keepalive_comment=_comment(), pr_labels=["agents:keepalive"])
    )
    assert "Decision: inspect" in plan, plan
    report, _ = lh.stall_report(_ctx(keepalive_comment=_comment(), pr_labels=["agents:keepalive"]))
    assert report["source"] == "keepalive-state" and report["keepalive_reading"] == "no_cause"
