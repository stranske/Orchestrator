import ast
import json
import pathlib
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

import capabilities
import capability_lifecycle
import env_prereq
import feedback


@pytest.fixture
def active_capability_fixture():
    cap = capabilities._blank_capability("active-fixture")
    cap.update(
        {
            "status": "active",
            "owner": "orchestrator",
            "matcher": {"kind": "task_type", "equals": "implement"},
            "entrypoint": "worker.py",
            "trigger_cadence": "per dispatch",
            "output_artifact": "result.json",
            "downstream_consumer": "outcomes.py",
            "learning_sink": "feedback.outcomes",
            "activation_evidence": {
                probe: {
                    "passed": True,
                    "checked_at": 100,
                    "ref": f"fixture:{probe}",
                }
                for probe in capabilities.ACTIVE_PROBES
            },
            "last_invocation": 100,
            "last_match": 99,
            "last_success": 100,
            "outcome_links": ["run-1"],
            "expiry": int(time.time()) + 3600,
            "kill_switch": "ORCH_FIXTURE=0",
            "rollback": {"transition": "retired"},
        }
    )
    return cap


def test_active_requires_entrypoint(active_capability_fixture):
    capabilities.validate_capability(active_capability_fixture)
    active_capability_fixture["entrypoint"] = None
    with pytest.raises(AssertionError, match="active capability missing entrypoint"):
        capabilities.validate_capability(active_capability_fixture)


def test_conservative_migration_does_not_infer_activation(tmp_path):
    features = tmp_path / "features.json"
    ledger = tmp_path / "capabilities.json"
    features.write_text(
        json.dumps(
            {
                "old-feature": {
                    "problem": "legacy",
                    "maturity": "hardened",
                    "module": "old.py",
                }
            }
        )
    )
    result = capabilities.migrate_features_to_capabilities(features, ledger, now=100)
    migrated = result["capabilities"]
    assert migrated["old-feature"]["status"] == "generated"
    assert migrated["old-feature"]["last_match"] is None
    assert migrated["old-feature"]["last_invocation"] is None
    assert migrated["old-feature"]["last_success"] is None
    assert migrated["old-feature"]["outcome_links"] == []
    assert all(cap["status"] != "active" for cap in migrated.values())
    assert migrated["range-lane-rollout"]["status"] == "canary"
    assert (
        migrated["range-lane-rollout"]["flags_defaults"]["orchestrate_default"][
            "ORCH_RANGE_LANE_ROLLOUT"
        ]
        == "0"  # the daily slot was retired 2026-12-23
    )
    assert migrated["range-lane-rollout"]["next_transition"] == "retired"
    assert migrated["range-lane-rollout"]["expiry"] > 100


def test_module_adoption_records_lineage_once_and_refuses_drift(tmp_path):
    ledger = tmp_path / "capabilities.json"
    source = tmp_path / "runner.py"
    source.write_text("def run():\n    return 'one'\n", encoding="utf-8")
    adopted = capabilities._blank_capability("module-fixture")
    adopted.update({"entrypoint": "runner.py:run", "status": "wired"})
    missing = capabilities._blank_capability("missing-source")
    missing.update({"entrypoint": "missing.py:run", "status": "wired"})
    capabilities.save({"module-fixture": adopted, "missing-source": missing}, ledger)

    first = capabilities.adopt_module_version(
        "module-fixture", path=ledger, root=tmp_path, timestamp=7
    )
    assert first == {
        "capability_id": "module-fixture",
        "adopted": True,
        "capability_version_id": first["capability_version_id"],
        "sources": ["runner.py"],
    }
    assert capabilities.adopt_module_version("missing-source", path=ledger, root=tmp_path)[
        "reason"
    ].startswith("entrypoint does not resolve")

    source.write_text("def run():\n    return 'two'\n", encoding="utf-8")
    drift = capabilities.adopt_module_version("module-fixture", path=ledger, root=tmp_path)
    assert drift["adopted"] is False and drift["reason"] == "version_drift"
    assert drift["current_version_id"] == first["capability_version_id"]


def test_routing_requires_a_matching_active_version_and_uses_the_best_prior():
    def capability(capability_id, **updates):
        row = capabilities._blank_capability(capability_id)
        row.update(
            {
                "status": "active",
                "matcher": {"field": "task_type", "value": "implement"},
                "capability_version_id": f"version:{capability_id}",
                "artifact_hash": f"hash:{capability_id}",
                "lifecycle_policy_hash": f"policy:{capability_id}",
                "routing_prior": {"posterior": 0.5},
                **updates,
            }
        )
        return row

    decision = capabilities.capability_routing_decision(
        {"task_type": "implement"},
        capabilities_by_id={
            "lower": capability("lower"),
            "higher": capability("higher", routing_prior={"posterior": 0.9}),
            "rolling-back": capability("rolling-back", rollback_pending=True),
            "unversioned": capability("unversioned", artifact_hash=None),
            "wrong-task": capability(
                "wrong-task", matcher={"field": "task_type", "value": "review"}
            ),
        },
        seed=23,
    )
    assert decision["selected_capability_id"] == "higher"
    assert decision["eligible_capability_ids"] == ["higher", "lower"]
    assert decision["rejection_reasons"] == {
        "rolling-back": ["rollback_pending"],
        "unversioned": ["immutable_lineage_missing"],
        "wrong-task": ["task_type_mismatch"],
    }


def test_unknown_heartbeat_fails_closed(tmp_path):
    ledger = tmp_path / "capabilities.json"
    capabilities.save({}, ledger)
    with pytest.raises(ValueError, match="unknown capability"):
        capabilities.heartbeat("missing", "match", path=ledger)
    assert json.loads(ledger.read_text())["capabilities"] == {}


def test_concurrent_heartbeats_retain_every_event(tmp_path):
    ledger = tmp_path / "capabilities.json"
    cap = capabilities._blank_capability("concurrent")
    cap.update({"status": "wired", "entrypoint": "worker.py"})
    capabilities.register("concurrent", cap, ledger)

    def record(index):
        capabilities.heartbeat(
            "concurrent",
            "match",
            ref=f"subject-{index}",
            timestamp=index + 1,
            path=ledger,
        )

    with ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(record, range(40)))
    stored = capabilities.load(ledger)
    events = [e for e in stored["concurrent"]["event_history"] if e["type"] == "match"]
    assert len(events) == 40
    assert {e["ref"] for e in events} == {f"subject-{i}" for i in range(40)}


def test_expiry_persists_retirement_and_history(tmp_path):
    ledger = tmp_path / "capabilities.json"
    cap = capabilities._blank_capability("expiring")
    cap.update(
        {
            "status": "canary",
            "expiry": 100,
            "rollback": {"transition": "shadow"},
        }
    )
    capabilities.save({"expiring": cap}, ledger)
    assert capabilities.sweep(ledger, now=100) == ["expiring"]
    raw = json.loads(ledger.read_text())["capabilities"]["expiring"]
    assert raw["status"] == "retired"
    assert raw["event_history"][-1]["to"] == "retired"


def test_expiry_retires_wired_candidates(tmp_path):
    ledger = tmp_path / "capabilities.json"
    cap = capabilities._blank_capability("wired-expiring")
    cap.update({"status": "wired", "expiry": 100, "next_transition": "retired"})
    capabilities.save({"wired-expiring": cap}, ledger)
    assert capabilities.sweep(ledger, now=100) == ["wired-expiring"]
    assert capabilities.load(ledger)["wired-expiring"]["status"] == "retired"


def test_illegal_transition_is_rejected(tmp_path):
    ledger = tmp_path / "capabilities.json"
    cap = capabilities._blank_capability("candidate")
    capabilities.save({"candidate": cap}, ledger)
    with pytest.raises(ValueError, match="illegal capability transition"):
        capabilities.transition("candidate", "active", reason="skip gates", path=ledger)


def test_outcome_event_creates_durable_edge(tmp_path):
    ledger = tmp_path / "capabilities.json"
    cap = capabilities._blank_capability("wired")
    cap.update({"status": "wired", "entrypoint": "worker.py"})
    capabilities.save({"wired": cap}, ledger)
    capabilities.heartbeat("wired", "outcome", ref="run-42", path=ledger)
    stored = capabilities.load(ledger)["wired"]
    assert stored["outcome_links"] == ["run-42"]
    assert stored["event_history"][-1]["ref"] == "run-42"


def test_out_of_order_heartbeat_cannot_regress_last_event(tmp_path):
    ledger = tmp_path / "capabilities.json"
    cap = capabilities._blank_capability("ordered")
    capabilities.save({"ordered": cap}, ledger)
    capabilities.heartbeat("ordered", "match", timestamp=200, path=ledger)
    capabilities.heartbeat("ordered", "match", timestamp=100, path=ledger)
    stored = capabilities.load(ledger)["ordered"]
    assert stored["last_match"] == 200
    assert [event["timestamp"] for event in stored["event_history"][-2:]] == [200, 100]


