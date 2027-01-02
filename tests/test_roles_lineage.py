from __future__ import annotations

from pathlib import Path

import pytest

import adapters
import dispatcher
import epic_lane
import feedback
import roles


@pytest.fixture()
def isolated_feedback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "feedback" / "roles.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    # Redirect lineage exercises worker selection without relying on local agent seats.
    monkeypatch.setattr(
        roles.router, "load_capacity", lambda: {"agents": {"codex": {"state": "ok"}}}
    )
    roles.reset_role_invocation_counts()
    return db


def _proposals() -> dict[str, dict]:
    triage_item = {"target": "owner/repo#1", "lane": "opener", "task_type": "implement"}
    return {
        "redirect": {
            "action": "redirect",
            "reason": "stale credential",
            "confidence": "high",
            "corrected_prompt": "Retry the bounded change, validate it, and report evidence.",
            "switch_agent": None,
        },
        "prompt": {
            "task_type": "implement",
            "summary": "Implement the bounded fix.",
            "scoped_prompt": (
                "Implement owner/repo#1 only. Meet the acceptance criteria, validate with pytest, "
                "then commit, push, and open or update the PR with evidence."
            ),
            "definition_of_done": ["The bounded behavior works"],
            "acceptance_criteria": ["Focused test passes"],
            "validation": ["pytest -q"],
            "expected_paths": ["src/example.py"],
            "out_of_scope": ["No unrelated refactor"],
            "risk_flags": ["Preserve compatibility"],
            "confidence": "high",
        },
        "decomposer": epic_lane._valid_plan(),
        "triage": {
            "summary": "One bounded item is ready.",
            "recommendations": [
                {
                    "target": triage_item["target"],
                    "action": "work_now",
                    "priority": 1,
                    "reason": "The item is bounded.",
                    "batch_id": None,
                }
            ],
            "batches": [],
            "global_risks": [],
            "confidence": "high",
        },
        "adjudicator": {
            "decision": "reject_blocker",
            "confidence": "high",
            "rationale": "Persisted runtime evidence contradicts the review claim.",
            "evidence_assessment": [
                {
                    "claim": "runtime evidence is missing",
                    "status": "contradicted",
                    "evidence_ref": "runtime-ac:1",
                    "reason": "The persisted check passed.",
                }
            ],
            "ground_truth_refs": ["runtime-ac:1"],
            "recommended_next_step": "Inspect runtime-ac:1 and the review note.",
            "evidence_gaps": [],
        },
    }


def _invoke(role_name: str) -> dict:
    proposal = _proposals()[role_name]
    common = {"backend": "codex", "dispatch": True, "proposal_json": proposal}
    if role_name == "redirect":
        return roles.run_redirect_agent(
            {"target": "owner/repo#1", "state": "stalled", "recommended_action": "inspect"},
            "Focused test passes",
            **common,
        )
    if role_name == "prompt":
        return roles.run_prompt_agent(
            target="owner/repo#1",
            goal="Implement the bounded fix",
            task_type="implement",
            **common,
        )
    if role_name == "decomposer":
        return roles.run_decomposer_agent(
            goal="Deliver the bounded epic", target="owner/repo#1", **common
        )
    if role_name == "triage":
        return roles.run_triage_agent(
            backlog_items=[{"target": "owner/repo#1", "lane": "opener", "task_type": "implement"}],
            **common,
        )
    return roles.run_adjudicator_agent(
        case={
            "case_type": "runtime_ac",
            "target": "owner/repo#1",
            "disputed_finding": "runtime evidence is missing",
            "ground_truth_evidence": [{"ref": "runtime-ac:1", "status": "PASS"}],
        },
        **common,
    )


@pytest.mark.parametrize("role_name", list(roles.ROLE_REGISTRY))
def test_each_role_valid_proposal_auto_mirrors_downstream_outcome(
    isolated_feedback: Path, role_name: str
) -> None:
    result = _invoke(role_name)
    assert result["proposal"] is not None and not result["errors"], result
    role_run_id = result["role_run_id"]
    assert role_run_id
    downstream = f"work:{role_name}"
    feedback.record_run(
        downstream,
        "owner/repo#1",
        "implement",
        "cursor",
        influenced_by_role_run_ids=[role_run_id],
    )
    feedback.record_outcome(
        downstream, adjudicated_verdict="PASS", merged=True, durability="durable"
    )
    with feedback._conn() as conn:
        mirrored = conn.execute(
            "SELECT adjudicated_verdict,durability FROM outcomes WHERE run_id=?",
            (role_run_id,),
        ).fetchone()
    assert mirrored == ("PASS", "durable")


