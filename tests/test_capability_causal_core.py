from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from capability_dispatch_fixture import local_dispatch

import capabilities
import capability_targets
import execution_profiles
import feedback

NOW = int(time.time())


def _register(ledger: Path, *, minimum: int = 2) -> dict:
    return capabilities.register_compiled_version(
        "capability:causal-fixture",
        target_kind="workflow",
        artifact={"entrypoint": "fixture.py:run", "content": "v1"},
        lifecycle_policy={"min_independent_durable_reuse": minimum},
        record={
            "status": "canary",
            "owner": "orchestrator",
            "matcher": {"repository": "owner/repo", "task_types": ["implement"]},
            "entrypoint": "fixture.py:run",
            "trigger_cadence": "per matching task",
            "output_artifact": "fixture-result.json",
            "downstream_consumer": "dispatcher.py",
            "learning_sink": "feedback capability joins",
            "expiry": NOW + 86400,
            "activation_deadline": NOW + 86400,
            "next_transition": "active",
            "kill_switch": "ORCH_FIXTURE=0",
            "rollback": {"transition": "retired", "predecessor": "baseline"},
            "predecessor": "baseline",
        },
        path=ledger,
    )


def _episode(
    cap: dict,
    ordinal: int,
    profile_id: str,
    *,
    durability: str = "durable",
    merged: bool = True,
    adjudicated_verdict: str = "PASS",
    verifier_verdict: str | None = None,
) -> str:
    run_id = f"work:{ordinal}"
    feedback.record_run(
        run_id,
        f"owner/repo#{ordinal}",
        "implement",
        "codex",
        routing_metadata={"subject_id": f"subject:{ordinal}"},
    )
    attempt_id = feedback.record_execution_attempt(
        run_id,
        attempt_id=f"attempt:profile:{ordinal}",
        operation_role="worker",
        profile_id=profile_id,
        requested_provider="openai",
        requested_model=profile_id,
        status="complete",
        source="selftest",
        completed_ts=NOW + ordinal,
    )
    feedback.record_capability_consumption(
        capability_id=cap["capability_id"],
        capability_version_id=cap["capability_version_id"],
        source_run_id=f"capability-output:{ordinal}",
        target_run_id=run_id,
        accepted=True,
        producer="selftest",
        attempt_id=attempt_id,
        receipt_ref="fixture:consumed-output",
    )
    feedback.record_outcome(
        run_id,
        adjudicated_verdict=adjudicated_verdict,
        verifier_verdict=verifier_verdict,
        merged=merged,
        durability=durability,
    )
    return attempt_id


def test_additive_capability_migration_preserves_existing_rows(tmp_path, monkeypatch):
    db = tmp_path / "legacy.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    with sqlite3.connect(db) as conn:
        conn.executescript(feedback.SCHEMA)
        conn.execute(
            "INSERT INTO completion_events "
            "(event_id,schema_version,run_id,event_type,phase,producer,status,"
            "validation_status,payload_json,content_hash,redaction_count,created_ts,updated_ts) "
            "VALUES ('legacy-event',1,'legacy-run','completion','execution','selftest',"
            "'succeeded','accepted','{}','sha256:legacy',0,1,1)"
        )
        conn.execute(
            "INSERT INTO influence_edges "
            "(edge_id,schema_version,target_run_id,influence_type,influence_id,accepted,"
            "counterfactual,created_ts,metadata_hash) "
            "VALUES ('legacy-edge',1,'legacy-run','capability','legacy',1,0,1,'sha256:legacy')"
        )
        conn.execute("ALTER TABLE completion_events RENAME TO completion_events_new")
        conn.execute(
            "CREATE TABLE completion_events AS SELECT event_id,schema_version,run_id,attempt_id,"
            "event_type,phase,producer,status,validation_status,payload_json,content_hash,"
            "redaction_count,created_ts,updated_ts FROM completion_events_new"
        )
        conn.execute("DROP TABLE completion_events_new")
        conn.execute("ALTER TABLE influence_edges RENAME TO influence_edges_new")
        conn.execute(
            "CREATE TABLE influence_edges AS SELECT edge_id,schema_version,source_event_id,"
            "source_run_id,target_event_id,target_run_id,influence_type,influence_id,accepted,"
            "counterfactual,acceptance_gate_id,outcome_verdict,merged,durability,created_ts,"
            "propagated_ts,metadata_hash FROM influence_edges_new"
        )
        conn.execute("DROP TABLE influence_edges_new")
    with feedback._conn() as conn:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(completion_events)")}
        assert {"capability_id", "capability_version_id"} <= columns
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM completion_events WHERE event_id='legacy-event'"
            ).fetchone()[0]
            == 1
        )
        edge_columns = {row[1] for row in conn.execute("PRAGMA table_info(influence_edges)")}
        assert {"capability_id", "capability_version_id"} <= edge_columns
        assert (
            conn.execute(
                "SELECT COUNT(*) FROM influence_edges WHERE edge_id='legacy-edge'"
            ).fetchone()[0]
            == 1
        )