def test_save_rejects_malformed_active_record(tmp_path, active_capability_fixture):
    active_capability_fixture["last_match"] = None
    with pytest.raises(AssertionError, match="active capability missing last_match"):
        capabilities.save(
            {"active-fixture": active_capability_fixture},
            tmp_path / "capabilities.json",
        )


def test_activation_probe_requires_a_durable_reference(tmp_path):
    ledger = tmp_path / "capabilities.json"
    cap = capabilities._blank_capability("probe-fixture")
    cap.update({"status": "canary", "entrypoint": "worker.py"})
    capabilities.save({"probe-fixture": cap}, ledger)
    with pytest.raises(ValueError, match="requires an evidence ref"):
        capabilities.record_probe(
            "probe-fixture", "producer_probe", passed=True, ref="", path=ledger
        )
    capabilities.record_probe(
        "probe-fixture",
        "producer_probe",
        passed=True,
        ref="artifact:producer-check.json",
        timestamp=101,
        path=ledger,
    )
    stored = capabilities.load(ledger)["probe-fixture"]
    assert stored["activation_evidence"]["producer_probe"]["ref"] == (
        "artifact:producer-check.json"
    )


def test_inventory_is_generated_from_ledger(tmp_path):
    ledger = tmp_path / "capabilities.json"
    cap = capabilities._blank_capability("visible")
    capabilities.save({"visible": cap}, ledger)
    text = capabilities.format_inventory(capabilities.summary(ledger))
    assert "Source:" in text
    # No review read: maturity is unmeasured, never a grade (owner decision 2026-12-20).
    assert "| visible | unmeasured | observed |" in text
    assert "maturity: unmeasured" in text