def test_accepted_role_outcome_auto_links(
    isolated_feedback: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _invoke("prompt")
    role_run_id = result["role_run_id"]
    dispatch = {
        "run_id": "dispatch:accepted-proposal",
        "agent": "cursor",
        "mode": "composer",
        "target": "owner/repo#1",
        "lane": "opener",
        "task_type": "implement",
        "model": "cursor-auto",
        "cwd": str(tmp_path),
        "wrapped": "true",
        "influenced_by_role_run_ids": [role_run_id],
    }

    class FakeProcess:
        pid = 4242

    monkeypatch.setattr(dispatcher.subprocess, "Popen", lambda *args, **kwargs: FakeProcess())
    monkeypatch.setattr(dispatcher.claims, "update_metadata", lambda *args, **kwargs: True)
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(adapters, "HANDOFF", tmp_path)
    monkeypatch.setattr(adapters, "LEDGER", tmp_path / "ledger.ndjson")
    dispatcher._spawn(dispatch)
    feedback.record_outcome(
        dispatch["run_id"], adjudicated_verdict="PASS", merged=True, durability="durable"
    )
    with feedback._conn() as conn:
        mirrored = conn.execute(
            "SELECT adjudicated_verdict,durability FROM outcomes WHERE run_id=?",
            (role_run_id,),
        ).fetchone()
    assert mirrored == ("PASS", "durable"), "accepted role outcome was not mirrored"


@pytest.mark.parametrize(
    ("peer_verifier_verdict", "peer_merged"),
    [(None, None), ("PASS", None), (None, True)],
    ids=["no-verdict", "verifier-only", "merged-without-verdict"],
)
@pytest.mark.parametrize("pass_first", [True, False], ids=["pass-first", "peer-first"])
@pytest.mark.parametrize("link_after_outcome", [False, True], ids=["at-dispatch", "late-link"])
def test_pending_pass_survives_unadjudicated_acting_run(
    isolated_feedback: Path,
    peer_verifier_verdict: str | None,
    peer_merged: bool | None,
    pass_first: bool,
    link_after_outcome: bool,
) -> None:
    target = "owner/repo#2389"
    role_run_id = "role:triage"
    passed_run, pending_run = "work:1", "work:2"
    feedback.record_role_run(role_run_id, "triage", target, "codex")
    for run_id in (passed_run, pending_run):
        feedback.record_run(
            run_id,
            target,
            "implement",
            "cursor",
            influenced_by_role_run_ids=None if link_after_outcome else [role_run_id],
        )
    outcomes = (
        (passed_run, {"adjudicated_verdict": "PASS", "merged": True}),
        (pending_run, {"verifier_verdict": peer_verifier_verdict, "merged": peer_merged}),
    )
    # The peer has the larger run ID but no adjudicated verdict.
    for run_id, verdicts in outcomes if pass_first else reversed(outcomes):
        feedback.record_outcome(run_id, durability="pending", **verdicts)
        if link_after_outcome:
            assert feedback.join_role_to_outcome(role_run_id, run_id, accepted=True)["synced"]

    role_outcome_sql = (
        "SELECT verifier_verdict,adjudicated_verdict,merged,durability,failure_class,ci_status "
        "FROM outcomes WHERE run_id=?"
    )
    with feedback._conn() as conn:
        mirrored = conn.execute(role_outcome_sql, (role_run_id,)).fetchone()
    assert mirrored == (None, "PASS", 1, "pending", None, None)

    # Each CI update propagates again while the peer is still unadjudicated.
    for ci_status in ("success", "failure"):
        feedback.record_outcome(pending_run, ci_status=ci_status)
        with feedback._conn() as conn:
            mirrored = conn.execute(role_outcome_sql, (role_run_id,)).fetchone()
        assert mirrored == (None, "PASS", 1, "pending", None, None)

    role_task = "role:triage"
    prior = 0.5
    priors = {role_task: {"codex": prior}}
    for learner in (feedback.relearn, feedback.relearn_quality):
        version = learner(priors)
        (weight,) = feedback.current_weights(role_task, version)
        assert weight["n_obs"] == 1, (learner.__name__, weight)
        assert weight["posterior"] > prior, (learner.__name__, weight)

    # If the sweep cannot judge the PASS, the eligible peer takes over and clears it.
    feedback.record_outcome(
        passed_run, durability="unjudgeable", failure_class=feedback.UNJUDGEABLE_MERGE
    )
    with feedback._conn() as conn:
        mirrored = conn.execute(role_outcome_sql, (role_run_id,)).fetchone()
    assert mirrored == (peer_verifier_verdict, None, peer_merged, "pending", None, "failure")


def test_pending_pass_recovers_after_acting_failure_is_excluded(isolated_feedback: Path) -> None:
    target = "owner/repo#2389"
    role_run_id = "role:triage"
    failed_run, passed_run, pending_run = "work:1", "work:2", "work:3"
    feedback.record_role_run(role_run_id, "triage", target, "codex")
    for run_id in (failed_run, passed_run, pending_run):
        feedback.record_run(
            run_id, target, "implement", "cursor", influenced_by_role_run_ids=[role_run_id]
        )

    feedback.record_outcome(failed_run, adjudicated_verdict="FAIL", durability="pending")
    feedback.record_outcome(
        passed_run, adjudicated_verdict="PASS", merged=True, durability="pending"
    )
    feedback.record_outcome(pending_run, merged=True, ci_status="failure", durability="pending")
    role_outcome_sql = (
        "SELECT adjudicated_verdict,durability,failure_class FROM outcomes WHERE run_id=?"
    )
    with feedback._conn() as conn:
        assert conn.execute(role_outcome_sql, (role_run_id,)).fetchone() == (
            "FAIL",
            "pending",
            None,
        )

    feedback.record_outcome(
        failed_run, durability="unjudgeable", failure_class=feedback.UNJUDGEABLE_MERGE
    )
    with feedback._conn() as conn:
        assert conn.execute(role_outcome_sql, (role_run_id,)).fetchone() == (
            "PASS",
            "pending",
            None,
        )


def test_rejected_role_records_disagreement_without_copied_success(
    isolated_feedback: Path,
) -> None:
    invalid = _proposals()["prompt"]
    invalid = {**invalid, "validation": []}
    result = roles.run_prompt_agent(
        target="owner/repo#2",
        goal="vague",
        backend="codex",
        dispatch=True,
        proposal_json=invalid,
    )
    assert result["role_run_id"] and result["proposal"] is None and result["errors"]
    feedback.record_run("work:rejected-role", "owner/repo#2", "implement", "cursor")
    feedback.record_influence_edge(
        target_run_id="work:rejected-role",
        influence_type="role",
        influence_id=result["role_run_id"],
        source_run_id=result["role_run_id"],
        accepted=False,
        metadata={"status": "rejected", "disagreement": True},
    )
    feedback.record_role_selector_event(
        "prompt",
        "invoked",
        reason="underspecified",
        target="owner/repo#2",
        matched=True,
        invoked=True,
        accepted=False,
        disagreement=True,
        role_run_id=result["role_run_id"],
    )
    feedback.record_outcome(
        "work:rejected-role", adjudicated_verdict="PASS", merged=True, durability="durable"
    )
    with feedback._conn() as conn:
        edge = conn.execute(
            "SELECT accepted,counterfactual,outcome_verdict FROM influence_edges "
            "WHERE target_run_id='work:rejected-role'"
        ).fetchone()
        copied = conn.execute(
            "SELECT 1 FROM outcomes WHERE run_id=?", (result["role_run_id"],)
        ).fetchone()
    assert edge == (0, 1, None)
    assert copied is None
    metrics = feedback.role_activation_metrics()
    assert metrics["roles"]["prompt"]["rejected"] >= 1
    assert metrics["roles"]["prompt"]["disagreement"] >= 1


def test_selector_distinguishes_no_match_from_gate_capacity_and_cap(
    isolated_feedback: Path,
) -> None:
    no_match = roles.select_role_activation(
        "triage",
        matched=False,
        gate_enabled=True,
        capacity_available=True,
        reason="empty_backlog",
    )
    gate = roles.select_role_activation(
        "prompt",
        matched=True,
        gate_enabled=False,
        capacity_available=True,
        reason="underspecified",
    )
    capacity = roles.select_role_activation(
        "decomposer",
        matched=True,
        gate_enabled=True,
        capacity_available=False,
        reason="epic_lane",
    )
    invoked = roles.select_role_activation(
        "adjudicator",
        matched=True,
        gate_enabled=True,
        capacity_available=True,
        reason="persisted_evidence_disagreement",
        max_invocations=1,
    )
    capped = roles.select_role_activation(
        "adjudicator",
        matched=True,
        gate_enabled=True,
        capacity_available=True,
        reason="persisted_evidence_disagreement",
        max_invocations=1,
    )
    assert no_match["selector_status"] == "no_matching_work"
    assert (
        gate["selector_status"] == "matched_not_invoked"
        and gate["reason"] == "shadow_gate_disabled"
    )
    assert (
        capacity["selector_status"] == "matched_not_invoked"
        and capacity["reason"] == "no_role_capacity"
    )
    assert invoked["selector_status"] == "invoked"
    assert (
        capped["selector_status"] == "matched_not_invoked"
        and capped["reason"] == "per_cycle_invocation_cap"
    )


def test_redirect_plan_carries_accepted_role_id(isolated_feedback: Path) -> None:
    result = _invoke("redirect")
    command = result["plan"]["steps"][-1]["commands"][0]
    idx = command.index("--influenced-by-role-run-id")
    assert command[idx + 1] == result["role_run_id"]