def test_event_identity_cannot_be_enriched_or_rewritten(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    event = feedback.record_completion_event(
        "run-1", event_id="fixed", producer="selftest", status="complete"
    )
    assert event["event_id"] == "fixed"
    try:
        feedback.record_completion_event(
            "run-1",
            event_id="fixed",
            producer="selftest",
            status="complete",
            capability_id="capability:x",
            capability_version_id="capability-version:x",
        )
        raise AssertionError("nullable event identity was rewritten")
    except ValueError as exc:
        assert "immutable capability identity changed" in str(exc)


def test_consumption_requires_an_exact_target_event(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    ledger = tmp_path / "capabilities.json"
    cap = _register(ledger)
    with pytest.raises(ValueError, match="target has no completion event"):
        feedback.record_capability_consumption(
            capability_id=cap["capability_id"],
            capability_version_id=cap["capability_version_id"],
            source_run_id="capability-output:missing",
            target_run_id="work:missing",
            accepted=True,
            producer="selftest",
            receipt_ref="fixture:consumed-output",
        )


def test_same_version_learns_across_profile_attempts_and_late_outcomes(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    ledger = tmp_path / "capabilities.json"
    cap = _register(ledger)
    version_id = cap["capability_version_id"]
    first = _episode(cap, 1, "codex-5.6-sol-high")
    second = _episode(cap, 2, "codex-5.6-terra-high")

    promoted = capabilities.reconcile_causal_lifecycle(
        cap["capability_id"], path=ledger, timestamp=NOW + 10
    )
    assert promoted["status"] == "active"
    assert promoted["routing_prior"]["observations"] == 2
    assert promoted["readiness"]["durable_subjects"] == ["subject:1", "subject:2"]
    rows = feedback.capability_causal_evidence(cap["capability_id"], version_id)
    assert {tuple(row["profile_attempt_ids"]) for row in rows} == {(first,), (second,)}

    third = _episode(cap, 3, "codex-5.6-luna-high")
    refreshed = capabilities.reconcile_causal_lifecycle(
        cap["capability_id"], path=ledger, timestamp=NOW + 20
    )
    stored = capabilities.load(ledger, create=False)[cap["capability_id"]]
    assert refreshed["routing_prior"]["observations"] == 3
    assert stored["capability_version_id"] == version_id
    assert stored["routing_prior"]["observations"] == 3
    assert third in {
        attempt
        for row in feedback.capability_causal_evidence(cap["capability_id"], version_id)
        for attempt in row["profile_attempt_ids"]
    }
    transitions = [event for event in stored["event_history"] if event["type"] == "transition"]
    assert transitions[-1]["from"] == "canary" and transitions[-1]["to"] == "active"


def test_abandoned_counts_against_only_when_it_merged_and_delivered_nothing(tmp_path, monkeypatch):
    """`abandoned` names two populations and only one is evidence against the capability.

    The durability sweep writes it for a MERGED PR whose whole diff was agent bookkeeping
    (the Counter_Risk#791 anti-gaming guard) — that must stay an attributable regression.
    A run whose PR closed UNMERGED is fleet churn a sweep blanket-adjudicates FAIL with no
    named failure_class; 96 of those trained role-triage's routing prior to ~1/106 and pinned
    its promotion gate at "104 failure(s) over the max of 0". The discriminator is `merged`.
    """
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    ledger = tmp_path / "capabilities.json"
    cap = _register(ledger)

    # churn: closed unmerged, blanket FAIL, no named class -> visible churn, never a tally
    _episode(
        cap,
        1,
        "codex-5.6-sol-high",
        durability="abandoned",
        merged=False,
        adjudicated_verdict="FAIL",
    )
    # anti-gaming: merged but delivered nothing -> attributable failure AND regression
    _episode(
        cap,
        2,
        "codex-5.6-terra-high",
        durability="abandoned",
        merged=True,
        adjudicated_verdict="FAIL",
    )

    rows = feedback.capability_causal_evidence(cap["capability_id"], cap["capability_version_id"])
    by_run = {row["target_run_id"]: row for row in rows}
    churn, gamed = by_run["work:1"], by_run["work:2"]
    assert churn["tally_class"] == "churn_unattributed", churn
    assert churn["regression"] is False, "an unmerged closure must not mark rollback pending"
    assert gamed["tally_class"] == "failure", gamed
    assert gamed["regression"] is True, "a merged empty win must still count as regression"

    result = capabilities.reconcile_causal_lifecycle(
        cap["capability_id"], path=ledger, timestamp=NOW + 10
    )
    prior = result["routing_prior"]
    assert prior["beta"] == 2.0 and prior["observations"] == 1, prior
    readiness = result["readiness"]
    assert readiness["failures"] == 1 and readiness["churn_unattributed"] == 1, readiness
    stored = capabilities.load(ledger, create=False)[cap["capability_id"]]
    recon = [e for e in stored["event_history"] if e["type"] == "causal_reconcile"][-1]
    assert recon["churn_unattributed"] == 1, (
        "the excluded class must be NAMED in the event — silently absorbed churn is the "
        f"defect this exists to prevent: {recon}"
    )


def test_an_overturned_verifier_failure_is_not_held_against_the_capability(tmp_path, monkeypatch):
    """A verifier NON_PASS the adjudicator overturned to PASS, merged and durable, is not a failure.

    Eleven such rows held role-triage's gate at "11 failure(s) over the max of 0" against 81
    durable reuses, and nothing could clear them: the count is all-time and their outcomes are
    final. They are churn (visible, never scored), not success. A verifier failure the
    adjudicator did NOT overturn still counts. Break demo: restore the bare `or verifier_fail`
    and the first row reads `failure`.
    """
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    ledger = tmp_path / "capabilities.json"
    cap = _register(ledger)
    _episode(cap, 1, "codex-5.6-sol-high", verifier_verdict="NON_PASS", adjudicated_verdict="PASS")
    _episode(cap, 2, "codex-5.6-terra-high", verifier_verdict="NON_PASS", adjudicated_verdict="")
    _episode(cap, 3, "codex-5.6-luna-high", verifier_verdict="FAIL", adjudicated_verdict="FAIL")
    _episode(
        cap,
        4,
        "codex-5.6-sol-high",
        verifier_verdict="NON_PASS",
        adjudicated_verdict="PASS",
        merged=False,
        durability="pending",
    )

    rows = feedback.capability_causal_evidence(cap["capability_id"], cap["capability_version_id"])
    by_run = {row["target_run_id"]: row["tally_class"] for row in rows}
    assert by_run == {
        "work:1": "churn_unattributed",
        "work:2": "failure",
        "work:3": "failure",
        "work:4": "failure",
    }, by_run

    result = capabilities.reconcile_causal_lifecycle(
        cap["capability_id"], path=ledger, timestamp=NOW + 10
    )
    readiness = result["readiness"]
    assert readiness["failures"] == 3 and readiness["churn_unattributed"] == 1, readiness
    assert result["rollback_pending"] is None

    feedback.record_outcome("work:1", durability="reworked")
    rows = feedback.capability_causal_evidence(cap["capability_id"], cap["capability_version_id"])
    reworked = next(row for row in rows if row["target_run_id"] == "work:1")
    assert reworked["tally_class"] == "failure", reworked
    result = capabilities.reconcile_causal_lifecycle(
        cap["capability_id"], path=ledger, timestamp=NOW + 11
    )
    readiness = result["readiness"]
    assert readiness["failures"] == 4 and readiness["churn_unattributed"] == 0, readiness
    assert result["rollback_pending"]["evidence_ref"] == reworked["edge_id"]


def test_regression_is_join_derived_and_withholds_routing(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    ledger = tmp_path / "capabilities.json"
    cap = _register(ledger, minimum=1)
    _episode(cap, 1, "codex-5.6-sol-high")
    capabilities.reconcile_causal_lifecycle(cap["capability_id"], path=ledger, timestamp=NOW + 5)
    feedback.record_outcome("work:1", durability="reworked")
    result = capabilities.reconcile_causal_lifecycle(
        cap["capability_id"], path=ledger, timestamp=NOW + 6
    )
    assert result["rollback_pending"]["evidence_ref"].startswith("edge:")
    records = capabilities.load(ledger, create=False)
    decision = capabilities.capability_routing_decision(
        {"repository": "owner/repo", "task_type": "implement", "lane": "opener"},
        capabilities_by_id=records,
        seed=7,
    )
    assert decision["selected_capability_id"] is None
    assert decision["rejection_reasons"][cap["capability_id"]] == ["rollback_pending"]


@pytest.mark.parametrize(("offset", "expired"), [(1, False), (0, True), (-1, True)])
def test_capability_expiry_rejects_at_boundary_without_sweep(offset, expired):
    cap = capabilities._blank_capability("expiring")
    cap.update(
        {
            "status": "active",
            "matcher": {"repository": "owner/repo", "task_types": ["implement"]},
            "expiry": NOW + offset,
            "capability_version_id": "capability-version:expiring",
            "artifact_hash": "sha256:artifact",
            "lifecycle_policy_hash": "sha256:policy",
        }
    )
    assert capabilities.capability_expired(cap, NOW) is expired
    decision = capabilities.capability_routing_decision(
        {"repository": "owner/repo", "task_type": "implement", "lane": "opener"},
        capabilities_by_id={"expiring": cap},
        seed=7,
        now=NOW,
    )
    if expired:
        assert decision["selected_capability_id"] is None
        assert decision["fallback"] == "baseline"
        assert decision["rejection_reasons"]["expiring"] == ["expired"]
    else:
        assert decision["selected_capability_id"] == "expiring"
        assert "expiring" not in decision["rejection_reasons"]


def test_capability_expiry_malformed_expiry_fails_closed_without_sweep():
    cap = capabilities._blank_capability("expiring")
    cap.update(
        {
            "status": "active",
            "matcher": {"repository": "owner/repo", "task_types": ["implement"]},
            "expiry": "not-a-timestamp",
            "capability_version_id": "capability-version:expiring",
            "artifact_hash": "sha256:artifact",
            "lifecycle_policy_hash": "sha256:policy",
        }
    )
    # JSON readers also accept non-finite numeric values. Their integer
    # conversion must refuse expiry instead of raising before routing fallback.
    for expiry in ("not-a-timestamp", float("inf"), float("-inf"), float("nan")):
        cap["expiry"] = expiry
        assert capabilities.capability_expired(cap, NOW) is True
        decision = capabilities.capability_routing_decision(
            {"repository": "owner/repo", "task_type": "implement", "lane": "opener"},
            capabilities_by_id={"expiring": cap},
            seed=7,
            now=NOW,
        )
        assert decision["selected_capability_id"] is None
        assert decision["fallback"] == "baseline"
        assert decision["rejection_reasons"]["expiring"] == ["expired"]


def test_router_plan_expiry_is_read_only_and_rejects_expired_row(tmp_path, monkeypatch):
    import router

    cap = capabilities._blank_capability("expiring")
    cap.update(
        {
            "status": "active",
            "owner": "orchestrator",
            "matcher": {"repository": "owner/repo", "task_types": ["implement"]},
            "entrypoint": "fixture.py:run",
            "trigger_cadence": "per matching task",
            "output_artifact": "fixture-result.json",
            "downstream_consumer": "dispatcher.py",
            "learning_sink": "feedback capability joins",
            "last_match": NOW,
            "last_invocation": NOW,
            "last_success": NOW,
            "kill_switch": "ORCH_FIXTURE=0",
            "rollback": {"transition": "retired", "predecessor": "baseline"},
            "outcome_links": ["outcome:baseline"],
            "activation_evidence": {
                probe: {"passed": True, "checked_at": NOW, "ref": f"baseline:{probe}"}
                for probe in capabilities.ACTIVE_PROBES
            },
            "expiry": NOW - 1,
            "capability_version_id": "capability-version:expiring",
            "artifact_hash": "sha256:artifact",
            "lifecycle_policy_hash": "sha256:policy",
        }
    )
    ledger = tmp_path / "capabilities.json"
    # Raw write: `save` validates and refuses an expired active row, which is
    # exactly the persisted state a raw `create=False` reader must refuse.
    ledger.write_text(
        json.dumps(
            {"schema_version": capabilities.SCHEMA_VERSION, "capabilities": {"expiring": cap}}
        ),
        encoding="utf-8",
    )
    before = ledger.read_bytes()
    # Exercise the raw `load(create=False)` branch in `router.plan`: omit
    # `capability_records` and repoint every spelling of the default ledger
    # (the `REG` global and the default bound when `load` was defined).
    monkeypatch.setattr(capabilities, "REG", ledger)
    monkeypatch.setattr(capabilities.load, "__defaults__", (ledger,))
    monkeypatch.setattr(capabilities.load_declared, "__defaults__", (ledger,))
    result = router.plan(
        [{"target": "owner/repo#23", "task_type": "implement", "lane": "opener"}],
        {"agents": {"codex": {"state": "ok"}}},
        dry_run=True,
        now=NOW,
    )
    assert ledger.read_bytes() == before
    assignment = result["assignments"][0]
    assert assignment["selected_capability_id"] is None
    assert assignment["capability_fallback"] == "baseline"
    assert assignment["capability_rejection_reasons"]["expiring"] == ["expired"]


def test_profile_decision_attaches_only_real_matching_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    profile = execution_profiles.get_profile("codex-5.6-sol-high")
    envelope = execution_profiles.select_profile(
        "model_profile_trial",
        "owner/repo#23",
        [profile["profile_id"]],
        rng_seed=4,
        allow_retired_profiles=True,
    )
    feedback.record_profile_decision(envelope)
    feedback.record_run("profile-run", "owner/repo#23", "implement", "codex")
    attempt_id = feedback.record_execution_attempt(
        "profile-run",
        attempt_id="attempt:profile:profile-run",
        operation_role="worker",
        profile_id=profile["profile_id"],
        requested_provider=profile["provider"],
        requested_model=profile["requested_model"],
        status="started",
    )
    assert feedback.attach_profile_attempt_to_decision(envelope["decision_id"], attempt_id) == [
        attempt_id
    ]
    with feedback._conn() as conn:
        stored = conn.execute(
            "SELECT profile_attempt_ids_json FROM routing_decisions_v2 WHERE decision_id=?",
            (envelope["decision_id"],),
        ).fetchone()[0]
    assert json.loads(stored) == [attempt_id]
    other = execution_profiles.get_profile("codex-5.6-terra-high")
    other_attempt = feedback.record_execution_attempt(
        "profile-run",
        attempt_id="attempt:profile:wrong-profile",
        operation_role="worker",
        profile_id=other["profile_id"],
        requested_provider=other["provider"],
        requested_model=other["requested_model"],
        status="started",
    )
    with pytest.raises(ValueError, match="decision/profile attempt mismatch"):
        feedback.attach_profile_attempt_to_decision(envelope["decision_id"], other_attempt)


def test_router_plan_selection_metadata_without_exercised_credit(tmp_path, monkeypatch):
    import dispatcher
    import router

    cap = capabilities._blank_capability("selection-credit")
    cap.update(
        {
            "status": "active",
            "owner": "orchestrator",
            "matcher": {"repository": "owner/repo", "task_types": ["implement"]},
            "entrypoint": "fixture.py:run",
            "trigger_cadence": "per matching task",
            "output_artifact": "fixture-result.json",
            "downstream_consumer": "dispatcher.py",
            "learning_sink": "feedback capability joins",
            "last_match": NOW,
            "last_invocation": NOW,
            "last_success": NOW,
            "kill_switch": "ORCH_FIXTURE=0",
            "rollback": {"transition": "retired", "predecessor": "baseline"},
            "outcome_links": ["outcome:baseline"],
            "activation_evidence": {
                probe: {"passed": True, "checked_at": NOW, "ref": f"baseline:{probe}"}
                for probe in capabilities.ACTIVE_PROBES
            },
            "expiry": NOW + 86400,
            "capability_version_id": "capability-version:selection-credit",
            "artifact_hash": "sha256:artifact",
            "lifecycle_policy_hash": "sha256:policy",
        }
    )
    ledger = tmp_path / "capabilities.json"
    ledger.write_text(
        json.dumps(
            {
                "schema_version": capabilities.SCHEMA_VERSION,
                "capabilities": {cap["capability_id"]: cap},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(capabilities, "REG", ledger)
    monkeypatch.setattr(capabilities.load, "__defaults__", (ledger,))
    monkeypatch.setattr(capabilities.load_declared, "__defaults__", (ledger,))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(router.claims, "active_claims", lambda: {})
    result = router.plan(
        [{"target": "owner/repo#23", "task_type": "implement", "lane": "opener"}],
        {"agents": {"codex": {"state": "ok"}}},
        dry_run=True,
        now=NOW,
    )
    assignment = result["assignments"][0]
    assert assignment["selected_capability_id"] == cap["capability_id"]
    assert assignment["selected_capability_version_id"] == cap["capability_version_id"]
    assert assignment["capability_ids"] == []
    assert assignment["capability_version_ids"] == []
    # Exercise the real planning/spawn/writer seams; this selected capability has
    # no compiled binding and therefore cannot produce a consumption receipt.
    assignment["selected_profile_id"] = None
    with local_dispatch(tmp_path) as worker, patch.object(
        capability_targets, "invoke_target"
    ) as invoke:
        dispatch = dispatcher.plan_dispatch(assignment)
        assert dispatch["capability_ids"] == []
        assert dispatch["capability_version_ids"] == []
        dispatch["run_id"] = "selection-only"
        assert dispatcher._spawn(dispatch) == 1234
        assert worker.call_count == 1
        invoke.assert_not_called()
    with feedback._conn() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM influence_edges WHERE target_run_id=? AND influence_type='capability' AND accepted=1",
            ("selection-only",),
        ).fetchone()[0]
        metadata = json.loads(
            conn.execute(
                "SELECT routing_metadata FROM runs WHERE run_id=?", ("selection-only",)
            ).fetchone()[0]
        )
        decisions = conn.execute(
            "SELECT phase,capability_id,capability_version_id,payload_json "
            "FROM completion_events WHERE run_id=? AND event_type='decision'",
            ("selection-only",),
        ).fetchall()
    assert count == 0
    assert len(decisions) == 2
    assert {row[0] for row in decisions} == {"trigger", "decision"}
    for _, capability_id, version_id, payload_json in decisions:
        assert capability_id is None
        assert version_id is None
        assert json.loads(payload_json)["capability_ids"] == []
    assert metadata["selected_capability_id"] == cap["capability_id"]
    assert metadata["selected_capability_version_id"] == cap["capability_version_id"]
    assert metadata["capability_dispatch_result"] == {
        "invoked": False,
        "accepted": False,
        "reason": "target_binding_missing",
    }
    assert metadata["capability_fallback"] == "baseline"
    assert metadata["capability_decision"] == assignment["capability_decision"]


def test_pending_durability_is_not_a_failure_or_promotion_vote(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    ledger = tmp_path / "capabilities.json"
    cap = _register(ledger, minimum=1)
    run_id = "work:pending"
    feedback.record_run(run_id, "owner/repo#99", "implement", "codex")
    feedback.record_capability_consumption(
        capability_id=cap["capability_id"],
        capability_version_id=cap["capability_version_id"],
        source_run_id="capability-output:pending",
        target_run_id=run_id,
        accepted=True,
        producer="selftest",
        receipt_ref="fixture:consumed-output",
    )
    feedback.record_outcome(run_id, adjudicated_verdict="PASS", merged=True)
    result = capabilities.reconcile_causal_lifecycle(
        cap["capability_id"], path=ledger, timestamp=NOW + 30
    )
    assert result["status"] == "canary"
    assert result["routing_prior"]["observations"] == 0
    assert result["readiness"]["failures"] == 0


def test_selection_pairs_without_receipt_cannot_bypass_brain_writer(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    cap = _register(tmp_path / "capabilities.json")
    feedback.record_run(
        "selection:forwarded-pair",
        "owner/repo#23",
        "implement",
        "codex",
        capability_ids=[cap["capability_id"]],
        capability_version_ids=[cap["capability_version_id"]],
    )
    with pytest.raises(ValueError, match="requires a consumer receipt"):
        feedback.record_capability_consumption(
            capability_id=cap["capability_id"],
            capability_version_id=cap["capability_version_id"],
            source_run_id="capability-producer:unexecuted",
            target_run_id="selection:forwarded-pair",
            accepted=True,
            producer="capability_lifecycle:active",
        )
    with feedback._conn() as conn:
        count = conn.execute(
            "SELECT COUNT(*) FROM influence_edges WHERE target_run_id=? "
            "AND influence_type='capability' AND accepted=1",
            ("selection:forwarded-pair",),
        ).fetchone()[0]
    assert count == 0


@pytest.mark.parametrize(
    "producer", ["orchestrator", "arbitrary", "capability_lifecycle:active", "triage_consumption"]
)
def test_receipt_requirement_cannot_be_disabled_by_producer_name(tmp_path, monkeypatch, producer):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    feedback.record_run("receiptless", "owner/repo#23", "implement", "codex")
    with pytest.raises(ValueError, match="requires a consumer receipt"):
        feedback.record_capability_consumption(
            capability_id="selection-credit",
            capability_version_id="cv:selection",
            source_run_id="producer",
            target_run_id="receiptless",
            accepted=True,
            producer=producer,
        )
    with feedback._conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM influence_edges").fetchone()[0] == 0


def test_selected_builtin_pair_is_not_independent_instrumentation(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    feedback.record_run(
        "selection:builtin",
        "owner/repo#23",
        "implement",
        "codex",
        capability_ids=["role-triage", "offload"],
        capability_version_ids=["cv:triage", "cv:offload"],
        routing_metadata={"selected_capability_id": "role-triage"},
    )
    with feedback._conn() as conn:
        credited = conn.execute(
            "SELECT capability_id FROM influence_edges WHERE accepted=1"
        ).fetchall()
    assert credited == [("offload",)]