def test_inventory_maturity_is_the_weekly_value_chain_grade(tmp_path, monkeypatch):
    """Owner decision 2026-12-20: state is a position, the monitor's grade is maturity. The
    inventory READS the grade from the weekly switch review; nothing copies it into `status`."""
    ledger = tmp_path / "capabilities.json"
    capabilities.save(
        {
            "lane": {**capabilities._blank_capability("lane"), "status": "generated"},
            "new": {**capabilities._blank_capability("new"), "status": "wired"},
        },
        ledger,
    )
    (tmp_path / capabilities.MATURITY_ARTIFACT).write_text(
        json.dumps(
            {
                "value_chain": {
                    "generated_at": 1_797_811_200,
                    "rows": [{"capability": "lane", "first_break": "works"}],
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    before = ledger.read_bytes()
    maturity = capabilities.maturity_grades(now=1_797_811_200 + 3600)
    text = capabilities.format_inventory(capabilities.summary(ledger, create=False), maturity)
    assert "| lane | works | generated |" in text, text
    assert "| new | not graded | wired |" in text, text
    assert text.rstrip().endswith("ungraded live rows 1"), text
    assert ledger.read_bytes() == before, "reading maturity must not write the ledger"


def test_existing_ledger_reconciles_new_code_declarations(tmp_path):
    ledger = tmp_path / "capabilities.json"
    capabilities.save({}, ledger)
    loaded = capabilities.load(ledger)
    assert set(capabilities.KNOWN_GATES) <= set(loaded)
    # A wired gate row (role-prompt until its 2026-11-28 retirement).
    assert loaded["strategy-experiments"]["status"] == "wired"
    assert loaded["strategy-experiments"]["last_invocation"] is None
    loaded["research-usage-guard"]["notes"] = "stale machine-local dedup claim"
    capabilities.save(loaded, ledger)
    reconciled = capabilities.load(ledger)
    assert (
        reconciled["research-usage-guard"]["notes"]
        == capabilities.KNOWN_GATES["research-usage-guard"]["notes"]
    )


# One row from EACH declaration source that declares a `status`, so a fix that held the lifecycle
# status for only one of the two tables still fails.
# rail-exercise-cadence filled the second slot until its owner retirement (2026-12-20); a retired
# row is terminal on load, so it can no longer show a live status being held.
STATUS_DECLARING = ("route-weights-export", "value-chain-monitor")


def _declaration(cid):
    return capabilities.KNOWN_GATES.get(cid) or capabilities.KNOWN_DECLARATIONS[cid]


def _status_moves(cap):
    return [
        e
        for e in cap["event_history"]
        if e.get("type") == "declaration_reconciled"
        and ("to" in e or "status" in (e.get("changed_fields") or []))
    ]


@pytest.mark.parametrize("status", ["retired", "superseded", "active"])
def test_reconciliation_never_moves_a_lifecycle_status(tmp_path, active_capability_fixture, status):
    """A retired, superseded or active row keeps its status through EVERY reader.

    `_reconcile_known_declarations` promises never to move a lifecycle status, and its guard block
    implements that — but `status` is the first entry of DECLARATION_FIELDS, and the generic rewrite
    loop that runs BEFORE the guard rewrote it unconditionally. So a `transition(..., "retired")`
    was undone by the next writing `load()` (the tick's `capabilities.py --json validate` takes one
    every active tick), and every `load_declared` reader — the activation audit, the firing monitor,
    the advisor, the admission gate — saw the retired row as live. All three views are checked
    because `load_declared` and `load` reconcile separately, and the file is what the next process
    reads.
    """
    assert status == "active" or status in capabilities.NOT_LIVE_STATES, status
    rows = {}
    for cid in STATUS_DECLARING:
        assert _declaration(cid)["status"] != status, f"{cid}: fixture asks for no move"
        if status == "active":
            row = {**json.loads(json.dumps(active_capability_fixture)), "capability_id": cid}
        else:
            row = {**capabilities._blank_capability(cid), "status": status}
        rows[cid] = row
    ledger = tmp_path / "capabilities.json"
    capabilities.save(rows, ledger)
    before = ledger.read_bytes()

    declared = capabilities.load_declared(ledger)
    assert ledger.read_bytes() == before, "load_declared must not write the ledger"
    loaded = capabilities.load(ledger)
    on_disk = json.loads(ledger.read_text())["capabilities"]
    for cid in STATUS_DECLARING:
        for view, caps in (("load_declared", declared), ("load", loaded), ("disk", on_disk)):
            assert caps[cid]["status"] == status, (cid, view, caps[cid]["status"])
            # The row WAS reconciled: the guard held its status, the row was not simply skipped.
            assert caps[cid]["entrypoint"] == _declaration(cid)["entrypoint"], (cid, view)
        assert not _status_moves(on_disk[cid]), (cid, _status_moves(on_disk[cid]))


def test_reconciliation_still_moves_a_non_lifecycle_status(tmp_path):
    """CONTROL for the test above: holding a lifecycle status must not stop status reconciling.

    A row at `validated` whose declaration says `shadow` or `wired` is a declaration that moved in
    code, and carrying that move onto the row is what reconciliation is for. (`validated`, not
    `wired`: every non-gate declaration now declares `wired`, so a `wired` start asks for no move.)
    """
    rows = {}
    for cid in STATUS_DECLARING:
        assert _declaration(cid)["status"] != "validated", f"{cid}: control asks for no move"
        rows[cid] = {**capabilities._blank_capability(cid), "status": "validated"}
    ledger = tmp_path / "capabilities.json"
    capabilities.save(rows, ledger)
    before = ledger.read_bytes()

    declared = capabilities.load_declared(ledger)
    assert ledger.read_bytes() == before, "load_declared must not write the ledger"
    loaded = capabilities.load(ledger)
    on_disk = json.loads(ledger.read_text())["capabilities"]
    for cid in STATUS_DECLARING:
        want = _declaration(cid)["status"]
        for view, caps in (("load_declared", declared), ("load", loaded), ("disk", on_disk)):
            assert caps[cid]["status"] == want, (cid, view, caps[cid]["status"])
        assert _status_moves(on_disk[cid]), (cid, on_disk[cid]["event_history"])


def test_an_expired_gate_row_stays_retired_and_the_ledger_stays_put(tmp_path):
    """The shape every gate row reaches when its GATED_TTL_DAYS window runs out.

    `_expire_in_place` retires the row on the first writing load. The status rewrite then flipped
    it back to its declared status on every later load, and `_expire_in_place` re-retired it in the
    same call: two events and a full-ledger rewrite per load, while `load_declared`, which never
    expires anything, reported the row as live to every reader.
    """
    name = "thompson-hybrid-routing"
    declared_status = capabilities.KNOWN_GATES[name]["status"]
    assert declared_status not in capabilities.NOT_LIVE_STATES, "fixture no longer expires a row"
    ledger = tmp_path / "capabilities.json"
    row = {**capabilities._blank_capability(name), "status": declared_status, "expiry": 100}
    capabilities.save({name: row}, ledger)
    assert capabilities.load(ledger)[name]["status"] == "retired"
    settled = ledger.read_bytes()
    events = len(json.loads(settled)["capabilities"][name]["event_history"])

    assert capabilities.load_declared(ledger)[name]["status"] == "retired"
    assert capabilities.load(ledger)[name]["status"] == "retired"
    after = json.loads(ledger.read_text())["capabilities"][name]["event_history"]
    assert len(after) == events, after[events:]
    assert ledger.read_bytes() == settled, "a load with nothing to change rewrote the ledger"


def _status_moves_since(cap, index):
    return _status_moves({"event_history": cap["event_history"][index:]})


@pytest.mark.parametrize("name", ["role-triage", "strategy-experiments"])
def test_a_causal_promotion_past_the_declaration_survives_reconciliation(
    tmp_path, monkeypatch, name
):
    """The daily causal reconcile's promotion must outlive the tick's next writing load.

    `reconcile_causal_lifecycle` promotes a row on a joined terminal outcome (wired -> shadow ->
    exercised), and the tick's `capabilities.py --json validate` takes a writing `load()` on every
    active tick. Reconciliation moved every live, non-active row TO its declared status, so the
    promotion was reset within the hour: `role-triage` (declared `shadow`) went to `exercised` and
    back 26 times. A `wired` gate covers the two-step promotion (`strategy-experiments` since
    `role-prompt`, which this used, was retired on 2026-11-28). The row is built
    the way the live one was: gate registration by `load()`, module lineage, one real Brain episode.
    """
    declared = capabilities.KNOWN_GATES[name]["status"]
    assert declared in ("wired", "shadow"), f"{name}: no causal promotion passes {declared}"
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    ledger = tmp_path / "capabilities.json"
    capabilities.save({}, ledger)
    assert capabilities.load(ledger)[name]["status"] == declared
    version = capabilities.adopt_module_version(name, path=ledger)["capability_version_id"]
    run_id = f"work:{name}"
    feedback.record_run(
        run_id,
        f"owner/repo#{name}",
        "implement",
        "codex",
        routing_metadata={"subject_id": f"subject:{name}"},
    )
    feedback.record_capability_consumption(
        capability_id=name,
        capability_version_id=version,
        source_run_id=f"capability-output:{name}",
        target_run_id=run_id,
        accepted=True,
        producer="test",
        receipt_ref="fixture:consumed-output",
    )
    feedback.record_outcome(run_id, adjudicated_verdict="PASS", merged=True, durability="durable")

    # The promotion itself, or everything below proves nothing.
    assert capabilities.reconcile_causal_lifecycle(name, path=ledger)["status"] == "exercised"
    promoted = len(json.loads(ledger.read_text())["capabilities"][name]["event_history"])
    before = ledger.read_bytes()

    declared_view = capabilities.load_declared(ledger)
    assert ledger.read_bytes() == before, "load_declared must not write the ledger"
    loaded = capabilities.load(ledger)
    on_disk = json.loads(ledger.read_text())["capabilities"]
    for view, caps in (("load_declared", declared_view), ("load", loaded), ("disk", on_disk)):
        assert caps[name]["status"] == "exercised", (name, view, caps[name]["status"])
    assert not _status_moves_since(on_disk[name], promoted), on_disk[name]["event_history"][-3:]
    assert ledger.read_bytes() == before, "a load with nothing to change rewrote the ledger"

    # ...which is what makes the next rung reachable: `start_canary` accepts only `exercised`.
    capability_lifecycle.start_canary(name, ledger_path=ledger, evidence_ref="test:joined-shadow")
    assert capabilities.load_declared(ledger)[name]["status"] == "canary"
    assert capabilities.load(ledger)[name]["status"] == "canary"


# How a row came to sit at `shadow`, above a `wired` declaration, and where reconciliation leaves it.
ABOVE_THE_DECLARATION = {
    # A lifecycle decision, recorded with its evidence: the row keeps it.
    "transition": ([{"type": "transition", "from": "wired", "to": "shadow"}], "shadow"),
    # Seeded by registration under an earlier, higher declaration (live-keepalive-supervisor's
    # shape when its declaration was corrected to `wired`): the declaration's own placement.
    "registration": ([{"type": "gate_registered"}], "wired"),
    # Lifted there by reconciliation to an earlier declaration, since lowered.
    "reconciliation": (
        [{"type": "declaration_reconciled", "from": "wired", "to": "shadow"}],
        "wired",
    ),
    # No event explains it: typed into the ledger by hand.
    "unrecorded": ([], "wired"),
    # The newest transition went somewhere else, so it does not explain this status either.
    "stale_transition": ([{"type": "transition", "from": "shadow", "to": "exercised"}], "wired"),
}


@pytest.mark.parametrize("placed_by", sorted(ABOVE_THE_DECLARATION))
def test_above_its_declaration_a_row_keeps_only_what_a_transition_gave_it(tmp_path, placed_by):
    """Above the floor, the status belongs to whatever put it there.

    A transition is the lifecycle's decision and stands. Anything else (registration, an earlier
    declaration, a hand edit) was only ever a declaration's placement, so a lowered declaration
    takes it down with it, on every reader and on disk.
    """
    name = "strategy-experiments"  # a wired gate; role-prompt until its 2026-11-28 retirement
    assert capabilities.KNOWN_GATES[name]["status"] == "wired", "fixture: shadow is no longer above"
    events, want = ABOVE_THE_DECLARATION[placed_by]
    ledger = tmp_path / "capabilities.json"
    capabilities.save({}, ledger)
    rows = capabilities.load(ledger)
    rows[name]["status"] = "shadow"
    rows[name]["event_history"] = [{"timestamp": 100, **event} for event in events]
    capabilities.save(rows, ledger)
    before = ledger.read_bytes()

    declared = capabilities.load_declared(ledger)
    assert ledger.read_bytes() == before, "load_declared must not write the ledger"
    loaded = capabilities.load(ledger)
    on_disk = json.loads(ledger.read_text())["capabilities"]
    for view, caps in (("load_declared", declared), ("load", loaded), ("disk", on_disk)):
        assert caps[name]["status"] == want, (placed_by, view, caps[name]["status"])
    moves = _status_moves_since(on_disk[name], len(events))
    if want == "shadow":
        assert not moves, moves
        assert ledger.read_bytes() == before, "a load with nothing to change rewrote the ledger"
    else:
        reasons = [move["reason"] for move in moves if "reason" in move]
        assert reasons == ["placed by a declaration, not a lifecycle transition"], moves


def test_a_row_a_transition_left_below_its_declaration_is_lifted_to_it(tmp_path):
    """The floor half of the rule: below its declaration, a row is lifted whoever put it there.

    Reviving a retired row is a transition to `observed`, below every declaration, and the next
    load applying the declared status is how a revived row gets back (PR #360). A rule that only
    asked WHO set the status would leave it at `observed`, where nothing promotes a declared row.
    """
    name = "role-triage"
    declared = capabilities.KNOWN_GATES[name]["status"]
    ledger = tmp_path / "capabilities.json"
    capabilities.save({}, ledger)
    capabilities.load(ledger)
    capabilities.transition(name, "retired", reason="test: retire", path=ledger)
    # Reviving a decision-retired gate row is itself a decision: it needs an evidence ref.
    capabilities.transition(
        name, "observed", reason="test: revive", evidence_refs=["test:revive"], path=ledger
    )
    revived = len(json.loads(ledger.read_text())["capabilities"][name]["event_history"])

    assert capabilities.load_declared(ledger)[name]["status"] == declared
    assert capabilities.load(ledger)[name]["status"] == declared
    on_disk = json.loads(ledger.read_text())["capabilities"][name]
    assert on_disk["status"] == declared, on_disk["status"]
    reasons = [move["reason"] for move in _status_moves_since(on_disk, revived) if "reason" in move]
    assert reasons == ["below the declared status"], on_disk["event_history"][revived:]


def test_health69_retirement_preserves_existing_evidence(tmp_path):
    name = "capability:reference-sync-hygiene-test-gate"
    ledger = tmp_path / "capabilities.json"
    capabilities.save({}, ledger)
    assert name not in capabilities.load(ledger)

    capabilities.register(name, {"status": "shadow"}, path=ledger)
    capabilities.heartbeat(name, "invocation", timestamp=100, path=ledger)
    original = capabilities.load(ledger, create=False)[name]
    before = ledger.read_bytes()

    projected = capabilities.load_declared(ledger)[name]
    assert projected["status"] == "retired"
    assert ledger.read_bytes() == before

    retired = capabilities.load(ledger)[name]
    history = retired["event_history"]
    assert history[: len(original["event_history"])] == original["event_history"]
    transitions = [event for event in history if event["type"] == "transition"]
    assert len(transitions) == 1
    assert transitions[0]["from"] == "shadow"
    assert transitions[0]["to"] == "retired"
    assert transitions[0]["evidence_refs"] == ["github-actions:stranske/Workflows:45245061934:1"]
    assert retired["last_invocation"] == original["last_invocation"]

    persisted = ledger.read_bytes()
    assert capabilities.load(ledger)[name] == retired
    assert ledger.read_bytes() == persisted


def test_liveness_classifications_use_capability_events():
    base = capabilities._blank_capability("fixture")

    gated = {**base, "status": "wired", "gate_reason": "flag off"}
    assert capabilities.classify_liveness(gated, now=100) == "deliberately_gated"

    assert capabilities.classify_liveness(base, now=100) == "no_matching_work"

    matched = {**base, "status": "wired", "last_match": 90}
    assert capabilities.classify_liveness(matched, now=100) == "matched_not_invoked"

    invoked = {**matched, "last_invocation": 95}
    assert capabilities.classify_liveness(invoked, now=100) == "invoked_without_outcomes"

    dry = {
        **invoked,
        "last_success": 96,
        "outcome_links": ["run-1"],
        "event_history": [{"type": "outcome", "timestamp": 96, "ref": "run-1"}],
    }
    assert capabilities.classify_liveness(dry, now=100) == "wired_but_dry"

    # A FRESH INVOCATION MUST NOT RE-LATCH THE MEASUREMENT-GAP LABEL. This assertion used to
    # demand "invoked_without_outcomes" here, encoding the latched-metric bug that
    # classify_liveness deliberately fixed: outcomes legitimately lag invocations (a run has to
    # merge, then survive a durability window), so "newest invocation is newer than newest
    # outcome" was unescapable for anything invoked often -- role-triage runs ~98x/week and stayed
    # flagged as a measurement gap while holding 12 linked terminal outcomes. Presence of outcome
    # evidence decides, not its recency. Do not restore the old expectation; fix the code's comment
    # first if you think this is wrong.
    reinvoked = {**dry, "last_invocation": 99}
    assert capabilities.classify_liveness(reinvoked, now=100) == "wired_but_dry"

    # ...and the same shape with the outcome evidence REMOVED is still a genuine gap, so the fix
    # did not simply delete the class.
    no_outcome_evidence = {
        **reinvoked,
        "outcome_links": [],
        "event_history": [],
        "last_success": None,
    }
    assert (
        capabilities.classify_liveness(no_outcome_evidence, now=100) == "invoked_without_outcomes"
    )

    gated_but_broken = {**gated, "last_match": 90}
    assert capabilities.classify_liveness(gated_but_broken, now=100) == "matched_not_invoked"

    stale = {**dry, "status": "active", "last_success": 1}
    assert capabilities.classify_liveness(stale, now=20 * 86400) == "stale_active"


def test_gate_blocks_execution_is_opt_in_and_narrow():
    """A gate that blocks the DELIVERING path is not a measurement gap — but only when declared.

    16 of 39 ledger capabilities carry a `gate_reason`. Simply checking `deliberately_gated` before
    `invoked_without_outcomes` would reclassify all of them, including `issue-readiness`, whose gate
    covered only its label WRITES while `classify_issue` ran every day and influenced what the
    opener picked. So the rule is opt-in: absent the declaration, behaviour is unchanged.
    """
    base = capabilities._blank_capability("gated-fixture")
    base.update(
        {
            "status": "shadow",
            "gate_reason": "switch is off",
            "last_invocation": 95,
            "last_match": 90,
            "event_history": [],
        }
    )

    # Undeclared: still a measurement question, exactly as before.
    assert capabilities.classify_liveness(base, now=100) == "invoked_without_outcomes"
    # Declared: the honest answer is that it cannot run at all.
    assert (
        capabilities.classify_liveness({**base, "gate_blocks_execution": True}, now=100)
        == "deliberately_gated"
    )
    # The flag alone is not enough — it needs a real gate and a gateable status.
    assert (
        capabilities.classify_liveness(
            {**base, "gate_blocks_execution": True, "gate_reason": None}, now=100
        )
        == "invoked_without_outcomes"
    )

    # From here the check reads the LIVE ledger, which is machine-local state: `issue-readiness`
    # is registered by running the system, not by checking out the tree, so on a machine that has
    # never run it there is nothing to classify. Skip with the row named — never silently pass.
    env_prereq.require(
        env_prereq.ledger_rows_absent(
            "thompson-hybrid-routing", "range-lane-rollout", "issue-readiness", "role-triage"
        )
    )

    # `load_declared`, not `load(create=False)`: `gate_blocks_execution` is a DECLARATION-owned
    # field, so a raw read answers with whatever is on disk at that instant. Both of these rows had
    # it reconciled mid-suite on 2026-08-21 (08:15:07), which is how this file produced a red that
    # vanished on re-run. See capabilities.load_declared.
    ledger = capabilities.load_declared(capabilities.REG)
    # The two capabilities whose gate blocks the delivering path, and nothing else.
    #
    # `issue-readiness` is DELIBERATELY NOT in this set, and was removed from the expectation on
    # 2026-08-22 after it had been failing against the live ledger: its gate then covered only its
    # LABEL WRITES while the assessment ran every day, so marking it gate-blocking would have
    # reclassified a capability that genuinely delivered. The test asserted the mechanism's inverse;
    # the ledger was right. Since 2026-09-15 the whole step is retired by default
    # (cadence_registry `retired`), and it STILL stays out: capabilities.py's comment at the
    # gate_blocks_execution check says why — `deliberately_gated` would hand a retirement advice
    # about gate readiness that describes work which does not exist.
    #
    # Membership is pinned on purpose. `gate_blocks_execution` suppresses the
    # `invoked_without_outcomes` measurement question, so a capability acquiring it silently stops
    # being asked whether its outcomes link — that must require a visible test change.
    declared = {k for k, v in ledger.items() if v.get("gate_blocks_execution")}
    # `range-lane-rollout` left this set on 2026-12-06: the owner turned its switch on and its
    # trial window is removed, so its delivering path runs daily and silence must be measured.
    # `thompson-hybrid-routing` left it on 2026-12-08: the owner chose ORCH_EXPLORATION_MODE=balanced,
    # so Thompson takes its share of exploration draws and its silence must be measured too.
    assert declared == set(), declared
    # NARROWNESS: `role-triage` is gated too and must not be swept up — it runs constantly and
    # holds real outcome evidence, so this rule must leave it alone.
    triage = ledger["role-triage"]
    assert triage.get("gate_reason") and not triage.get("gate_blocks_execution"), triage
    assert triage.get("outcome_links"), "control case lost its evidence; pick another"
    # LAST, behind its own prerequisite, because only this half needs the two rows to be LIVE. Both
    # are KNOWN_GATES rows that retire when their GATED_TTL_DAYS window runs out on this machine's
    # clock, and a retired row classifies as `retired` by design. Everything above reads
    # declaration-owned fields and measured evidence, which a retirement does not change.
    env_prereq.require(
        env_prereq.ledger_rows_not_live("thompson-hybrid-routing", "range-lane-rollout")
    )
    for cid in declared:
        assert capabilities.classify_liveness(ledger[cid]) == "deliberately_gated", cid


def test_evidence_gate_kind_is_not_blanket_observer():
    """The fix for one mislabeled capability must not hide the next real gap.

    `live-keepalive-supervisor` and `redirect-apply-bootstrap` both declared
    `matcher.kind == "evidence_gate"`, and they are opposites: the supervisor plans and reports
    ("no live action"), while the bootstrap applies a redirect plan that dispatches a run which
    terminates. So the kind does NOT carry observer-ness, and adding it to
    OBSERVER_MATCHER_KINDS — the cheap way to clear a measurement gap — would permanently excuse a
    capability that is supposed to produce outcomes. The supervisor was fixed by correcting its
    matcher to the cadence step that actually triggers it, not by widening the set.
    """
    assert "evidence_gate" not in capabilities.OBSERVER_MATCHER_KINDS
    # THE RACE THIS AVOIDS, once measured: on 2026-08-21 this test failed once inside a verify.py
    # run and passed on every re-run. `matcher` is declaration-owned, and the supervisor's was still
    # the old `evidence_gate` on disk when the suite read it — reconciliation rewrote it to
    # `tick_phase` at 08:07:28, mid-suite (the row's own `declaration_reconciled` event records it).
    # A raw `create=False` read asks "which side of that write did I land on?"; this asks the
    # question the test actually means, and still writes nothing.
    #
    # `observing` is a verdict about RECORDED HISTORY: a supervisor row that has never been
    # invoked on this machine classifies `deliberately_gated`, correctly. So the prerequisite is
    # the invocation history, and its absence is named rather than asserted around.
    env_prereq.require(
        env_prereq.ledger_rows_absent("live-keepalive-supervisor", "redirect-apply-bootstrap"),
        env_prereq.ledger_invocation_history_absent("live-keepalive-supervisor"),
    )
    ledger = capabilities.load_declared(capabilities.REG)

    supervisor = ledger["live-keepalive-supervisor"]
    assert supervisor["matcher"]["kind"] == "tick_phase", supervisor["matcher"]
    assert capabilities.is_observer(supervisor)

    # ...and the delivering sibling must still be answerable for an outcome.
    bootstrap = ledger["redirect-apply-bootstrap"]
    assert not capabilities.is_observer(bootstrap), bootstrap["matcher"]
    advice = capabilities.unblock(bootstrap, liveness="invoked_without_outcomes")
    assert "MEASUREMENT gap" in advice["action"], advice

    # LAST, behind its own prerequisite: `observing` is a verdict about a LIVE row, and the
    # supervisor is a KNOWN_GATES row that retires when its GATED_TTL_DAYS window runs out on this
    # machine's clock. Its matcher and the sibling's answerability above do not depend on that.
    env_prereq.require(env_prereq.ledger_rows_not_live("live-keepalive-supervisor"))
    assert capabilities.classify_liveness(supervisor) == "observing", supervisor


def test_matched_not_invoked_yields_to_observers_and_declared_gates():
    """`matched_not_invoked` must not capture the two classes that can never leave it.

    It used to be the FIRST check in `classify_liveness`, above both `observing` and the declared
    `deliberately_gated`, which made it the fourth instance of the unescapable label the comments in
    that function exist to fix. Two classes were captured structurally, not by bad luck:

    * **Observers** are matched by a tick phase, so `last_match` advances every cadence tick while
      `last_invocation` advances only when the phase fires. `last_match > last_invocation` is the
      NORMAL resting state of a healthy observer.
    * **Declared-gated** capabilities cannot be invoked while the switch is off, so every match after
      the gate closed widens the gap permanently — and the row already records why.

    Measured on the live ledger when the order was corrected: **12 of 43 rows** moved, ten observers
    to `observing` and two declared gates to `deliberately_gated`, and NOTHING moved for any other
    reason. So 28% of the ledger held a label whose attached advice ("find out why it did not run")
    described work that could not be done.

    THIS TEST IS SYNTHETIC ON PURPOSE. The two tests that caught the bug in the wild read the live
    ledger, so they skip with a named reason on the empty ledger `ci.yml` bootstraps — which is why
    this was red on every populated machine and green on CI for as long as it existed. A synthetic
    row asks the same question everywhere, and that is the half of the fix that keeps CI honest.

    DELIBERATE BREAK -> REVERT, 2026-08-23: moving the `matched_not_invoked` block back above
    `observing` in capabilities.classify_liveness failed the observer case here, and moving it above
    the declared gate failed the gated case. Reverting restored a byte-identical file.
    """
    # An observer whose tick phase matched more recently than it last fired.
    observer = {
        "status": "wired",
        "matcher": {"kind": "tick_phase", "name": "keepalive-stage2-plan"},
        "last_invocation": 100,
        "last_match": 200,
        "event_history": [],
    }
    assert capabilities.is_observer(observer)
    assert capabilities.classify_liveness(observer, now=300) == "observing", (
        "an observer matched more recently than invoked is at rest, not stuck. tick_phase matching "
        "advances on every cadence tick; demanding an invocation per match is a category error."
    )

    # A declared gate, matching while it cannot possibly run.
    gated = {
        "status": "canary",
        "gate_blocks_execution": True,
        "gate_reason": "bounded live canary auto-reverts after its review date",
        "last_invocation": 100,
        "last_match": 200,
        "event_history": [],
    }
    assert capabilities.classify_liveness(gated, now=300) == "deliberately_gated", (
        "a capability that declared its delivering path is gated cannot be invoked, so a widening "
        "match/invocation gap is the gate working — not a dispatch defect to chase."
    )

    # The real meaning survives: something that SHOULD have been dispatched and was not.
    dispatchable = {
        "status": "wired",
        "matcher": {"kind": "task_type", "name": "implement"},
        "last_invocation": 100,
        "last_match": 200,
        "event_history": [],
    }
    assert not capabilities.is_observer(dispatchable)
    assert capabilities.classify_liveness(dispatchable, now=300) == "matched_not_invoked", (
        "narrowing the check must not empty it: a non-observer, non-gated capability that matched "
        "and did not run is still a real dispatch gap."
    )

    # An undeclared gate is still unchanged — the reorder must not reclassify by inference.
    undeclared = {**gated, "gate_blocks_execution": None}
    assert capabilities.classify_liveness(undeclared, now=300) == "matched_not_invoked", (
        "gate_reason ALONE must not win here. 16 of 39 rows carry one, and several gate only part "
        "of what the capability does — reordering on the weaker signal would silently excuse all "
        "of them."
    )


def test_observers_are_not_a_measurement_gap():
    """A report cannot merge a PR, so demanding a delivery outcome from one is a category error.

    Eight of the sixteen capabilities in the `invoked_without_outcomes` bucket were cadence steps
    and feedback-event recorders: `capability-activation-audit`, `switch-review`, `feedback-store`
    and friends. None can ever produce a merged PR with a durability verdict, so that liveness class
    was a state they could never leave, and the advice attached to it — "fix outcome linkage" —
    described work that does not exist for them. Same shape as asking a transport capability a
    task_type question.

    The classification is DERIVED from `matcher.kind`, which already carries it. `target_kind` does
    not: it reads "module" for 32 of 38 capabilities and says nothing about delivery.
    """
    base = {"status": "wired", "last_invocation": 95, "event_history": []}

    observer = {**base, "matcher": {"kind": "tick_phase", "name": "x"}}
    assert capabilities.is_observer(observer)
    assert capabilities.classify_liveness(observer, now=100) == "observing"

    # ...and the advice must not send anyone chasing linkage that cannot exist.
    advice = capabilities.unblock(observer, liveness="observing")
    assert advice["feed"] is False, advice
    assert "not chase" in advice["action"].lower(), advice
    # And a delivery-linked capability must still get the linkage advice, not the observer's pass.
    delivery_advice = capabilities.unblock(
        {**base, "matcher": {"kind": "transport", "name": "offload"}},
        liveness="invoked_without_outcomes",
    )
    assert "MEASUREMENT gap" in delivery_advice["action"], delivery_advice

    # A DELIVERY-LINKED capability with no outcome is still a real gap — the fix must not swallow it.
    delivery = {**base, "matcher": {"kind": "transport", "name": "offload"}}
    assert not capabilities.is_observer(delivery)
    assert capabilities.classify_liveness(delivery, now=100) == "invoked_without_outcomes"

    # An observer that has never run is not "observing" — absence of a run is not observation.
    never = {**observer, "last_invocation": None}
    assert capabilities.classify_liveness(never, now=100) != "observing"


def test_non_gate_declarations_are_code_seeded_and_read_only(tmp_path):
    """`KNOWN_DECLARATIONS` must reseed stripped rows WITHOUT writing, and must not seed gate machinery.

    The hazard this closes: `kill_switch_category`, `control_point` and `kill_switch_rationale` were
    applied straight to the running instance's `capabilities.json`. That made them machine-local —
    green on the instance where someone typed them, absent on a fresh checkout — so the two tests
    that pinned the kill-switch exemption set could only skip on CI, and the exemption set was never
    actually reviewed anywhere. Declaration-owned means code-owned; this is the same reconciliation
    that already owns `gate_blocks_execution`.

    `KNOWN_GATES` was the wrong home for them. It seeds a status, a GATED_TTL_DAYS expiry and
    `next_transition: retired`, so registering `feedback-store` there would assert an expiry that
    does not exist — the append-only write path is not scheduled to retire. Hence a sibling table
    carrying ONLY declaration-owned fields, consumed by the SAME loop: one mechanism, two sources.
    """
    fields = ("kill_switch_category", "control_point", "kill_switch_rationale")

    # A row that exists but carries none of the declarations — a fresh checkout, or drift.
    stripped = {
        cid: {**capabilities._blank_capability(cid), "status": "observed"}
        for cid in capabilities.KNOWN_DECLARATIONS
    }
    ledger = tmp_path / "capabilities.json"
    capabilities.save(stripped, ledger)
    on_disk = json.loads(ledger.read_text())["capabilities"]
    assert not any(
        f in on_disk[cid] for cid in stripped for f in fields
    ), "fixture was not stripped"

    loaded = capabilities.load_declared(ledger)
    for cid, declared in capabilities.KNOWN_DECLARATIONS.items():
        for field, value in declared.items():
            assert loaded[cid][field] == value, (cid, field, loaded[cid].get(field))

    # READ-ONLY. `load_declared` reconciles in memory; the periodic report and the admission tests
    # both read through it and must never mutate the shared live ledger.
    after = json.loads(ledger.read_text())["capabilities"]
    assert not any(f in after[cid] for cid in stripped for f in fields), "load_declared WROTE"

    # NOT gate machinery: a non-gate declaration must not acquire an expiry or a retirement plan.
    for cid, declared in capabilities.KNOWN_DECLARATIONS.items():
        assert cid not in capabilities.KNOWN_GATES, cid
        assert not (set(declared) - set(capabilities.DECLARATION_FIELDS)), (
            f"{cid} declares non-declaration-owned fields: "
            f"{sorted(set(declared) - set(capabilities.DECLARATION_FIELDS))}"
        )
        assert loaded[cid].get("expires_at") in (None, ""), (cid, loaded[cid].get("expires_at"))

    # And a writing load must reach the same state, so the two paths cannot disagree.
    written = capabilities.load(ledger, create=True)
    for cid, declared in capabilities.KNOWN_DECLARATIONS.items():
        for field, value in declared.items():
            assert written[cid][field] == value, (cid, field)


# THE GENUINE WRITERS the scan below can see, each with the reason it may persist. Keyed by module
# and function, never by line, so a reason survives an edit above it. An entry the scan no longer
# reaches FAILS: a reason that outlives the code it excuses is a prose cache of a decision.
_LIVE_LEDGER_WRITERS = {
    ("capability_matcher_proposals.py", "apply_matchers"): (
        "`--apply` writes proposed matchers into the ledger and saves it; its writing load comes "
        "before the save it exists to make, and a dry run reads with load_declared instead"
    ),
}


def _names_live_ledger(expr: ast.AST, bound: dict, seen: frozenset = frozenset()) -> bool:
    """Can this path expression be the live ledger, `REG`?

    Directly (`REG`, `capabilities.REG`), as a fallback (`path or capabilities.REG`), or through a
    local name or a parameter default that the same function binds to such an expression.
    """
    for node in ast.walk(expr):
        if isinstance(node, ast.Name) and node.id == "REG":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "REG":
            return True
        if isinstance(node, ast.Name) and node.id in bound and node.id not in seen:
            if any(_names_live_ledger(value, bound, seen | {node.id}) for value in bound[node.id]):
                return True
    return False


def _own_nodes(scope: ast.AST):
    """Every node of `scope` outside the functions nested in it, which are scopes of their own."""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            stack.extend(ast.iter_child_nodes(node))


def _writing_live_ledger_loads(source: str) -> list[tuple[int, str]]:
    """(line, function) of each `capabilities.load(...)` in `source` that can WRITE the live ledger.

    `load()` writes unless `create` is the literal False, and the ledger it writes is the live one
    when its path is omitted (the default IS `REG`) or reaches `REG` by any route
    `_names_live_ledger` follows. Parsed, not grepped: a call a formatter splits over three lines is
    still one call, and a string that merely spells one is not a call at all.
    """
    tree = ast.parse(source)
    scopes = [tree]
    scopes += [
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda))
    ]
    found = []
    for scope in scopes:
        name = getattr(scope, "name", "<lambda>" if isinstance(scope, ast.Lambda) else "<module>")
        nodes = list(_own_nodes(scope))
        bound: dict[str, list] = {}
        args = getattr(scope, "args", None)
        if isinstance(args, ast.arguments):
            positional = [*args.posonlyargs, *args.args]
            defaulted = positional[len(positional) - len(args.defaults) :]
            for arg, default in [
                *zip(defaulted, args.defaults),
                *zip(args.kwonlyargs, args.kw_defaults),
            ]:
                if default is not None:
                    bound.setdefault(arg.arg, []).append(default)
        for node in nodes:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        bound.setdefault(target.id, []).append(node.value)
            elif isinstance(node, (ast.AnnAssign, ast.NamedExpr)) and node.value is not None:
                if isinstance(node.target, ast.Name):
                    bound.setdefault(node.target.id, []).append(node.value)
        for node in nodes:
            func = getattr(node, "func", None)
            if not (
                isinstance(node, ast.Call)
                and isinstance(func, ast.Attribute)
                and func.attr == "load"
                and isinstance(func.value, ast.Name)
                and func.value.id == "capabilities"
            ):
                continue
            create = next((kw.value for kw in node.keywords if kw.arg == "create"), None)
            if isinstance(create, ast.Constant) and create.value is False:
                continue  # the raw reader: it writes nothing
            path = node.args[0] if node.args else None
            path = next((kw.value for kw in node.keywords if kw.arg == "path"), path)
            if path is None or _names_live_ledger(path, bound):
                found.append((node.lineno, name))
    return sorted(found)


def test_verifying_the_system_never_writes_the_live_ledger():
    """No test, selftest or selftest-bearing module may take a WRITING load of the live ledger.

    `load()` defaults to `create=True`, which RECONCILES AND PERSISTS. Nine test/selftest call sites
    read the live ledger that way — they only ever read, but the write happened anyway whenever the
    code tables and the ledger disagreed. So running `verify.py` mutated
    `$ORCH_STATE_DIR/capabilities.json`, the same file the hourly tick reads.

    That is not theoretical. On 2026-08-22 a deliberate break added `offload` to
    `KNOWN_DECLARATIONS`; the suite's writing load persisted the fake exemption onto the live
    `offload` row, and it survived the revert of the source — reconciliation only rewrites rows the
    code tables still declare, so a row that LEAVES the table keeps whatever was stamped on it. A
    verification run must not be able to do that. `load_declared()` reconciles in memory and writes
    nothing, which is what every one of those readers actually wanted.

    THE SCAN WAS BLIND, and it stayed green while blind, until 2026-09-24. It was a line regex that
    needed `REG` directly after `load(`, so it could not see `load(path or capabilities.REG)` — ten
    sites in seven selftest-bearing modules, one of them the admission gate verify.py runs on every
    PR — nor a bare `load()`, whose default IS the live ledger (two more), nor a call split across
    lines. And its `test_` branch had matched nothing since the 2026-08-23 move to `src/` +
    `tests/`, because no test file sits beside the modules in either tree. It now parses the source,
    follows a path through a local name or a parameter default, and walks the test directory too.
    """
    # POSITIVE CONTROLS: every spelling that takes a writing load of the live ledger, including the
    # four the regex this replaced could not see. If the detector stops matching one of them, the
    # scan is vacuous for that spelling, and this fails before the scan can report a clean tree.
    for source in (
        "capabilities.load(capabilities.REG)",
        "capabilities.load(REG)",
        "capabilities.load(path or capabilities.REG)",  # the firing monitor's spelling (#337)
        "capabilities.load(\n    path or capabilities.REG\n)",  # ...as a formatter splits it
        "capabilities.load()",  # the default is the live ledger
        "capabilities.load(create=True)",
        "capabilities.load(path or capabilities.REG, create=True)",
        (
            "def f(path=None):\n    ledger = path or capabilities.REG\n"
            "    return capabilities.load(ledger)"
        ),
        "def f(ledger=capabilities.REG):\n    return capabilities.load(ledger)",
    ):
        assert _writing_live_ledger_loads(source), f"the scan cannot see {source!r}"
    # NEGATIVE CONTROLS: the read-only reader, the raw reader, and a path the caller supplies.
    for source in (
        "capabilities.load_declared(capabilities.REG)",
        "capabilities.load_declared(path or capabilities.REG)",
        "capabilities.load(path or capabilities.REG, create=False)",
        "capabilities.load(ledger)",
        "def f(ledger):\n    return capabilities.load(ledger)",
        (
            "def f(tmp_path):\n    ledger = tmp_path / 'capabilities.json'\n"
            "    return capabilities.load(ledger)"
        ),
    ):
        assert not _writing_live_ledger_loads(source), f"the scan flags a safe call: {source!r}"

    import paths

    # Every selftest-bearing MODULE, and every file in the TEST directory: production code may
    # legitimately persist, verification may not. Tests have not lived beside the modules since
    # 2026-08-23 in either tree, which is why the test directory is named rather than globbed for.
    files = [
        path
        for path in sorted(paths.MODULE_DIR.glob("*.py"))
        if "_selftest" in path.read_text(encoding="utf-8", errors="replace")
    ]
    files += sorted(paths.TESTS_DIR.glob("*.py"))
    here = pathlib.Path(__file__).resolve()
    assert here in {path.resolve() for path in files}, "the scan no longer reaches the test files"
    offenders, excused = [], set()
    for path in files:
        text = path.read_text(encoding="utf-8", errors="replace")
        for line, function in _writing_live_ledger_loads(text):
            if (path.name, function) in _LIVE_LEDGER_WRITERS:
                excused.add((path.name, function))
            else:
                offenders.append(f"{path.name}:{line} in {function}()")
    assert not offenders, (
        "verification code takes a writing load of the live ledger. A read uses "
        "load_declared(); a genuine writer goes in _LIVE_LEDGER_WRITERS with the reason it must "
        "persist:\n  " + "\n  ".join(offenders)
    )
    stale = sorted(set(_LIVE_LEDGER_WRITERS) - excused)
    assert (
        not stale
    ), f"a _LIVE_LEDGER_WRITERS entry excuses a load the scan no longer finds: {stale}"


def test_no_tick_producer_runs_above_the_heartbeat_export():
    """A heartbeat-emitting module must not be invoked before heartbeats are switched on.

    `capabilities.production_heartbeat` returns False immediately unless ORCH_CAPABILITY_HEARTBEATS=1
    is in the child's environment, and only orchestrate.sh exports it. Measured 2026-08-22: the
    export sat 19 lines BELOW `frontend_verify.py --doctor`, the frontend-verifier capability's only
    tick caller, and below `capacity.py`. Both reached their heartbeat call and recorded nothing, so
    `frontend-verifier` read `never fired` while working, and `windowed-capacity-policy`'s declared
    cadence ("capacity.build at the top of the tick") was false.

    Reachability could not see this — `capability_activation_audit.heartbeat_reachable` reported
    frontend-verifier `reachable`, correctly, because the CALL is reachable. Enablement is a
    separate question and this is the check that owns it.
    """
    import capability_activation_audit as audit
    import paths

    # POSITIVE CONTROL, on synthetic text, so a parse that finds nothing cannot read as clean.
    control = audit.shell_heartbeat_gate(
        'python3 "$ORCH/early.py" --run\n'
        "export ORCH_CAPABILITY_HEARTBEATS=1\n"
        'python3 "$ORCH/late.py" --run\n'
    )
    assert [m for _, m in control["before"]] == ["early.py"], control
    assert [m for _, m in control["after"]] == ["late.py"], control

    # Also inspect this shipped tick, independent of any incumbent runtime path.
    source_gate = audit.shell_heartbeat_gate((paths.REPO_ROOT / "orchestrate.sh").read_text())
    assert all(module != "route_weights_export.py" for _, module in source_gate["before"])
    assert any(module == "route_weights_export.py" for _, module in source_gate["after"])

    gate = audit.heartbeat_env_gate()
    assert gate["anchor_present"], (
        f"orchestrate.sh no longer carries `{audit.HEARTBEAT_EXPORT_ANCHOR}`; the stored switch "
        "criteria cite that anchor because line numbers rot"
    )
    # BOTH numbers, per the latched-gate runtime rule: zero suppressed means nothing only if the
    # parse actually found invocations to classify.
    assert (
        gate["invocations_after"] > 0
    ), f"parsed no post-export invocations at all, so `suppressed_modules` proves nothing: {gate}"
    assert gate["suppressed_modules"] == [], (
        "these modules emit a capability heartbeat but are invoked above the "
        f"{audit.HEARTBEAT_ENV_FLAG} export, so they record nothing: "
        f"{gate['suppressed_by_driver']}"
    )


def test_usage_and_propensity_headlines_carry_both_accountings(tmp_path, monkeypatch):
    """Two accountings of "did this capability pay off", printed side by side (2026-09-22).

    `capabilities.py usage` prints capabilities with versioned Brain-to-keepalive edges (all time);
    `capability_propensity.report()` separately counts capabilities with a usefulness
    VERDICT (useful/not_useful on a ranked row, over its own 90-day window). Before this test
    neither headline named the OTHER axis, so a reader saw one number and could easily read it as
    the whole picture. Fixture: two capabilities, both scored useful, only one of which also
    carries a Brain outcome edge — the "scored-but-unlinked" case a merged single number would
    hide. Both headlines must show verdicts=2/2 and outcome-links=1/2, never collapsed together.
    """
    import capability_outcome_bridge
    import capability_propensity
    import feedback

    ledger = tmp_path / "capabilities.json"
    rows = {}
    for cid in ("linked", "unlinked"):
        cap = capabilities._blank_capability(cid)
        cap["status"] = "generated"
        cap["capability_version_id"] = f"capability-version:{cid * 16}"[:51]
        cap["matcher"] = {"field": "task_type", "operator": "in", "value": ["testgen"]}
        rows[cid] = cap
    capabilities.save(rows, ledger)
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    feedback.record_run("keepalive:o/r#1:codex", "o/r#1", "implement", "codex", source="keepalive")
    feedback.record_outcome(
        "keepalive:o/r#1:codex", adjudicated_verdict="PASS", merged=True, durability="durable"
    )

    exp = "advice:accountings0001"
    for cid in ("linked", "unlinked"):
        capabilities.heartbeat(cid, "match", ref=exp, path=ledger, idempotency_key=f"m:{cid}")
        deliverable = "o/r#1" if cid == "linked" else None
        capability_propensity.record_trigger(cid, exp, deliverable=deliverable, path=ledger)
        capability_propensity.record_usefulness(
            cid,
            exp,
            useful=True,
            evidence="scored for this fixture",
            provenance=capability_propensity.PROVENANCE_DEFAULT,
            deliverable=deliverable,
            path=ledger,
        )
    index = capability_outcome_bridge._fleet_verdict_index(capabilities.load(ledger, create=False))

    # create=False: a bare `summary()` would auto-register every KNOWN_GATES capability into this
    # fixture ledger (load()'s documented conservative-registration behaviour), which would make
    # this module's "total" drift from capability_propensity's — that module always reads via
    # `load_declared` (the create=False view). Matching it here keeps both denominators equal, as
    # a real ledger's would be once that one-time registration has already run.
    with feedback._conn() as conn:
        assert (
            capability_outcome_bridge.attribute_fleet_deliverable_edges(
                verdict_index=index, conn=conn
            )["attributed"]
            == 1
        )
        report = capabilities.summary(ledger, create=False)
        usage = capabilities.usage_report(report, conn=conn)
        assert usage["capabilities_with_verdict"] == 2, usage
        assert usage["capabilities_with_outcome_link"] == 1, usage
        usage_text = capabilities.format_usage_report(usage)
        assert "verdicts: 2 of 2 capabilities carry a usefulness verdict (ledger)" in usage_text
        assert "outcome links: 1 of 2 carry a Brain outcome edge (lifecycle)" in usage_text

        override = tmp_path / "override-capabilities.json"
        override_rows = {"linked": capabilities.load(ledger, create=False)["linked"]}
        capabilities.save(override_rows, override)
        assert (
            capabilities.usage_report(report, conn=conn, path=override)["capabilities_with_verdict"]
            == 1
        )

        prop_report = capability_propensity.report(path=ledger, conn=conn)
        assert prop_report["capabilities_with_evidence"] == 2, prop_report
        assert prop_report["capabilities_with_outcome_link"] == 1, prop_report
        prop_text = capability_propensity._fmt(prop_report)
        assert "verdicts: 2 of 2 capabilities carry a usefulness verdict (ledger)" in prop_text
        assert "outcome links: 1 of 2 carry a Brain outcome edge (lifecycle)" in prop_text


def _observer_verdict_ledger(tmp_path):
    rows = {}
    for cid, matcher, cadence in (
        ("capability-activation-audit", "tick_phase", "daily"),
        ("capability-firing-monitor", "tick_phase", "weekly capability-firing-monitor"),
        ("capability-propensity", "cli_subcommand", "per advisor call"),
        ("redirect-policy", "lane_event", "per stall"),
        ("issue-readiness", "cli_subcommand", "weekly issue-readiness"),
        ("offload", "task_type", "per task"),
    ):
        cap = capabilities._blank_capability(cid)
        cap.update(status="wired", matcher={"kind": matcher}, trigger_cadence=cadence)
        rows[cid] = cap
    ledger = tmp_path / "capabilities.json"
    capabilities.save(rows, ledger)
    return ledger


def test_record_usefulness_refuses_an_exempt_capability(tmp_path):
    import capability_propensity as cp

    ledger = _observer_verdict_ledger(tmp_path)
    before = ledger.read_bytes()
    for cid, reason in (
        ("capability-activation-audit", "observer"),
        ("capability-firing-monitor", "observer"),
        ("capability-propensity", "observer"),
        ("redirect-policy", "observer"),
        ("issue-readiness", "tick_cadence"),
    ):
        with pytest.raises(ValueError, match=f"{cid}.*{reason}"):
            cp.record_usefulness(
                cid,
                "advice:observer5840001",
                useful=True,
                evidence="a finding changed",
                provenance="machine_observed",
                path=ledger,
            )
        assert ledger.read_bytes() == before
    assert cp.record_usefulness(
        "offload",
        "advice:observer5840001",
        useful=True,
        evidence="review isolated the demonstrated defect",
        provenance="machine_observed",
        path=ledger,
    )
    assert cp.usefulness(path=ledger)["rows"]["offload"]["resolved"] == 1


def test_tick_evidence_records_no_verdict_for_an_observer(tmp_path, monkeypatch):
    import os

    import capability_advisor
    import capability_propensity as cp

    rows = {}
    for cid in ("changed", "unchanged"):
        row = capabilities._blank_capability(cid)
        row.update(status="wired", matcher={"kind": "tick_phase"})
        rows[cid] = row
    ledger = tmp_path / "caps.json"
    capabilities.save(rows, ledger)
    state = tmp_path / "state"
    state.mkdir()
    steps = {cid: {"key": cid, "artifact": f"{cid}.json", "cadence_days": 0} for cid in rows}
    monkeypatch.setattr(cp, "TICK_FINDING_FIELDS", {cid: {"findings": ("id",)} for cid in rows})
    monkeypatch.setitem(
        capability_advisor.SURFACE_BINDINGS,
        cp.TICK_SURFACE,
        {cid: "fixture observer" for cid in rows},
    )
    now = 1_800_000_000
    for cid in rows:
        artifact = state / f"{cid}.json"
        artifact.write_text(json.dumps({"findings": [{"id": "old"}]}))
        os.utime(artifact, (now, now))
    cp.tick_evidence(now=now, state_dir=state, path=ledger, steps=steps)
    for cid in rows:
        artifact = state / f"{cid}.json"
        artifact.write_text(
            json.dumps({"findings": [{"id": "new" if cid == "changed" else "old"}]})
        )
        os.utime(artifact, (now + 1, now + 1))
    out = cp.tick_evidence(now=now + 86400, state_dir=state, path=ledger, steps=steps)
    assert out["verdicts_recorded"] == 0
    evaluated = {r["capability_id"]: r for r in out["evaluated"]}
    assert set(evaluated) == set(rows)
    for cid, row in evaluated.items():
        assert row["reason"] == "verdict_exempt", row
        assert row["graded"] is False
        assert row["report_changed"] is (cid == "changed")
        assert "useful" not in row
        assert row["fingerprint"] and "changed_keys" in row
    assert not any(
        e["type"] == "outcome"
        for cap in capabilities.load_declared(ledger).values()
        for e in cap["event_history"]
    )


def test_usage_report_prints_verdict_na_for_exempt_rows(tmp_path, monkeypatch):
    import os
    import sqlite3

    import capability_propensity as cp

    ledger = _observer_verdict_ledger(tmp_path)
    now = int(time.time())
    observers = (
        "capability-activation-audit",
        "capability-firing-monitor",
        "capability-propensity",
    )
    # Historical noise bypasses the new write refusal, exactly as retained old events do.
    for cid in observers:
        for i, useful in enumerate((True, False)):
            capabilities.heartbeat(
                cid,
                "outcome",
                ref=f"advice:oldobserver584{i}",
                path=ledger,
                timestamp=now - 86400,
                metadata={
                    "useful": useful,
                    "source": "capability_propensity",
                    "verdict_kind": "observer_output_change",
                },
            )

    def outcomes():
        return {
            cid: [e for e in cap["event_history"] if e["type"] == "outcome"]
            for cid, cap in capabilities.load(ledger, create=False).items()
        }

    historical = outcomes()
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setattr(capabilities, "_now", lambda: now)
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "missing.db")
    monkeypatch.delenv("ORCH_TICK_EVIDENCE_DISABLED", raising=False)
    monkeypatch.setenv("ORCH_CAPABILITY_HEARTBEATS", "0")
    # Rehearse baseline, changed findings and identical regeneration against the real tick
    # bindings, cadence artifact names and projections. This is not a live mirror-sync witness.
    for production in range(3):
        finding = "old" if production == 0 else "new"
        reports = {
            "capability-activation-audit": {"by_defect": {"no_heartbeat": [finding]}},
            "capability-firing-monitor": {
                "overdue": [{"capability_id": finding}],
                "regressed": [],
                "never_fired": [],
                "no_cadence_declared": [],
            },
            "capability-propensity": {"capabilities_with_evidence": production},
        }
        for cid, report in reports.items():
            artifact = cp.tick_artifact(cid, state_dir=state)
            assert artifact is not None
            artifact.write_text(json.dumps(report), encoding="utf-8")
            os.utime(artifact, (now, now))
        tick = cp.tick_evidence(now=now, state_dir=state, path=ledger)
        assert tick["verdicts_recorded"] == 0, tick
        # `capability-propensity` is a declared retirement (2026-12-23), so its fresh report is
        # skipped and credited nothing (#1922).
        retired = {r["capability_id"] for r in tick["skipped"] if r["reason"] == "retired"}
        assert retired == {"capability-propensity"}, tick
        live = set(observers) - retired
        assert tick["triggers_recorded"] == len(live), tick
        if production == 0:
            assert {r["capability_id"] for r in tick["baselined"]} == live
        else:
            evaluated = {r["capability_id"]: r for r in tick["evaluated"]}
            assert set(evaluated) == live
            for cid in observers[:2]:
                row = evaluated[cid]
                assert row["reason"] == "verdict_exempt", row
                assert row["report_changed"] is (production == 1)
                assert bool(row["changed_keys"]) is (production == 1)
                assert (row["fingerprint"] != row["previous_fingerprint"]) is (production == 1)
            assert all(not row["graded"] and "useful" not in row for row in evaluated.values())
        assert outcomes() == historical
        now += 7 * 86400

    before = ledger.read_bytes()
    stats = cp.usefulness(path=ledger, now=now)["rows"]
    for cid in observers:
        row = stats[cid]
        assert row["observer_noise"]["useful"] == row["observer_noise"]["not_useful"] == 1
        assert row["resolved"] == row["n_eff"] == row["effective_useful"] == 0
        assert row["usefulness_rate"] is row["weighted_usefulness_rate"] is None
    with sqlite3.connect(":memory:") as conn:
        usage = capabilities.usage_report(
            capabilities.summary(ledger, create=False), now=now, conn=conn
        )
    text = capabilities.format_usage_report(usage)
    for cid in (*observers, "redirect-policy"):
        line = next(line for line in text.splitlines() if line.startswith(f"| {cid} |"))
        assert "verdict n/a (observer); consumer actions unmeasured" in line
        assert "production useful" not in line and "promote it" not in line
    assert "production useful" in next(
        line for line in text.splitlines() if line.startswith("| offload |")
    )
    assert ledger.read_bytes() == before
    assert not (tmp_path / "missing.db").exists()


def test_usage_consumer_actions_reuses_value_chain_accepted_edge_classification(
    tmp_path, monkeypatch
):
    import value_chain_monitor

    ledger = _observer_verdict_ledger(tmp_path)
    now = int(time.time())
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    edges = [
        {"capability_id": "capability-activation-audit", "accepted": 1, "target_mode": "local"},
        {"capability_id": "capability-activation-audit", "accepted": 0, "target_mode": "local"},
        {"capability_id": "offload", "accepted": 1, "target_mode": "local"},
    ]

    def read_brain(db, since, until):
        assert db == feedback.DB_PATH
        assert since == now - value_chain_monitor.WINDOW_DAYS * 86400 and until == now
        return {"edges": edges}

    monkeypatch.setattr(value_chain_monitor, "_brain", read_brain)
    counts = capabilities._consumer_action_counts(now=now, path=ledger)
    assert counts["capability-activation-audit"] == 1
    assert counts["redirect-policy"] == 0
    assert counts["offload"] == 1
    assert not feedback.DB_PATH.exists()


def test_exempt_usage_preserves_invocation_gap_and_renders_no_verdict(tmp_path, monkeypatch):
    ledger = _observer_verdict_ledger(tmp_path)
    monkeypatch.setattr(capabilities, "_fleet_edge_counts", lambda **_: {})
    monkeypatch.setattr(capabilities, "_consumer_action_counts", lambda **_: {})
    monkeypatch.setattr(capabilities, "classify_liveness", lambda *_, **__: "matched_not_invoked")
    usage = capabilities.usage_report(
        capabilities.summary(ledger, create=False), now=100, path=ledger
    )
    row = next(r for r in usage["rows"] if r["capability_id"] == "capability-activation-audit")
    assert row["unblock"]["action"] == "lift the gate, or accept it is deliberately off"
    line = next(
        s
        for s in capabilities.format_usage_report(usage).splitlines()
        if s.startswith("| capability-activation-audit |")
    )
    assert line.split("|")[6].strip() == "n/a"
    assert usage["capabilities_with_production_run_verdict"] == 0


def test_consumer_action_read_failure_is_diagnosed(tmp_path, monkeypatch, caplog):
    import value_chain_monitor

    def fail(*_, **__):
        raise OSError("fixture database unavailable")

    monkeypatch.setattr(value_chain_monitor, "_brain", fail)
    assert capabilities._consumer_action_counts(now=100, path=tmp_path / "ledger") == {}
    assert "consumer-action evidence read failed" in caplog.text
    assert "fixture database unavailable" in caplog.text
