from __future__ import annotations

import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path

import pytest

import adapters
import dispatcher
import feedback
import ledger_reconcile
import research_subjects


@pytest.fixture()
def isolated_feedback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db = tmp_path / "feedback" / "orchestrator.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    return db


def accepted_role_dispatch_fixture(tmp_path: Path) -> dict:
    return {
        "run_id": "dispatch:accepted-role",
        "agent": "codex",
        "mode": "full",
        "target": "owner/repo#7",
        "lane": "opener",
        "task_type": "implement",
        "model": "gpt-5.6-codex",
        "cwd": str(tmp_path),
        "wrapped": "true",
        "influenced_by_role_run_ids": ["role:accepted"],
        "influenced_by_skill_event_ids": [],
        "influenced_by_workflow_ids": ["orchestrator-dispatch"],
        "capability_ids": ["feedback-store"],
        "acceptance_gate_ids": ["issue-7-ac"],
        "routing_metadata": {"selected_profile_id": "codex-sol"},
    }


def test_accepted_influence_auto_links_outcome(
    isolated_feedback: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    feedback.record_role_run(
        "role:accepted", "redirect", "owner/repo#7", "cursor", action="redirect"
    )
    dispatch = accepted_role_dispatch_fixture(tmp_path)

    class FakeProcess:
        pid = 4242

    monkeypatch.setattr(dispatcher.subprocess, "Popen", lambda *args, **kwargs: FakeProcess())
    monkeypatch.setattr(dispatcher.claims, "update_metadata", lambda *args, **kwargs: True)
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", tmp_path / "dispatch-logs")
    monkeypatch.setattr(adapters, "HANDOFF", tmp_path)
    monkeypatch.setattr(adapters, "LEDGER", tmp_path / "capacity-ledger.ndjson")
    dispatcher._spawn(dispatch)
    feedback.record_outcome(
        dispatch["run_id"], adjudicated_verdict="PASS", merged=True, durability="durable"
    )

    with feedback._conn() as conn:
        edge = conn.execute(
            "SELECT outcome_verdict,durability FROM influence_edges "
            "WHERE target_run_id=? AND influence_type='role' AND accepted=1",
            (dispatch["run_id"],),
        ).fetchone()
        role_outcome = conn.execute(
            "SELECT adjudicated_verdict,durability FROM outcomes WHERE run_id='role:accepted'"
        ).fetchone()
    assert edge is not None and edge == (
        "PASS",
        "durable",
    ), "accepted influence has no outcome edge"
    assert role_outcome == ("PASS", "durable")


def test_rejected_role_is_counterfactual_without_mirrored_success(isolated_feedback: Path) -> None:
    feedback.record_role_run("role:rejected", "redirect", "owner/repo#8", "vibe")
    feedback.record_run("work:rejected", "owner/repo#8", "implement", "codex")
    feedback.record_influence_edge(
        target_run_id="work:rejected",
        influence_type="role",
        influence_id="role:rejected",
        source_run_id="role:rejected",
        accepted=False,
    )
    feedback.record_outcome(
        "work:rejected", adjudicated_verdict="PASS", merged=True, durability="durable"
    )
    with feedback._conn() as conn:
        edge = conn.execute(
            "SELECT accepted,counterfactual,outcome_verdict,durability FROM influence_edges "
            "WHERE target_run_id='work:rejected'"
        ).fetchone()
        mirrored = conn.execute("SELECT 1 FROM outcomes WHERE run_id='role:rejected'").fetchone()
    assert edge == (0, 1, None, None)
    assert mirrored is None


def test_redaction_bounds_and_nested_allowlists(isolated_feedback: Path) -> None:
    redacted = feedback.record_completion_event(
        "redaction-run",
        event_type="completion",
        phase="execution",
        producer="selftest",
        status="succeeded",
        payload={
            "raw_prompt": "do the thing",
            "token": "ghp_supersecret123456789",
            "command_ids": ["pytest"] * 100,
            "artifact_refs": [{"artifact_id": "gate", "raw_path": "/private/source"}],
        },
    )
    assert redacted["validation_status"] == "redacted"
    assert redacted["bytes"] <= feedback.MAX_COMPLETION_EVENT_BYTES
    with feedback._conn() as conn:
        payload_text = conn.execute(
            "SELECT payload_json FROM completion_events WHERE event_id=?",
            (redacted["event_id"],),
        ).fetchone()[0]
    assert "supersecret" not in payload_text and "do the thing" not in payload_text
    assert "redacted_fields" in payload_text

    rejected = feedback.record_completion_event(
        "nested-reject",
        event_type="completion",
        phase="execution",
        producer="selftest",
        payload={"delivery": {"merged": True, "raw_output": "proprietary"}},
    )
    assert rejected["validation_status"] == "rejected"


def test_exact_enums_are_enforced(isolated_feedback: Path) -> None:
    with pytest.raises(ValueError, match="invalid completion event_type"):
        feedback.record_completion_event(
            "bad-type", event_type="made_up", phase="execution", producer="selftest"
        )
    with pytest.raises(ValueError, match="invalid completion phase"):
        feedback.record_completion_event(
            "bad-phase", event_type="completion", phase="invocation", producer="selftest"
        )


def test_edge_rerecord_preserves_propagated_terminal_state(isolated_feedback: Path) -> None:
    feedback.record_run(
        "source-role", "owner/repo#9", "role:redirect", "cursor", role_name="redirect"
    )
    feedback.record_run("target-work", "owner/repo#9", "implement", "codex")
    kwargs = {
        "target_run_id": "target-work",
        "influence_type": "role",
        "influence_id": "source-role",
        "source_run_id": "source-role",
        "accepted": True,
    }
    feedback.record_influence_edge(**kwargs)
    feedback.record_outcome(
        "target-work", adjudicated_verdict="PASS", merged=True, durability="durable"
    )
    feedback.record_influence_edge(**kwargs)
    with feedback._conn() as conn:
        row = conn.execute(
            "SELECT outcome_verdict,merged,durability,propagated_ts FROM influence_edges"
        ).fetchone()
    assert row[:3] == ("PASS", 1, "durable") and row[3] is not None


def test_completion_episode_shared_envelope(isolated_feedback: Path) -> None:
    feedback.record_run(
        "episode-run",
        "Owner/Repo#10",
        "implement",
        "codex",
        routing_metadata={
            "spec_hash": "a" * 64,
            "base_sha": "b" * 40,
            "profile_id": "codex-sol",
        },
    )
    feedback.record_execution_attempt(
        "episode-run",
        attempt_id="worker:episode-run",
        operation_role="worker",
        profile_id="codex-sol",
        resolved_provider="openai",
        resolved_model="gpt-5.6-codex",
        status="success",
    )
    feedback.record_completion_event(
        "episode-run",
        event_type="completion",
        phase="artifact",
        producer="dispatcher",
        status="merged",
        payload={
            "artifact_refs": [
                {
                    "artifact_id": "github-pr:owner/repo#10",
                    "kind": "github-pr",
                    "content_hash": "9" * 64,
                }
            ],
            "delivery": {"merged": True, "target_id": "Owner/Repo#10", "task_type": "implement"},
        },
    )
    episode = next(
        row for row in feedback.completion_event_episodes() if row["event"]["phase"] == "artifact"
    )
    assert episode["schema"] == "orchestrator.completion-event-envelope"
    assert episode["version"] == 1
    assert episode["event"]["validation_status"] == "accepted"
    assert episode["event"]["payload"]["delivery"]["merged"] is True
    assert episode["identity"]["observation_id"].startswith("sha256:")
    assert episode["identity"]["observation_id"] != episode["event"]["event_id"]
    assert episode["identity"]["normalized_spec_hash"] == "sha256:" + "a" * 64
    assert episode["identity"]["resolved_provider"] == "openai"
    assert episode["identity"]["resolved_model"] == "gpt-5.6-codex"
    assert episode["identity"]["attempt_id"] == "attempt:worker:episode-run"
    assert episode["identity"]["attempt_resolution"] == "resolved"
    assert {"created_ts", "updated_ts"}.issubset(episode["event"])
    assert "created_at" not in episode["event"] and "occurred_at" not in episode["event"]
    assert episode["identity_complete"] and episode["provenance_complete"]
    expected_subject = research_subjects.subject_identity_from_hash(
        "Owner/Repo#10",
        "implement",
        "a" * 64,
        "b" * 40,
        [],
        ["codex-sol"],
    )
    assert episode["identity"]["subject_id"] == expected_subject["subject_id"]
    assert episode["identity"]["family_id"] == expected_subject["subject_family_id"]
    assert episode["identity"]["subject_arms"] == []
    assert episode["identity"]["subject_profiles"] == ["codex-sol"]
    assert episode["identity"]["observation_id"] == research_subjects.completion_observation_id(
        expected_subject["subject_id"], "episode-run", "attempt:worker:episode-run"
    )
    assert {
        "schema_version",
        "event_id",
        "run_id",
        "attempt_id",
        "event_type",
        "phase",
        "producer",
        "status",
        "validation_status",
        "content_hash",
        "redaction_count",
        "created_ts",
        "updated_ts",
        "payload",
    }.issubset(episode["event"])
    assert {
        "run_id",
        "observation_id",
        "subject_id",
        "family_id",
        "canonical_target",
        "repository",
        "task_type",
        "normalized_spec_hash",
        "base_sha",
        "profile_id",
        "arm_id",
        "attempt_id",
        "attempt_resolution",
        "resolved_provider",
        "resolved_model",
        "subject_arms",
        "subject_profiles",
    }.issubset(episode["identity"])


def test_retries_on_one_subject_collapse_to_one_subject(
    isolated_feedback: Path,
) -> None:
    with feedback._conn() as conn:
        research_subjects.ensure_schema(conn)
        identity = research_subjects.subject_identity(
            "Owner/Repo#11",
            "testgen",
            "normalized spec",
            "c" * 40,
            ["codex", "cursor"],
            {"codex": "codex-sol"},
        )
        research_subjects.record_subject(
            identity, lifecycle="active", exp_id="retry-exp", conn=conn
        )
    for ordinal in (1, 2):
        run_id = f"retry-exp:codex:retry-{ordinal}"
        feedback.record_run(
            run_id,
            "Owner/Repo#11",
            "testgen",
            "codex",
            experiment_id="retry-exp",
        )
        feedback.record_execution_attempt(
            run_id,
            attempt_id=f"worker:{run_id}",
            operation_role="worker",
            profile_id="codex-sol",
            resolved_provider="openai",
            resolved_model="gpt-5.6-codex",
            status="success",
        )
        feedback.record_outcome(
            run_id, adjudicated_verdict="PASS", merged=True, durability="durable"
        )
    episodes = [
        row
        for row in feedback.completion_event_episodes()
        if row["identity"]["experiment_id"] == "retry-exp"
    ]
    assert len({row["identity"]["run_id"] for row in episodes}) == 2
    assert {row["identity"]["subject_id"] for row in episodes} == {identity["subject_id"]}
    assert {row["identity"]["family_id"] for row in episodes} == {identity["subject_family_id"]}


def test_evaluator_model_never_resolves_worker_provenance(isolated_feedback: Path) -> None:
    feedback.record_run(
        "evaluator-only",
        "owner/repo#12",
        "implement",
        "codex",
        routing_metadata={
            "spec_hash": "d" * 64,
            "base_sha": "e" * 40,
            "profile_id": "judge-profile",
        },
    )
    feedback.record_execution_attempt(
        "evaluator-only",
        attempt_id="evaluator:evaluator-only",
        operation_role="evaluator",
        profile_id="judge-profile",
        resolved_provider="openai",
        resolved_model="gpt-5.6-codex",
        status="success",
    )
    feedback.record_outcome(
        "evaluator-only", adjudicated_verdict="PASS", merged=True, durability="durable"
    )
    episode = feedback.completion_event_episodes()[0]
    assert episode["identity"]["attempt_id"] is None
    assert episode["identity"]["attempt_resolution"] == "unresolved"
    assert episode["identity"]["resolved_model"] is None
    assert episode["identity_complete"]
    assert not episode["provenance_complete"]


def test_skill_protocol_and_health_metrics(isolated_feedback: Path) -> None:
    feedback.record_run("skill-target", "owner/repo#13", "implement", "codex")
    invocation = feedback.record_skill_invocation(
        "repo-audit",
        "skill-version-one",
        artifacts=[{"artifact_id": "audit-findings", "kind": "json", "content_hash": "f" * 64}],
        influenced_run_ids=["skill-target"],
        result="succeeded",
    )
    feedback.record_outcome(
        "skill-target", adjudicated_verdict="PASS", merged=True, durability="durable"
    )
    health = feedback.completion_event_health()
    assert invocation["edge_ids"]
    assert health["accepted_influence_linked"] == 1
    assert health["durable"] == 1
    assert health["orphan_edges"] == 0


def test_full_seven_phase_envelope_uses_one_canonical_attempt(isolated_feedback: Path) -> None:
    feedback.record_run(
        "seven-phase",
        "owner/repo#14",
        "implement",
        "codex",
        pr_number=14,
        routing_metadata={
            "normalized_spec_hash": "1" * 64,
            "base_sha": "2" * 40,
            "profile_id": "codex-terra",
        },
    )
    feedback.record_execution_attempt(
        "seven-phase",
        attempt_id="attempt:failed",
        attempt_ordinal=1,
        operation_role="worker",
        profile_id="codex-terra",
        resolved_provider="openai",
        resolved_model="gpt-5.6-codex",
        status="failed",
    )
    feedback.record_execution_attempt(
        "seven-phase",
        attempt_id="attempt:canonical",
        attempt_ordinal=2,
        operation_role="worker",
        profile_id="codex-terra",
        resolved_provider="openai",
        resolved_model="gpt-5.6-codex",
        status="success",
    )
    feedback.record_outcome(
        "seven-phase",
        verifier_verdict="PASS",
        adjudicated_verdict="PASS",
        merged=True,
        ci_status="success",
        durability="durable",
    )
    envelopes = [
        row
        for row in feedback.completion_event_episodes()
        if row["identity"]["run_id"] == "seven-phase"
    ]
    phases = {row["event"]["phase"] for row in envelopes}
    assert {
        "trigger",
        "decision",
        "execution",
        "artifact",
        "verification",
        "outcome",
        "durability",
    }.issubset(phases)
    assert len(envelopes) == len(phases), "exporter emitted duplicate canonical phases"
    assert {row["event"]["attempt_id"] for row in envelopes} == {"attempt:canonical"}
    assert len({row["identity"]["observation_id"] for row in envelopes}) == 1
    assert all(row["identity"]["retry_count"] == 1 for row in envelopes)


def test_attempt_only_does_not_manufacture_productive_artifact(isolated_feedback: Path) -> None:
    feedback.record_run("attempt-only", "owner/repo#15", "implement", "codex")
    feedback.record_execution_attempt(
        "attempt-only",
        attempt_id="attempt:only",
        operation_role="worker",
        profile_id="codex-sol",
        resolved_provider="openai",
        resolved_model="gpt-5.6-codex",
        status="success",
        trace_key="generic-lifecycle-trace",
    )
    envelopes = [
        row
        for row in feedback.completion_event_episodes()
        if row["identity"]["run_id"] == "attempt-only"
    ]
    assert "artifact" not in {row["event"]["phase"] for row in envelopes}


def test_multiple_successful_worker_attempts_export_ambiguous(isolated_feedback: Path) -> None:
    feedback.record_run(
        "ambiguous-worker",
        "owner/repo#16",
        "implement",
        "codex",
        routing_metadata={
            "normalized_spec_hash": "3" * 64,
            "base_sha": "4" * 40,
            "profile_id": "codex-sol",
        },
    )
    for ordinal in (1, 2):
        feedback.record_execution_attempt(
            "ambiguous-worker",
            attempt_id=f"attempt:success-{ordinal}",
            attempt_ordinal=ordinal,
            operation_role="worker",
            profile_id="codex-sol",
            resolved_provider="openai",
            resolved_model="gpt-5.6-codex",
            status="success",
        )
    envelope = feedback.completion_event_episodes()[0]
    assert envelope["identity"]["attempt_resolution"] == "ambiguous"
    assert envelope["identity"]["successful_attempt_count"] == 2
    assert not envelope["provenance_complete"]


def test_named_verifier_wins_over_generic_outcome_verification(isolated_feedback: Path) -> None:
    feedback.record_run("verified-run", "owner/repo#17", "implement", "codex")
    feedback.record_execution_attempt(
        "verified-run",
        attempt_id="attempt:verified",
        operation_role="worker",
        profile_id="codex-sol",
        resolved_provider="openai",
        resolved_model="gpt-5.6-codex",
        status="success",
    )
    feedback.record_outcome("verified-run", verifier_verdict="PASS", durability="durable")
    feedback.record_completion_event(
        "verified-run",
        event_type="verification",
        phase="verification",
        producer="local_verify",
        status="pass",
        payload={
            "acceptance_gate_ids": ["local-deliberate-break"],
            "verification": {
                "verifier_verdict": "PASS",
                "verifier_ids": ["local_verify"],
                "result_hashes": {"result": "5" * 64},
            },
        },
    )
    verification = [
        row
        for row in feedback.completion_event_episodes()
        if row["identity"]["run_id"] == "verified-run" and row["event"]["phase"] == "verification"
    ]
    assert len(verification) == 1
    assert verification[0]["event"]["producer"] == "local_verify"


def test_required_lineage_is_persisted_before_process_start(
    isolated_feedback: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dispatch = accepted_role_dispatch_fixture(tmp_path)
    popen_called = False

    def fake_popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True
        raise AssertionError("process must not start")

    def fail_record(*args, **kwargs):
        raise OSError("feedback unavailable")

    monkeypatch.setattr(dispatcher.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(feedback, "record_run", fail_record)
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", tmp_path / "dispatch-logs")
    monkeypatch.setattr(adapters, "HANDOFF", tmp_path)
    monkeypatch.setattr(adapters, "LEDGER", tmp_path / "capacity-ledger.ndjson")
    with pytest.raises(RuntimeError, match="refusing dispatch without required completion lineage"):
        dispatcher._spawn(dispatch)
    assert not popen_called
    telemetry = [json.loads(line) for line in adapters.LEDGER.read_text().splitlines()]
    assert telemetry[-1]["event"] == "telemetry_error"
    assert "feedback unavailable" not in json.dumps(telemetry[-1])


def test_legacy_telemetry_error_is_reconciled_into_decision(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    ledger = tmp_path / "legacy-ledger.ndjson"
    ledger.write_text(
        json.dumps(
            {
                "ts": 100,
                "agent": "codex",
                "event": "telemetry_error",
                "run_id": "legacy-backfill",
                "target": "owner/repo#18",
                "task_type": "implement",
                "mode": "local",
                "reasoning_level": "full",
                "model": "gpt-5.6-codex",
                "error_hash": "6" * 64,
            }
        )
        + "\n"
        + json.dumps({"ts": 101, "event": "start", "run_id": "legacy-backfill"})
        + "\n"
    )
    summary = ledger_reconcile.reconcile(ledger)
    assert summary["telemetry_runs_backfilled"] == 1
    with feedback._conn() as conn:
        run = conn.execute(
            "SELECT target,task_type,agent,mode FROM runs WHERE run_id='legacy-backfill'"
        ).fetchone()
        decision = conn.execute(
            "SELECT 1 FROM completion_events WHERE run_id='legacy-backfill' AND phase='decision'"
        ).fetchone()
    assert run == ("owner/repo#18", "implement", "codex", "local")
    assert decision is not None


def test_research_subject_runs_are_exported_beyond_the_recency_window(
    isolated_feedback: Path,
) -> None:
    """The miner's population is research rounds; the newest-N window must not starve it.

    Live 2026-12-13: production outcome writers re-touched thousands of events an hour, so the
    tick's 1,000-run window spanned two hours and held 0 of 807 research-subject runs. The miner
    accepted 0 of 4,862 events on every run. Break demo: drop the research-run union in
    `completion_event_episodes` and the first assertion fails (the research run is absent).
    """
    with feedback._conn() as conn:
        research_subjects.ensure_schema(conn)
        identity = research_subjects.subject_identity(
            "Owner/Repo#12", "implement", "spec", "d" * 40, ["codex", "cursor"], {"codex": "x"}
        )
        research_subjects.record_subject(identity, lifecycle="active", exp_id="old-exp", conn=conn)
    feedback.record_run(
        "old-exp:codex:1", "Owner/Repo#12", "implement", "codex", experiment_id="old-exp"
    )
    feedback.record_outcome("old-exp:codex:1", adjudicated_verdict="PASS", merged=True)
    with feedback._conn() as conn:
        # Age every event the research run wrote, so it sorts behind the production runs below.
        conn.execute("UPDATE completion_events SET updated_ts=1 WHERE run_id='old-exp:codex:1'")
    for ordinal in range(3):
        run_id = f"prod:codex:{ordinal}"
        feedback.record_run(run_id, f"Owner/Repo#{20 + ordinal}", "implement", "codex")
        feedback.record_outcome(run_id, adjudicated_verdict="PASS", merged=True)

    exported = {row["event"]["run_id"] for row in feedback.completion_event_episodes(limit=2)}
    assert "old-exp:codex:1" in exported
    # The window itself is unchanged: two production runs, plus the research run.
    assert len(exported - {"old-exp:codex:1"}) == 2
    assert {
        row["identity"]["subject_id"]
        for row in feedback.completion_event_episodes(limit=2)
        if row["event"]["run_id"] == "old-exp:codex:1"
    } == {identity["subject_id"]}

    windowed = {
        row["event"]["run_id"]
        for row in feedback.completion_event_episodes(limit=2, research_runs=False)
    }
    assert "old-exp:codex:1" not in windowed


def _research_round_run(
    tmp_path: Path, *, area: str, base_sha: str | None, passed: bool, target: str | None = None
) -> tuple:
    round_id, identity = research_subjects.record_research_round(
        area,
        "d-audit",
        "2026-12-13T05",
        "audit brief text",
        ["codex"],
        task_type="review",
        base_sha=base_sha,
        target=target,
    )
    run_id = f"offload:codex:{area.replace('/', '-')}"
    feedback.record_run(run_id, area, "review", "codex", experiment_id=round_id)
    feedback.record_execution_attempt(
        run_id,
        attempt_id=f"worker:{run_id}",
        operation_role="worker",
        profile_id="codex-5.6-terra-medium",
        resolved_provider="openai",
        resolved_model="gpt-5.6-terra",
        status="complete",
    )
    artifact = tmp_path / f"{run_id.replace(':', '_')}.md"
    artifact.write_text("Scorecard: 4 of 5 core functions work.\n")
    research_subjects.record_round_result(
        run_id,
        passed=passed,
        validator="research-program:artifact-validator",
        notes="research-program test",
        artifact_id=f"artifacts/audits/{artifact.name}",
        artifact_path=artifact,
    )
    return round_id, identity, run_id


def test_research_round_result_forms_a_complete_seven_phase_episode(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    """A research arm's document result must assemble as a complete episode in the miner.

    Live 2026-12-13: 0 of 807 research-subject runs had an artifact event, 24 a durability event,
    and none a named verification, so the miner could never complete one research episode. Break
    demo: drop the `artifact` write in `record_round_result` and the episode is rejected
    `missing_phase:artifact` (asserted on the second round below by omitting the path).
    """
    import pattern_miner

    _round, identity, run_id = _research_round_run(
        tmp_path, area="Stranske/Repo", base_sha="e" * 40, passed=True
    )
    rows = [r for r in feedback.completion_event_episodes() if r["event"]["run_id"] == run_id]
    assert {r["event"]["phase"] for r in rows} == {
        "trigger",
        "decision",
        "execution",
        "artifact",
        "verification",
        "outcome",
        "durability",
    }
    verification = next(r for r in rows if r["event"]["phase"] == "verification")
    assert verification["event"]["producer"] == "research_round"
    assert rows[0]["identity"]["subject_id"] == identity["subject_id"]

    miner = pattern_miner.PatternMiner()
    episodes, raw = miner._assemble(rows)
    assert miner.rejections == [] and miner.exclusions == []
    assert len(episodes) == 1 and raw == 7
    episode = episodes[0]
    # Complete, named and honest: the document passed its validator, durability is unjudged.
    assert episode.evidence_reason == "no_durable_result"


def test_research_round_without_a_base_or_artifact_stays_a_named_rejection(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    import pattern_miner

    _round, _identity, run_id = _research_round_run(
        tmp_path, area="Stranske/Other", base_sha=None, passed=True
    )
    rows = [r for r in feedback.completion_event_episodes() if r["event"]["run_id"] == run_id]
    miner = pattern_miner.PatternMiner()
    episodes, _raw = miner._assemble(rows)
    assert episodes == []
    assert {reason.split(":")[0] for rej in miner.rejections for reason in rej.reasons} >= {
        "missing_base_sha"
    }
    # A domain round needs no base: the namespace the research program's non-repo units use.
    round_id, identity, run_id = _research_round_run(
        tmp_path,
        area="research-program",
        base_sha=None,
        passed=False,
        target="domain/research-program",
    )
    # The round keeps its name; only the subject moves into the domain namespace.
    assert round_id.startswith("research-program:d-audit:")
    assert identity["canonical_target"] == "domain/research-program"
    rows = [r for r in feedback.completion_event_episodes() if r["event"]["run_id"] == run_id]
    miner = pattern_miner.PatternMiner()
    episodes, _raw = miner._assemble(rows)
    assert len(episodes) == 1 and episodes[0].evidence_reason == "artifact_not_accepted"


def test_round_base_sha_reads_back_the_registered_base(isolated_feedback: Path) -> None:
    """The driver's close_round re-registers a round; it must keep the base the round was cut
    from, or the closing registration would drop it and every arm would fail missing_base_sha."""
    round_id, _ = research_subjects.record_research_round(
        "stranske/Repo", "a-verify", "unit", "brief", ["codex"], base_sha="F" * 40
    )
    assert research_subjects.round_base_sha(round_id) == "f" * 40
    assert research_subjects.round_base_sha("stranske/repo:none:unit") is None
    domain_round, _ = research_subjects.record_research_round(
        "research-program", "d3-sweep", "unit", "brief", ["codex"], target="domain/research-program"
    )
    assert research_subjects.round_base_sha(domain_round) is None


# --- research-document durability (owner decision 2026-12-13: audit findings upheld, strict) ---


def _issue(
    state: str,
    reason: str | None = None,
    closed: str | None = None,
    prs=(),
    *,
    issue_repo: str = "test/audited",
) -> dict:
    nodes = []
    for item in prs:
        if len(item) == 4:
            n, m, at, pr_repo = item
        else:
            n, m, at = item
            pr_repo = issue_repo
        node: dict = {"number": n, "merged": m, "mergedAt": at}
        if pr_repo != issue_repo:
            node["repository"] = {"nameWithOwner": pr_repo}
        nodes.append(node)
    return {
        "state": state,
        "stateReason": reason,
        "closedAt": closed,
        "closedByPullRequestsReferences": {"nodes": nodes},
    }


_ISSUE_REPO = "test/audited"


def test_issue_fate_counts_only_a_pr_merged_by_the_time_the_issue_closed() -> None:
    """GitHub lists every PR that links an issue, including ones that merged after it closed and
    so cannot have closed it. Break demo: drop the merged-by-close comparison in `issue_fate` and
    the late PR #8 is counted as the closer, which this test refuses."""
    closed = "2026-12-10T12:00:00Z"
    fate = research_subjects.issue_fate
    repo = _ISSUE_REPO
    assert fate(_issue("OPEN", issue_repo=repo), slack_s=10, issue_repo=repo)["fate"] == "open"
    assert (
        fate(_issue("CLOSED", "NOT_PLANNED", closed, issue_repo=repo), slack_s=10, issue_repo=repo)[
            "fate"
        ]
        == "not_planned"
    )
    assert fate(
        _issue("CLOSED", "COMPLETED", closed, [(7, True, "2026-12-10T11:59:00Z")], issue_repo=repo),
        slack_s=10,
        issue_repo=repo,
    ) == {"fate": "closed_by_merged_pr", "closing_prs": [f"{repo}#7"]}
    late = _issue(
        "CLOSED",
        "COMPLETED",
        closed,
        [(7, True, "2026-12-10T11:59:00Z"), (8, True, "2026-12-11T09:00:00Z")],
        issue_repo=repo,
    )
    assert fate(late, slack_s=10, issue_repo=repo)["closing_prs"] == [f"{repo}#7"]
    assert (
        fate(
            _issue(
                "CLOSED", "COMPLETED", closed, [(8, True, "2026-12-11T09:00:00Z")], issue_repo=repo
            ),
            slack_s=10,
            issue_repo=repo,
        )["fate"]
        == "closed_without_merged_pr"
    )
    assert (
        fate(
            _issue("CLOSED", "COMPLETED", closed, [(9, False, None)], issue_repo=repo),
            slack_s=10,
            issue_repo=repo,
        )["fate"]
        == "closed_without_merged_pr"
    )
    # GitHub's node order is authoritative: a lower-numbered merged reference listed second must
    # not be promoted ahead of the first valid closer.
    sibling = _issue(
        "CLOSED",
        "COMPLETED",
        closed,
        [(7, True, "2026-12-10T11:59:00Z"), (5, True, "2026-12-10T11:58:00Z")],
        issue_repo=repo,
    )
    assert fate(sibling, slack_s=10, issue_repo=repo)["closing_prs"] == [f"{repo}#7", f"{repo}#5"]


def test_strict_arm_verdict_is_the_owners_rule() -> None:
    """Break demo: let `strict_arm_verdict` check `durable` before the regressions and the first
    row reads durable although one of its fixes broke."""
    verdict = research_subjects.strict_arm_verdict
    young, old = 86400, research_subjects.RESEARCH_DURABILITY_HORIZON_S
    assert verdict(["durable", "broke_later"], age_s=young) == "broke_later"
    assert verdict(["durable", "reverted", "broke_later"], age_s=young) == "reverted"
    assert verdict(["durable", "abandoned"], age_s=young) == "abandoned"
    assert verdict(["durable", "pending"], age_s=young) is None
    assert verdict(["durable", "pending"], age_s=old) == "durable"
    assert verdict(["durable", "unresolved"], age_s=young) == "durable"
    assert verdict(["unresolved"], age_s=young) == "unjudgeable"
    assert verdict(["pending"], age_s=old) == "unjudgeable"
    assert verdict([], age_s=old) is None


def _audit_arm_with_findings(tmp_path: Path, fixes: dict[int, str]) -> tuple[str, str]:
    """A passed audit arm whose findings became issues #N, each closed by PR #(N+100) whose
    keepalive run carries the durability given."""
    round_id, identity, run_id = _research_round_run(
        tmp_path, area="Stranske/Audited", base_sha="f" * 40, passed=True
    )
    for number, durability in fixes.items():
        research_subjects.record_finding_issue(
            round_id, f"Stranske/Audited#{number}", arm="codex", identity=identity
        )
        pr_run = f"keepalive:claude:{number}"
        feedback.record_run(pr_run, f"Stranske/Audited#{number + 100}", "implement", "claude")
        feedback.record_outcome(
            pr_run, adjudicated_verdict="PASS", merged=True, durability=durability
        )
    return round_id, run_id


def _closed_by(number_offset: int = 100):
    def reader(issue: str) -> dict:
        n = int(issue.rsplit("#", 1)[1])
        repo = issue.rsplit("#", 1)[0]
        return {
            "fate": "closed_by_merged_pr",
            "closing_prs": [research_subjects.canonical_target(f"{repo}#{n + number_offset}")],
        }

    return reader


def _miner_reason(run_id: str) -> str:
    import pattern_miner

    rows = [r for r in feedback.completion_event_episodes() if r["event"]["run_id"] == run_id]
    miner = pattern_miner.PatternMiner()
    episodes, _raw = miner._assemble(rows)
    assert len(episodes) == 1, (miner.rejections, miner.exclusions)
    return episodes[0].evidence_reason


def test_read_only_predicts_durable_verdict_without_changing_database(
    isolated_feedback: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    round_id, _run_id = _audit_arm_with_findings(tmp_path, {1: "durable"})
    monkeypatch.setenv(research_subjects.RESEARCH_DURABILITY_SWITCH, "1")
    reader = _closed_by()
    # Leave an index for the normal writer to restore. A dry run must skip that migration.
    with closing(sqlite3.connect(isolated_feedback)) as conn:
        conn.execute("DROP INDEX idx_completion_events_run_phase")
    with closing(sqlite3.connect(f"{isolated_feedback.as_uri()}?mode=ro", uri=True)) as conn:
        before = list(conn.iterdump())
        dry = research_subjects.judge_research_durability(round_id=round_id, fate_reader=reader)
        assert list(conn.iterdump()) == before

    applied = research_subjects.judge_research_durability(
        round_id=round_id, fate_reader=reader, apply=True
    )
    assert dry["verdicts"] == applied["verdicts"] == {"durable": 1}
    assert dry["bindings_written"] == dry["written"] == 0
    assert applied["bindings_written"] == applied["written"] == 1


def test_upheld_findings_make_the_research_episode_a_durable_positive(
    isolated_feedback: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pass number's mechanism end to end: filed findings -> GitHub's closing PR -> its
    keepalive run's swept durability -> the arm's durability phase -> a positive miner episode.
    Before this writer every research episode read `no_durable_result`."""
    round_id, run_id = _audit_arm_with_findings(tmp_path, {1: "durable", 2: "durable"})
    assert _miner_reason(run_id) == "no_durable_result"

    dry = research_subjects.judge_research_durability(fate_reader=_closed_by())
    assert dry["verdicts"] == {"durable": 1} and dry["written"] == 0
    assert _miner_reason(run_id) == "no_durable_result"

    with feedback._conn() as conn:
        research_subjects.ensure_schema(conn)
        before_events = conn.execute(
            "SELECT decision, metadata_json FROM research_subject_events ORDER BY event_id"
        ).fetchall()
        before_written = conn.execute(
            "SELECT run_id, producer, phase, status FROM completion_events "
            "WHERE producer=? ORDER BY run_id",
            (research_subjects.RESEARCH_DURABILITY_PRODUCER,),
        ).fetchall()
    monkeypatch.setenv(research_subjects.RESEARCH_DURABILITY_SWITCH, "0")
    off = research_subjects.judge_research_durability(apply=True, fate_reader=_closed_by())
    assert off["applied"] is False and off["written"] == 0 and off["bindings_written"] == 0
    with feedback._conn() as conn:
        after_events = conn.execute(
            "SELECT decision, metadata_json FROM research_subject_events ORDER BY event_id"
        ).fetchall()
        after_written = conn.execute(
            "SELECT run_id, producer, phase, status FROM completion_events "
            "WHERE producer=? ORDER BY run_id",
            (research_subjects.RESEARCH_DURABILITY_PRODUCER,),
        ).fetchall()
    assert before_events == after_events and before_written == after_written
    monkeypatch.delenv(research_subjects.RESEARCH_DURABILITY_SWITCH)

    report = research_subjects.judge_research_durability(apply=True, fate_reader=_closed_by())
    assert report["verdicts"] == {"durable": 1}
    assert report["written"] == 1 and report["bindings_written"] == 2
    assert _miner_reason(run_id) == "eligible_durable_positive"
    # The binding is the existing linkage, so the existing resolver now agrees.
    assert research_subjects.resolve_round_durability(round_id)["per_arm_durability"] == {
        "codex": {"durable": 2}
    }

    # Within the horizon a second sweep re-checks issue fate without writing duplicate bindings.
    again = research_subjects.judge_research_durability(apply=True, fate_reader=_closed_by())
    assert again["verdicts"] == {"durable": 1}
    assert again["bindings_written"] == 0
    assert "durable 1" in research_subjects.research_durability_headline(again)

    # Past the horizon a judged arm is frozen and needs no GitHub read.
    def refuse(issue: str) -> dict:
        raise AssertionError(f"re-read {issue}")

    later = int(time.time()) + research_subjects.RESEARCH_DURABILITY_HORIZON_S + 60
    frozen = research_subjects.judge_research_durability(apply=True, fate_reader=refuse, now=later)
    assert frozen["frozen"] == 1 and frozen["written"] == 0


def test_a_broken_fix_fails_the_arm_and_an_open_finding_waits(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    _round, run_id = _audit_arm_with_findings(tmp_path, {1: "durable", 2: "broke_later"})
    report = research_subjects.judge_research_durability(apply=True, fate_reader=_closed_by())
    assert report["verdicts"] == {"broke_later": 1}
    assert _miner_reason(run_id) == "durability_regressed"


def test_an_open_finding_holds_the_verdict_until_the_horizon(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    _round, run_id = _audit_arm_with_findings(tmp_path, {1: "durable", 2: "durable"})

    def one_open(issue: str) -> dict:
        if issue.endswith("#2"):
            return {"fate": "open", "closing_prs": []}
        return _closed_by()(issue)

    waiting = research_subjects.judge_research_durability(apply=True, fate_reader=one_open)
    assert waiting["verdicts"] == {} and waiting["waiting"] == 1
    assert waiting["blocking_findings"] == 1 and waiting["written"] == 0
    later = int(time.time()) + research_subjects.RESEARCH_DURABILITY_HORIZON_S + 60
    judged = research_subjects.judge_research_durability(
        apply=True, fate_reader=one_open, now=later
    )
    assert judged["verdicts"] == {"durable": 1}
    assert _miner_reason(run_id) == "eligible_durable_positive"
    # Past the horizon a judged arm is frozen: no GitHub read, no rewrite.
    frozen = research_subjects.judge_research_durability(
        apply=True, fate_reader=lambda issue: None, now=later + 60
    )
    assert frozen["frozen"] == 1 and frozen["written"] == 0


def test_a_finding_closed_not_planned_is_not_upheld(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    _round, run_id = _audit_arm_with_findings(tmp_path, {1: "durable", 2: "durable"})

    def rejected(issue: str) -> dict:
        if issue.endswith("#2"):
            return {"fate": "not_planned", "closing_prs": []}
        return _closed_by()(issue)

    report = research_subjects.judge_research_durability(apply=True, fate_reader=rejected)
    assert report["verdicts"] == {"abandoned": 1}
    assert _miner_reason(run_id) == "no_durable_result"


def test_second_sweep_marks_reopened_issue_closed_as_not_planned_abandoned(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    """Break demo: skip `fate_reader` once a finding is bound and the second sweep within the
    30-day window makes zero issue reads, leaving the stale `durable` verdict eligible for the
    pattern miner after the issue is reopened and closed as not planned."""
    _round, run_id = _audit_arm_with_findings(tmp_path, {1: "durable"})
    t0 = int(time.time())
    closed_at = "2026-12-10T12:00:00Z"
    merged_at = "2026-12-10T11:59:00Z"

    def initial_closed(issue: str) -> dict:
        return research_subjects.issue_fate(
            _issue(
                "CLOSED",
                "COMPLETED",
                closed_at,
                [(101, True, merged_at)],
                issue_repo="stranske/audited",
            ),
            slack_s=10,
            issue_repo="stranske/audited",
        )

    first = research_subjects.judge_research_durability(
        apply=True, fate_reader=initial_closed, now=t0
    )
    assert first["verdicts"] == {"durable": 1}
    assert first["bindings_written"] == 1
    assert _miner_reason(run_id) == "eligible_durable_positive"

    reads: list[str] = []

    def reopened_then_not_planned(issue: str) -> dict:
        reads.append(issue)
        return research_subjects.issue_fate(
            _issue(
                "CLOSED",
                "NOT_PLANNED",
                "2026-12-11T12:00:00Z",
                [(101, True, merged_at)],
                issue_repo="stranske/audited",
            ),
            slack_s=10,
            issue_repo="stranske/audited",
        )

    second = research_subjects.judge_research_durability(
        apply=True,
        fate_reader=reopened_then_not_planned,
        now=t0 + 86400,
    )
    assert second["verdicts"] == {"abandoned": 1}
    assert reads == ["stranske/audited#1"]
    assert second["bindings_written"] == 0
    assert _miner_reason(run_id) == "no_durable_result"
    with feedback._conn() as conn:
        rows = conn.execute(
            "SELECT status FROM completion_events "
            "WHERE producer=? AND phase='durability' AND run_id=?",
            (research_subjects.RESEARCH_DURABILITY_PRODUCER, run_id),
        ).fetchall()
    assert rows == [("abandoned",)]


def test_second_sweep_retracts_durable_verdict_when_bound_issue_reopens_but_keeps_regression(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    """A bound durable finding whose issue reopens returns to waiting (retracting `durable`);
    a bound delivery that already regressed keeps its regression even if the issue reopens."""
    _round, run_id = _audit_arm_with_findings(tmp_path, {1: "durable"})
    t0 = int(time.time())
    first = research_subjects.judge_research_durability(
        apply=True, fate_reader=_closed_by(), now=t0
    )
    assert first["verdicts"] == {"durable": 1}
    assert _miner_reason(run_id) == "eligible_durable_positive"

    reopened = research_subjects.judge_research_durability(
        apply=True,
        fate_reader=lambda _issue: {"fate": "open", "closing_prs": []},
        now=t0 + 86400,
    )
    assert reopened["verdicts"] == {} and reopened["waiting"] == 1 and reopened["retracted"] == 1
    assert _miner_reason(run_id) == "no_durable_result"

    # Once the bound PR itself regresses, reopening its issue must not mask the regression.
    feedback.record_outcome("keepalive:claude:1", merged=True, durability="reverted")
    regressed = research_subjects.judge_research_durability(
        apply=True,
        fate_reader=lambda _issue: {"fate": "open", "closing_prs": []},
        now=t0 + 2 * 86400,
    )
    assert regressed["verdicts"] == {"reverted": 1}
    assert _miner_reason(run_id) == "durability_regressed"


def test_second_sweep_retracts_on_unknown_fate_and_preserves_truncated_closed_bound_finding(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    """Within the horizon, an unanswered or non-truncated unknown fate retracts a bound durable
    verdict to pending, while a truncated closed (non-not-planned) reference list keeps it."""
    _round, run_id = _audit_arm_with_findings(tmp_path, {1: "durable"})
    t0 = int(time.time())
    first = research_subjects.judge_research_durability(
        apply=True, fate_reader=_closed_by(), now=t0
    )
    assert first["verdicts"] == {"durable": 1}
    assert _miner_reason(run_id) == "eligible_durable_positive"

    # Unanswered GitHub read (None) retracts rather than keeping an unverified durable verdict.
    failed_read = research_subjects.judge_research_durability(
        apply=True, fate_reader=lambda _issue: None, now=t0 + 86400
    )
    assert failed_read["verdicts"] == {}
    assert failed_read["unanswered"] == 1
    assert failed_read["retracted"] == 1
    assert _miner_reason(run_id) == "no_durable_result"

    # Truncated reference list on an already-bound closed issue preserves the durable verdict
    # because issue_fate checks OPEN and NOT_PLANNED before reporting truncation.
    truncated = research_subjects.judge_research_durability(
        apply=True,
        fate_reader=lambda _issue: {
            "fate": "unanswered",
            "closing_prs": [],
            "truncated": True,
        },
        now=t0 + 2 * 86400,
    )
    assert truncated["verdicts"] == {"durable": 1}
    assert truncated["bindings_written"] == 0
    assert _miner_reason(run_id) == "eligible_durable_positive"

    # Non-truncated unknown fate (neither OPEN nor CLOSED) retracts the prior durable verdict.
    unknown_state = research_subjects.judge_research_durability(
        apply=True,
        fate_reader=lambda _issue: {"fate": "unanswered", "closing_prs": []},
        now=t0 + 3 * 86400,
    )
    assert unknown_state["verdicts"] == {}
    assert unknown_state["waiting"] == 1
    assert unknown_state["retracted"] == 1
    assert _miner_reason(run_id) == "no_durable_result"


def test_an_arm_that_filed_nothing_is_never_judged(isolated_feedback: Path, tmp_path: Path) -> None:
    _research_round_run(tmp_path, area="Stranske/Quiet", base_sha="a" * 40, passed=True)
    report = research_subjects.judge_research_durability(apply=True, fate_reader=lambda issue: None)
    assert report["no_findings"] == 1 and report["written"] == 0


def test_ambiguous_closing_attribution_does_not_bind_the_wrong_pr(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    """Two merged-by-close references must not let a lower-numbered sibling with an implementing run
    win: attribution stays pending for the next sweep."""
    round_id, identity, run_id = _research_round_run(
        tmp_path, area="Stranske/Audited", base_sha="f" * 40, passed=True
    )
    issue = "stranske/audited#1"
    research_subjects.record_finding_issue(round_id, issue, arm="codex", identity=identity)
    feedback.record_run("keepalive:claude:5", "stranske/audited#5", "implement", "claude")
    feedback.record_outcome(
        "keepalive:claude:5", adjudicated_verdict="PASS", merged=True, durability="durable"
    )
    fate = {
        "fate": "closed_by_merged_pr",
        "closing_prs": ["stranske/audited#7", "stranske/audited#5"],
    }
    report = research_subjects.judge_research_durability(
        apply=True, fate_reader=lambda target: fate if target == issue else None
    )
    assert report["verdicts"] == {} and report["waiting"] == 1
    assert report["unbound_reasons"].get("ambiguous_closing_prs") == 1
    assert report["bindings_written"] == 0
    assert _miner_reason(run_id) == "no_durable_result"


def test_cross_repo_closing_pr_uses_its_own_repository(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    round_id, identity, run_id = _research_round_run(
        tmp_path, area="Stranske/Audited", base_sha="f" * 40, passed=True
    )
    issue = "stranske/audited#2"
    research_subjects.record_finding_issue(round_id, issue, arm="codex", identity=identity)
    feedback.record_run("keepalive:claude:wf", "stranske/workflows#202", "implement", "claude")
    feedback.record_outcome(
        "keepalive:claude:wf", adjudicated_verdict="PASS", merged=True, durability="durable"
    )

    def reader(target: str) -> dict:
        if target != issue:
            return {"fate": "open", "closing_prs": []}
        return {
            "fate": "closed_by_merged_pr",
            "closing_prs": ["stranske/workflows#202"],
        }

    report = research_subjects.judge_research_durability(apply=True, fate_reader=reader)
    assert report["verdicts"] == {"durable": 1} and report["bindings_written"] == 1
    assert _miner_reason(run_id) == "eligible_durable_positive"


def test_a_durable_finding_plus_unidentified_delivery_waits_before_the_horizon(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    round_id, identity, run_id = _research_round_run(
        tmp_path, area="Stranske/Audited", base_sha="f" * 40, passed=True
    )
    for number in (1, 2):
        research_subjects.record_finding_issue(
            round_id, f"stranske/audited#{number}", arm="codex", identity=identity
        )
    feedback.record_run("keepalive:claude:1", "stranske/audited#101", "implement", "claude")
    feedback.record_outcome(
        "keepalive:claude:1", adjudicated_verdict="PASS", merged=True, durability="durable"
    )

    def reader(target: str) -> dict:
        if target.endswith("#1"):
            return {"fate": "closed_by_merged_pr", "closing_prs": ["stranske/audited#101"]}
        if target.endswith("#2"):
            return {"fate": "closed_by_merged_pr", "closing_prs": ["stranske/audited#102"]}
        return {"fate": "unanswered", "closing_prs": []}

    waiting = research_subjects.judge_research_durability(apply=True, fate_reader=reader)
    assert waiting["verdicts"] == {} and waiting["waiting"] == 1
    assert waiting["unbound_reasons"].get("no_implementing_run") == 1
    assert _miner_reason(run_id) == "no_durable_result"


def test_a_truncated_reference_list_is_never_complete_attribution() -> None:
    """Break demo: drop the `hasNextPage` check and one visible closer binds although a second
    may sit on the unread page."""
    issue = _issue(
        "CLOSED", "COMPLETED", "2026-12-10T12:00:00Z", [(7, True, "2026-12-10T11:59:00Z")]
    )
    complete = research_subjects.issue_fate(issue, slack_s=10, issue_repo="test/audited")
    assert complete["fate"] == "closed_by_merged_pr"
    assert complete["closing_prs"] == ["test/audited#7"]
    issue["closedByPullRequestsReferences"]["pageInfo"] = {"hasNextPage": True}
    truncated = research_subjects.issue_fate(issue, slack_s=10, issue_repo="test/audited")
    assert truncated["fate"] == "unanswered" and truncated["closing_prs"] == []
    assert "hasNextPage" in research_subjects._ISSUE_FATE_QUERY


class _Proc:
    def __init__(self, returncode: int, stdout: str) -> None:
        self.returncode, self.stdout, self.stderr = returncode, stdout, ""


def test_read_issue_fate_asks_github_for_the_issue_and_treats_failure_as_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import subprocess

    calls: list[list[str]] = []
    answer = {
        "data": {
            "repository": {
                "issue": _issue(
                    "CLOSED",
                    "COMPLETED",
                    "2026-12-10T12:00:00Z",
                    [(7, True, "2026-12-10T11:59:00Z")],
                    issue_repo="stranske/audited",
                )
            }
        }
    }
    outcome: dict = {"proc": _Proc(0, json.dumps(answer))}

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        assert kwargs.get("timeout") and kwargs.get("capture_output")
        if isinstance(outcome["proc"], BaseException):
            raise outcome["proc"]
        return outcome["proc"]

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr("outcomes.CLOSING_PR_MERGE_SLACK_SECONDS", 10, raising=False)
    fate = research_subjects.read_issue_fate("Stranske/Audited#3")
    assert fate == {"fate": "closed_by_merged_pr", "closing_prs": ["stranske/audited#7"]}
    argv = calls[-1]
    assert argv[:3] == ["gh", "api", "graphql"]
    assert "owner=stranske" in argv and "name=audited" in argv and "number=3" in argv
    assert argv[argv.index("number=3") - 1] == "-F"  # an Int, not a string

    # Every failure is unknown (None), never a terminal fate.
    for failure in (
        _Proc(1, ""),
        _Proc(0, "not json"),
        _Proc(0, json.dumps({"data": {"repository": None}})),
        subprocess.TimeoutExpired(["gh"], 60),
        OSError("gh missing"),
    ):
        outcome["proc"] = failure
        assert research_subjects.read_issue_fate("stranske/audited#3") is None
    before = len(calls)
    assert research_subjects.read_issue_fate("not-a-target") is None
    assert len(calls) == before  # an unusable target never reaches GitHub


def test_an_unanswered_read_keeps_the_finding_pending(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    _round, run_id = _audit_arm_with_findings(tmp_path, {1: "durable"})
    report = research_subjects.judge_research_durability(apply=True, fate_reader=lambda i: None)
    assert report["verdicts"] == {} and report["unanswered"] == 1
    assert report["findings"] == {"pending": 1} and report["written"] == 0
    assert _miner_reason(run_id) == "no_durable_result"


def test_a_regression_on_any_run_of_the_delivery_fails_the_finding(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    """The finding is bound to one run of PR #101 while both are pending; the sweep later judges
    that run durable and another run of the same PR broke_later. Break demo: read only the bound
    run's label (the old code) and the arm turns durable."""
    _round, run_id = _audit_arm_with_findings(tmp_path, {1: "pending"})
    feedback.record_run("keepalive:codex:1b", "Stranske/Audited#101", "implement", "codex")
    feedback.record_outcome("keepalive:codex:1b", adjudicated_verdict="PASS", merged=True)
    first = research_subjects.judge_research_durability(apply=True, fate_reader=_closed_by())
    assert first["bindings_written"] == 1 and first["verdicts"] == {}
    feedback.record_outcome("keepalive:claude:1", merged=True, durability="durable")
    feedback.record_outcome("keepalive:codex:1b", merged=True, durability="broke_later")
    with feedback._conn() as conn:
        bound = conn.execute(
            "SELECT metadata_json FROM research_subject_events WHERE decision=?",
            (research_subjects.FINDING_IMPLEMENTED,),
        ).fetchone()
    assert json.loads(bound[0])["implementation_run_id"] == "keepalive:claude:1"
    later = research_subjects.judge_research_durability(apply=True, fate_reader=_closed_by())
    assert later["verdicts"] == {"broke_later": 1}
    assert _miner_reason(run_id) == "durability_regressed"


def test_disagreeing_runs_without_a_regression_are_never_positive(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    _round, run_id = _audit_arm_with_findings(tmp_path, {1: "durable"})
    feedback.record_run("keepalive:codex:1b", "Stranske/Audited#101", "implement", "codex")
    feedback.record_outcome(
        "keepalive:codex:1b", adjudicated_verdict="PASS", merged=True, durability="unjudgeable"
    )
    report = research_subjects.judge_research_durability(apply=True, fate_reader=_closed_by())
    assert report["unbound_reasons"] == {"ambiguous_implementing_runs": 1}
    assert report["findings"] == {"unresolved": 1}
    assert report["verdicts"] == {"unjudgeable": 1}
    assert _miner_reason(run_id) == "no_durable_result"


def test_an_arm_that_returns_to_waiting_has_its_verdict_retracted(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    """Break demo: skip the retraction and the miner keeps a durable positive while a later
    finding is still open."""
    round_id, run_id = _audit_arm_with_findings(tmp_path, {1: "durable"})
    first = research_subjects.judge_research_durability(apply=True, fate_reader=_closed_by())
    assert first["verdicts"] == {"durable": 1}
    assert _miner_reason(run_id) == "eligible_durable_positive"

    with feedback._conn() as conn:
        identity = research_subjects.round_identity(round_id, conn=conn)
    research_subjects.record_finding_issue(
        round_id, "Stranske/Audited#2", arm="codex", identity=identity
    )

    def two_open(issue: str) -> dict:
        if issue.endswith("#2"):
            return {"fate": "open", "closing_prs": []}
        return _closed_by()(issue)

    waiting = research_subjects.judge_research_durability(apply=True, fate_reader=two_open)
    assert waiting["waiting"] == 1 and waiting["retracted"] == 1 and waiting["written"] == 1
    assert _miner_reason(run_id) == "no_durable_result"
    # A pending retraction is not a verdict: it neither freezes the arm nor retracts again.
    again = research_subjects.judge_research_durability(apply=True, fate_reader=two_open)
    assert again["retracted"] == 0 and again["written"] == 0

    feedback.record_run("keepalive:claude:2", "Stranske/Audited#102", "implement", "claude")
    feedback.record_outcome(
        "keepalive:claude:2", adjudicated_verdict="PASS", merged=True, durability="durable"
    )
    restored = research_subjects.judge_research_durability(apply=True, fate_reader=_closed_by())
    assert restored["verdicts"] == {"durable": 1}
    assert _miner_reason(run_id) == "eligible_durable_positive"


def test_a_supplied_connection_is_the_callers_transaction(
    isolated_feedback: Path, tmp_path: Path
) -> None:
    """Read only never commits the caller's work; applying writes every verdict to the supplied
    store and leaves the commit to the caller. Break demo: restore the unconditional commit."""
    import shutil

    round_id, run_id = _audit_arm_with_findings(tmp_path, {1: "durable"})
    with closing(sqlite3.connect(isolated_feedback)) as conn:
        conn.execute("CREATE TABLE caller_work (x INTEGER)")
        conn.commit()
        conn.execute("INSERT INTO caller_work VALUES (1)")
        research_subjects.judge_research_durability(fate_reader=_closed_by(), conn=conn)
        with closing(sqlite3.connect(isolated_feedback)) as other:
            assert other.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0] == 0
        conn.rollback()

    private = tmp_path / "private.db"
    shutil.copy(isolated_feedback, private)
    with closing(sqlite3.connect(private)) as conn:
        conn.execute("INSERT INTO caller_work VALUES (2)")
        report = research_subjects.judge_research_durability(
            apply=True, fate_reader=_closed_by(), conn=conn
        )
        assert report["written"] == 1 and report["bindings_written"] == 1
        query = "SELECT status FROM completion_events WHERE producer=? AND run_id=?"
        args = (research_subjects.RESEARCH_DURABILITY_PRODUCER, run_id)
        assert conn.execute(query, args).fetchall() == [("durable",)]
        with closing(sqlite3.connect(private)) as other:
            assert other.execute(query, args).fetchall() == []  # not committed by the judge
            assert other.execute("SELECT COUNT(*) FROM caller_work").fetchone()[0] == 0
        with closing(sqlite3.connect(isolated_feedback)) as default:
            assert default.execute(query, args).fetchall() == []  # nothing in the default store
        conn.commit()
        with closing(sqlite3.connect(private)) as other:
            assert other.execute(query, args).fetchall() == [("durable",)]


def test_a_telemetry_error_alone_is_not_scored(isolated_feedback: Path, tmp_path: Path) -> None:
    ledger = tmp_path / "telemetry.ndjson"
    ledger.write_text(json.dumps({"event": "telemetry_error", "run_id": "no-run"}) + "\n")
    summary = ledger_reconcile.reconcile(ledger)
    assert summary["telemetry_runs_backfilled"] == 0
    with feedback._conn() as conn:
        assert conn.execute("SELECT 1 FROM runs WHERE run_id='no-run'").fetchone() is None
        assert conn.execute("SELECT 1 FROM outcomes WHERE run_id='no-run'").fetchone() is None
    assert json.loads(ledger.read_text())["event"] == "telemetry_error"
