"""Independent demand and first-break regressions, including the real weekly consumer."""

import hashlib
import json
import os
from datetime import datetime, timezone

import pytest

import adversarial
import capabilities
import capability_activation_audit as activation_audit
import capability_admission
import capability_advisor
import feedback
import switch_review
import triage_shadow
import value_chain_monitor as monitor

NOW = 1791183600


@pytest.fixture(autouse=True)
def isolated_adversarial_population(monkeypatch):
    """Value-chain fixtures do not exercise the independent live fleet collector."""
    # The weekly CLI also scans the owner's runtime/log files. That independent
    # exposure report has its own tests and must not read real credentials here.
    monkeypatch.setenv("ORCH_CREDENTIAL_EXPOSURE_SCAN", "0")
    monkeypatch.setattr(
        switch_review,
        "_GH_CALL_RUNNER",
        lambda *args, **kwargs: (False, "", "unmeasured: independent unit-test fixture"),
    )
    disabled = os.environ.get("ORCH_DISABLE_STEPS", "")
    monkeypatch.setenv("ORCH_DISABLE_STEPS", disabled + ",issue-size-quality")
    monkeypatch.setattr(adversarial, "record_shape_measurement", lambda *args, **kw: False)
    monkeypatch.setattr(
        switch_review,
        "adversarial_shape_population",
        lambda **kw: {"status": "unknown", "reason": "unit-test fixture"},
    )
    # Weekly review also reads the live triage journal and launches opener health.
    monkeypatch.setattr(triage_shadow, "summary_line", lambda: "")
    monkeypatch.setattr(switch_review, "fleet_delivery_measures", lambda **kw: {})
    # The 2026-12-10 situation populations read live files (fleet_shapes' facts cache, the
    # dispatcher's capacity ledger); their own tests are tests/test_value_chain_populations.py.
    # Here they are measured-empty, so a fixture's `errors == []` keeps asserting its own readers.
    monkeypatch.setattr(
        monitor,
        "_merged_pr_populations",
        lambda *a, **kw: {
            monitor.ADVERSARIAL_CAPABILITY: {"demand": 0},
            monitor.FRONTEND_CAPABILITY: {"demand": 0},
        },
    )
    monkeypatch.setattr(
        monitor, "_capacity_ledger_runs", lambda *a, **kw: {"start": set(), "complete": set()}
    )
    monkeypatch.setattr(
        monitor,
        "_corpus_review_population",
        lambda *a, **kw: {
            "demand": 0,
            "usable": 0,
            "situation_chain": {
                "offered": 0,
                "invocation_count": 0,
                "acted_on": 0,
                "outcome": 0,
                "outcome_success": 0,
            },
        },
    )


# The default row was role-prompt until its 2026-11-28 retirement; a retired row leaves the report.
def ledger(tmp_path, names=("role-triage",)):
    path = tmp_path / "capabilities.json"
    for name in names:
        capabilities.register(name, {"status": "wired"}, path)
    return path


def complete_row(**changes):
    return dict(
        situation_count=2,
        offered=1,
        invocation_count=1,
        usable=1,
        acted_on=1,
        outcome=1,
        outcome_success=1,
        **changes,
    )


def test_unmeasured_demand_never_prints_as_zero(tmp_path):
    section = monitor.report(now=NOW, path=ledger(tmp_path), env={})
    assert section["rows"][0]["situation_count"] is None
    text = "\n".join(monitor.format_lines(section))
    assert "demand unmeasured" in text
    assert "demand 0" not in text
    assert "no_situation" not in text

    path = ledger(tmp_path / "lanes", ("testgen-lane",))
    for probes in ([{"precondition_met": None}], [{}]):
        section = monitor.report(
            now=NOW,
            path=path,
            env={},
            inputs={"precondition_probes": {"testgen-lane": probes}},
        )
        row = section["rows"][0]
        assert row["situation_count"] is None
        assert row["first_break"] is None
        text = "\n".join(monitor.format_lines(section))
        assert "demand unmeasured" in text
        assert "demand 0" not in text
        assert "no_situation" not in text

    for probes in ([], [{"precondition_met": False}]):
        section = monitor.report(
            now=NOW,
            path=path,
            env={},
            inputs={"precondition_probes": {"testgen-lane": probes}},
        )
        row = section["rows"][0]
        assert row["situation_count"] == 0
        assert row["first_break"] == "no_situation"
        assert "demand 0" in "\n".join(monitor.format_lines(section))


def test_first_break_is_the_earliest_failed_step():
    row = complete_row()
    assert monitor.first_break(row) == "works"
    row["outcome_success"] = 0
    assert monitor.first_break(row) == "no_success"
    row["outcome"] = 0
    assert monitor.first_break(row) == "no_outcome"
    row["acted_on"] = 0
    assert monitor.first_break(row) == "not_acted_on"
    row["usable"] = 0
    assert monitor.first_break(row) == "unusable"
    row["invocation_count"] = 0
    assert monitor.first_break(row) == "not_invoked"
    row["offered"] = 0
    assert monitor.first_break(row) == "not_offered"
    row["situation_count"] = 0
    assert monitor.first_break(row) == "no_situation"
    row["situation_count"] = None
    assert monitor.first_break(row) is None


def test_input_off_names_the_flag_for_a_dispatch_lane_dependent_row(tmp_path):
    path = ledger(tmp_path, ("role-triage",))
    row = monitor.report(now=NOW, path=path, env={"ORCH_DISPATCH_LANE": "0"})["rows"][0]
    assert row["input_off"] == ["input_off:ORCH_DISPATCH_LANE"]
    assert row["situation_count"] is None
    assert monitor.report(now=NOW, path=path, env={})["rows"][0]["input_off"] == []
    assert (
        monitor.report(now=NOW, path=path, env={"ORCH_DISPATCH_LANE": "1"})["rows"][0]["input_off"]
        == []
    )


def test_switch_review_prints_one_line_per_live_capability(tmp_path, monkeypatch):
    path = ledger(tmp_path, ("role-adjudicator", "role-triage", "retired-cap"))
    capabilities.transition("retired-cap", "retired", reason="fixture", path=path)
    monkeypatch.setattr(
        switch_review, "switch_states", lambda **kw: {"held_off": [], "on_but_idle": []}
    )
    monkeypatch.setattr(switch_review, "stale_runners", lambda: [])
    monkeypatch.setattr(switch_review, "mirror_drift", lambda: {"status": "ok"})
    monkeypatch.setattr(switch_review, "fleet_gates", lambda **kw: {})
    monkeypatch.setattr(switch_review, "_exploration_gate", lambda: {})
    monkeypatch.setattr(switch_review, "gate_expiry", lambda **kw: {})
    # The firing-regressions section reads `$ORCH_STATE_DIR/capability-firing-monitor.json`, the
    # machine's weekly report: the owner's names role-adjudicator, which then printed twice.
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    rep = switch_review.review(now=NOW, env={}, path=path)
    text = switch_review.format_report(rep)
    assert rep["value_chain"]["total"] == 2
    assert text.count("role-adjudicator:") == 1
    assert text.count("role-triage:") == 1
    assert "retired-cap:" not in text
    assert (
        switch_review.review(now=NOW, env={"ORCH_VALUE_CHAIN_MONITOR": "0"}, path=path)[
            "value_chain"
        ]["disabled"]
        is True
    )


def test_situation_registry_counts_input_not_invocations(tmp_path, monkeypatch):
    with monkeypatch.context() as patch:
        _closer_core_fixture(tmp_path, patch)
    issues = [dict(createdAt="2026-10-01T01:00:00Z", state="OPEN", body="- [ ] task\n" * 12)] * 3
    inputs = {"fleet_issues": issues}
    assert monitor.situation_count("role-triage", inputs) == 3
    assert monitor.situation_count("role-triage", {"fleet_issues": []}) == 0
    assert monitor.situation_count("testgen-lane", {}) is None
    assert (
        monitor.situation_count(
            "testgen-lane",
            {
                "precondition_probes": {
                    "testgen-lane": [
                        {"precondition_met": True},
                        {"precondition_met": None},
                        {"precondition_met": False},
                    ]
                }
            },
        )
        is None
    )
    assert monitor.situation_count("capacity", {"cadence_inputs": {"capacity": 2}}) == 2


def test_persisted_dispute_count_is_independent_of_role_invocation():
    # The situation is the persisted disputes, whatever the adjudicator's own selector recorded.
    selector_event = {
        "payload": {
            "role_ids": ["adjudicator"],
            "result": {
                "disagreement": True,
                "selector_reason_id": "persisted_evidence_disagreement",
                "invoked": False,
            },
        }
    }
    sighted = {"disputes": 290, "completion_events": [selector_event]}
    unsighted = {"disputes": 290, "completion_events": []}
    assert monitor.situation_count("role-adjudicator", sighted) == 290
    assert monitor.situation_count("role-adjudicator", unsighted) == 290
    assert monitor.situation_count("role-adjudicator", {"disputes": 0}) == 0
    assert monitor.situation_count("role-adjudicator", {}) is None
    # An unread population stays unknown even when the selector's events are present.
    assert (
        monitor.situation_count("role-adjudicator", {"completion_events": [selector_event]}) is None
    )


def brain_with_outcomes(tmp_path, monkeypatch, rows, name="brain.db"):
    """A private Brain holding one run and one outcome per (run_id, ts, verifier, adjudicated)."""
    path = tmp_path / name
    monkeypatch.setattr(feedback, "DB_PATH", path)
    with feedback._conn() as conn:
        for run_id, ts, verifier, adjudicated in rows:
            conn.execute(
                "INSERT INTO runs(run_id,ts,target) VALUES (?,?,?)", (run_id, ts, f"o/r#{run_id}")
            )
            conn.execute(
                "INSERT INTO outcomes(run_id,verifier_verdict,adjudicated_verdict,merged) "
                "VALUES (?,?,?,1)",
                (run_id, verifier, adjudicated),
            )
    return path


def test_dispute_count_reads_the_persisted_brain_read_only(tmp_path, monkeypatch):
    inside = NOW - 1000
    disputes = brain_with_outcomes(
        tmp_path,
        monkeypatch,
        [
            ("a", inside, "NON_PASS", "PASS"),
            ("b", inside, "NON_PASS", "PASS"),
            ("c", inside, "PASS", "FAIL"),
            ("agree", inside, "PASS", "PASS"),
            ("old", NOW - 91 * 86400, "NON_PASS", "PASS"),
        ],
    )
    assert monitor._dispute_count(disputes, NOW) == 3
    agreeing = brain_with_outcomes(
        tmp_path, monkeypatch, [("x", inside, "PASS", "PASS")], name="agreeing.db"
    )
    measured_zero = monitor._dispute_count(agreeing, NOW)
    assert measured_zero == 0 and measured_zero is not None
    missing = tmp_path / "missing.db"
    assert monitor._dispute_count(missing, NOW) is None
    assert not missing.exists()


def test_collect_inputs_carries_the_dispute_population_and_names_its_absence(tmp_path, monkeypatch):
    path = brain_with_outcomes(tmp_path, monkeypatch, [("a", NOW - 1000, "NON_PASS", "PASS")])
    gh = lambda args: (True, "", "")  # noqa: E731 - no repository is read
    inputs = monitor.collect_inputs(now=NOW, gh_fn=gh, repos=[], db=path)
    assert inputs["disputes"] == 1
    assert monitor.situation_count("role-adjudicator", inputs) == 1
    assert "dispute population unavailable" not in inputs["errors"]
    gone = monitor.collect_inputs(now=NOW, gh_fn=gh, repos=[], db=tmp_path / "missing.db")
    assert gone["disputes"] is None
    assert "dispute population unavailable" in gone["errors"]
    assert monitor.situation_count("role-adjudicator", gone) is None


def test_missing_brain_is_unknown_and_does_not_create_database(tmp_path):
    path = tmp_path / "missing.db"
    result = monitor._brain(path, NOW - 90 * 86400, NOW)
    assert result["edges"] is None
    assert result["completion_events"] is None
    assert result["errors"]
    assert not path.exists()


def test_generic_row_without_success_signal_reports_usable_unmeasured(tmp_path):
    capability = "generic-probe"
    path = ledger(tmp_path, (capability,))
    capabilities.heartbeat(capability, "invocation", timestamp=NOW, path=path)
    capabilities.heartbeat(capability, "output", ref="report.json", timestamp=NOW, path=path)

    # Measured downstream zeros must not mask the unknown usable step.
    inputs = {"cadence_inputs": {capability: 1}, "edges": []}
    before = path.read_bytes()
    section = monitor.report(now=NOW, path=path, env={}, inputs=inputs)
    row = section["rows"][0]
    assert row["situation_count"] == 1
    assert row["offered"] == 0
    assert row["invocation_count"] == 1
    assert row["usable"] is None
    assert row["acted_on"] == 0
    assert row["outcome"] == 0
    assert row["first_break"] is None
    assert "usable_signal='success'" in row["usable_reason"]
    text = "\n".join(monitor.format_lines(section))
    assert f"usable unmeasured ({row['usable_reason']})" in text
    assert "usable 0;" not in text
    assert "usable None;" not in text
    assert "first_break unmeasured" in text
    assert path.read_bytes() == before

    # The same readable event window measures zero only after an explicit declaration.
    records = capabilities.load(path, create=False)
    records[capability]["usable_signal"] = "success"
    capabilities.save(records, path)
    declared_before = path.read_bytes()
    declared = monitor.report(now=NOW, path=path, env={}, inputs=inputs)
    declared_row = declared["rows"][0]
    assert declared_row["usable"] == 0
    assert declared_row["first_break"] == "unusable"
    assert "usable_reason" not in declared_row
    for field in ("situation_count", "offered", "invocation_count", "acted_on", "outcome"):
        assert declared_row[field] == row[field]
    assert "usable 0;" in "\n".join(monitor.format_lines(declared))
    assert path.read_bytes() == declared_before


@pytest.mark.parametrize("success_count", [0, 1])
@pytest.mark.parametrize("usable_signal", [None, "success"])
def test_generic_row_with_success_signal_counts_only_eligible_successes(
    tmp_path,
    success_count,
    usable_signal,
):
    capability = "generic-probe"
    path = tmp_path / "capabilities.json"
    declaration = {"status": "wired"}
    if usable_signal is not None:
        declaration["usable_signal"] = usable_signal
    capabilities.register(capability, declaration, path)
    capabilities.heartbeat(capability, "invocation", timestamp=NOW, path=path)
    for event in (
        {"timestamp": NOW - monitor.WINDOW_DAYS * 86400 - 1},
        {"timestamp": NOW + 1},
        {"timestamp": NOW, "metadata": {"evidence_provenance": "fixture_observed"}},
        {"timestamp": NOW, "metadata": {"verdict_provenance": "fixture_observed"}},
        {"timestamp": NOW, "metadata": {"evidence_source": "fixture_observed"}},
        {"timestamp": NOW, "metadata": {"evidence_weight": 0}},
        {"timestamp": NOW, "metadata": {"experiment_id": "experiment-1"}},
        {"timestamp": NOW, "ref": "advice:trial"},
    ):
        capabilities.heartbeat(capability, "success", path=path, **event)
    if success_count:
        capabilities.heartbeat(capability, "success", timestamp=NOW, path=path)

    # Excluded successes update the cached timestamp too; it cannot prove usability.
    assert capabilities.load(path, create=False)[capability]["last_success"] == NOW + 1
    before = path.read_bytes()
    inputs = {"cadence_inputs": {capability: 1}}
    section = monitor.report(now=NOW, path=path, env={}, inputs=inputs)
    row = section["rows"][0]
    text = "\n".join(monitor.format_lines(section))
    if usable_signal is None and success_count == 0:
        assert row["usable"] is None
        assert row["first_break"] is None
        assert f"usable unmeasured ({row['usable_reason']})" in text
    else:
        assert row["usable"] == success_count
        assert row["first_break"] == (None if success_count else "unusable")
        assert "usable_reason" not in row
        assert f"usable {success_count};" in text
    assert path.read_bytes() == before


@pytest.mark.parametrize("declared", [False, True])
def test_generic_success_count_includes_both_window_boundaries(tmp_path, declared):
    capability = "generic-probe"
    path = tmp_path / "capabilities.json"
    declaration = {"status": "wired"}
    if declared:
        declaration["usable_signal"] = "success"
    capabilities.register(capability, declaration, path)
    capabilities.heartbeat(capability, "invocation", timestamp=NOW, path=path)
    for stamp in (NOW - monitor.WINDOW_DAYS * 86400, NOW):
        capabilities.heartbeat(capability, "success", timestamp=stamp, path=path)

    section = monitor.report(now=NOW, path=path, env={}, inputs={"cadence_inputs": {capability: 1}})
    row = section["rows"][0]
    assert row["usable"] == 2
    assert "usable_reason" not in row
    assert "usable 2;" in "\n".join(monitor.format_lines(section))


def test_generic_report_does_not_measure_an_unread_ledger(tmp_path):
    path = tmp_path / "capabilities.json"
    assert monitor.report(now=NOW, path=path, env={})["rows"] == []
    assert not path.exists()

    path.write_text("{")
    with pytest.raises(json.JSONDecodeError):
        monitor.report(now=NOW, path=path, env={})


def test_counts_exclude_fixture_trials_and_ungraded_edges(tmp_path):
    path = ledger(tmp_path)
    row = capabilities.load(path, create=False)["role-triage"]
    row["event_history"] = [
        {"timestamp": NOW, "type": "invocation"},
        {"timestamp": NOW, "type": "success"},
        {"timestamp": NOW, "type": "invocation", "ref": "advice:trial"},
        {
            "timestamp": NOW,
            "type": "success",
            "metadata": {"evidence_provenance": "fixture_observed"},
        },
        {"timestamp": NOW - 100 * 86400, "type": "invocation"},
    ]
    capabilities.save({"role-triage": row}, path)
    before = path.read_bytes()
    inputs = {
        "fleet_issues": [],
        "edges": [
            {
                "capability_id": "role-triage",
                "accepted": 1,
                "outcome_verdict": "PASS",
                "durability": "pending",
            },
            {
                "capability_id": "role-triage",
                "accepted": 0,
                "outcome_verdict": "PASS",
                "durability": "durable",
            },
            {
                "capability_id": "role-triage",
                "accepted": 1,
                "outcome_verdict": "PASS",
                "durability": "durable",
                "counterfactual": 1,
            },
        ],
    }
    report = monitor.report(now=NOW, path=path, env={}, inputs=inputs)
    row = report["rows"][0]
    assert row["invocation_count"] == 1
    assert row["usable"] == 1
    assert row["acted_on"] == 1
    assert row["outcome"] == 0
    assert path.read_bytes() == before


def test_fleet_population_paginates_and_rejects_partial_evidence():
    calls = []

    def gh(args):
        calls.append(args[-1])
        is_second = "after:" in args[-1]
        issue = {
            "number": 2 if is_second else 1,
            "createdAt": "2026-10-01T01:00:00Z",
            "body": "",
            "state": "OPEN",
        }
        return (
            True,
            json.dumps(
                {
                    "data": {
                        "repository": {
                            "issues": {
                                "nodes": [issue],
                                "pageInfo": {"hasNextPage": not is_second, "endCursor": "next"},
                            }
                        }
                    }
                }
            ),
            "",
        )

    rows = monitor.fleet_issues(gh, NOW - 90 * 86400, NOW, ["stranske/Orchestrator"])
    assert len(rows) == 2
    assert len(calls) == 4
    assert any("states:OPEN" in q for q in calls)
    assert monitor.fleet_issues(lambda args: (False, "", "inaccessible"), 0, NOW, ["a/b"]) is None

    rate_limited_calls: list[int] = []

    def rate_limited(_args):
        rate_limited_calls.append(1)
        return (False, "", "rate limited")

    big_fleet = [f"org/repo{i}" for i in range(17)]
    assert monitor.fleet_issues(rate_limited, 0, NOW, big_fleet) is None
    assert len(rate_limited_calls) == 1

    success_then_refuse_calls: list[str] = []
    empty_page = json.dumps(
        {
            "data": {
                "repository": {
                    "issues": {
                        "nodes": [],
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            }
        }
    )

    def success_then_refuse(args):
        query = args[-1]
        success_then_refuse_calls.append(query)
        if 'name:"repo1"' in query:
            return (False, "", "refused")
        return (True, empty_page, "")

    assert monitor.fleet_issues(success_then_refuse, 0, NOW, big_fleet) is None
    # repo0: recent + open connections; repo1: first read refused before repo2 starts
    assert len(success_then_refuse_calls) == 3
    assert not any('name:"repo2"' in q for q in success_then_refuse_calls)

    def broken(args):
        return (
            True,
            json.dumps(
                {
                    "data": {
                        "repository": {
                            "issues": {
                                "nodes": [],
                                "pageInfo": {"hasNextPage": True, "endCursor": None},
                            }
                        }
                    }
                }
            ),
            "",
        )

    assert monitor.fleet_issues(broken, 0, NOW, ["a/b"]) is None


def test_new_capability_has_all_nine_admission_parts(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(switch_review, "_gh_call", lambda *a, **k: (False, "", "offline"))
    monkeypatch.setattr(
        activation_audit,
        "_fleet_label_index",
        lambda **kw: {
            "generated_at": 0,
            "repos": {},
            "read_at": {},
            "unread": {},
            "unknown": [],
        },
    )
    # Simulate registration/report work crossing a real second boundary.
    # The caller must count its own invocation without widening explicit historical cutoffs.
    clock = {"now": NOW}
    real_time = switch_review.time

    class ReviewClock:
        def time(self):
            return clock["now"]

        def __getattr__(self, name):
            return getattr(real_time, name)

    monkeypatch.setattr(switch_review, "time", ReviewClock())
    monkeypatch.setattr(capabilities, "_now", lambda: clock["now"])
    monkeypatch.setenv("ORCH_DISABLE_STEPS", "issue-size-quality")
    spec = {
        "capability_id": "value-chain-monitor",
        **capabilities.KNOWN_DECLARATIONS["value-chain-monitor"],
    }
    preflight = capability_admission.preflight(spec)
    assert preflight["ready_to_build"], preflight
    assert preflight["declarable_missing"] == []
    assert set(preflight["checks"]) == {name for name, _ in capability_admission.REQUIREMENTS}
    assert set(preflight["obligations"]) == {
        "caller_exists",
        "heartbeat",
        "fixture",
        "findable",
    }
    assert all(preflight["checks"][name]["ok"] is None for name in preflight["obligations"])
    incomplete = capability_admission.preflight({**spec, "notes": ""})
    assert not incomplete["ready_to_build"], incomplete
    assert "dedup_recorded" in incomplete["declarable_missing"]

    # Exercise the weekly caller as an active tick runs it. The tick's first command is a writing
    # load, which registers the declared row (2026-10-06); the caller itself registers nothing,
    # and must credit the real run and tolerate the next week.
    path = ledger(tmp_path, ("switch-review",))
    monkeypatch.setattr(capabilities, "REG", path)
    register = capabilities.register
    heartbeat = capabilities.heartbeat
    registrations = []
    registered_at_collection = []

    def private_register(capability_id, record):
        registrations.append(capability_id)
        register(capability_id, record, path)

    def private_heartbeat(capability_id, event_type, **kwargs):
        if capability_id == "value-chain-monitor":
            clock["now"] += 1
        kwargs.setdefault("path", path)
        return heartbeat(capability_id, event_type, **kwargs)

    def collect_inputs(**kwargs):
        registered_at_collection.append("value-chain-monitor" in capabilities.load_declared(path))
        return {"fleet_issues": [], "completion_events": [], "edges": []}

    monkeypatch.setattr(capabilities, "register", private_register)
    monkeypatch.setattr(capabilities, "heartbeat", private_heartbeat)
    monkeypatch.setattr(monitor, "collect_inputs", collect_inputs)
    monkeypatch.setattr(
        switch_review, "switch_states", lambda **kw: {"held_off": [], "on_but_idle": []}
    )
    monkeypatch.setattr(switch_review, "stale_runners", lambda: [])
    monkeypatch.setattr(switch_review, "mirror_drift", lambda: {"status": "ok"})
    monkeypatch.setattr(switch_review, "fleet_gates", lambda **kw: {})
    monkeypatch.setattr(switch_review, "_exploration_gate", lambda: {})
    monkeypatch.setattr(switch_review, "gate_expiry", lambda **kw: {})
    monkeypatch.setenv("ORCH_VALUE_CHAIN_MONITOR", "1")
    monkeypatch.setenv("ORCH_CAPABILITY_HEARTBEATS", "0")
    # A report outside production must not register or mutate the private ledger.
    before = path.read_bytes()
    assert switch_review.main(["--env", "process", "--json"]) == 0
    section = json.loads(capsys.readouterr().out)["value_chain"]
    assert not section["errors"], section
    assert all(r["capability"] != "value-chain-monitor" for r in section["rows"])
    assert path.read_bytes() == before
    assert registrations == []

    # The tick's first command, `capabilities.py --json validate`: its writing load seeds the row at
    # the declared status, recording who registered it, and never as active.
    assert capabilities.validate_ledger(path)["valid"]
    seeded = capabilities.load(path, create=False)["value-chain-monitor"]
    assert seeded["status"] == capabilities.KNOWN_DECLARATIONS["value-chain-monitor"]["status"]
    assert [e["type"] for e in seeded["event_history"]] == [capabilities.DECLARED_ROW_EVENT]

    monkeypatch.setenv("ORCH_CAPABILITY_HEARTBEATS", "1")
    for invocation_count in (1, 2):
        assert switch_review.main(["--env", "process", "--json"]) == 0
        section = json.loads(capsys.readouterr().out)["value_chain"]
        assert not section["errors"], section
        monitored = next(r for r in section["rows"] if r["capability"] == "value-chain-monitor")
        assert monitored["invocation_count"] == invocation_count
    assert registrations == [], "the weekly caller registers nothing; the declaration does"
    assert registered_at_collection == [False, True, True]
    events = capabilities.load_declared(path)["value-chain-monitor"]["event_history"]
    assert sum(e["type"] == "invocation" for e in events) == 2
    assert all(e["ref"] == "switch_review.review" for e in events if e["type"] == "invocation")

    report = capability_admission.report(path=path)
    row = next(r for r in report["rows"] if r["capability_id"] == "value-chain-monitor")
    assert row["admitted"], row
    assert "value-chain-monitor" in capability_advisor.SURFACE_BINDINGS["tick"]
    assert "value-chain-monitor" in capability_advisor.SURFACE_BINDINGS["rail-exercise:audit"]
    assert monitor.recurrence_fixture()

    # A historical report remains bounded even after newer live invocations.
    before = path.read_bytes()
    monkeypatch.setenv("ORCH_CAPABILITY_HEARTBEATS", "0")
    historical = switch_review.review(
        now=NOW,
        path=path,
        env={"ORCH_VALUE_CHAIN_MONITOR": "1"},
        value_chain_inputs={"fleet_issues": [], "completion_events": [], "edges": []},
    )
    row = next(
        r for r in historical["value_chain"]["rows"] if r["capability"] == "value-chain-monitor"
    )
    assert row["invocation_count"] == 0
    assert path.read_bytes() == before


def test_weekly_cli_honors_kill_switch_without_reading_inputs(monkeypatch, capsys):
    monkeypatch.setenv("ORCH_VALUE_CHAIN_MONITOR", "0")
    monkeypatch.setattr(
        monitor,
        "collect_inputs",
        lambda **kw: (_ for _ in ()).throw(AssertionError("must not collect")),
    )
    monkeypatch.setattr(
        switch_review, "review", lambda **kw: {"disabled": kw["env"]["ORCH_VALUE_CHAIN_MONITOR"]}
    )
    assert switch_review.main(["--env", "process", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["disabled"] == "0"


def test_evaluated_precondition_is_measured_without_an_invocation(tmp_path):
    path = ledger(tmp_path, ("deliberate-break-verifier",))
    advice = {
        "task": "bounded acceptance repair",
        "capabilities": [{"capability_id": "deliberate-break-verifier", "precondition_met": True}],
    }
    capability_advisor._record_matches(advice, surface="opener-lane", path=path)
    row = monitor.report(path=path, env={}, inputs={"edges": []})["rows"][0]
    assert row["situation_count"] == 1
    assert row["invocation_count"] == 0
    assert row["first_break"] == "not_invoked"


def test_direct_invocations_bypass_advisor_offer():
    row = complete_row()
    row["offered"] = 0
    assert monitor.first_break(row) == "works"
    row["outcome"] = 0
    assert monitor.first_break(row) == "no_outcome"
    row["invocation_count"] = 0
    row["offered"] = 1
    assert monitor.first_break(row) == "not_invoked"


def test_monitor_report_error_remains_visible(tmp_path, monkeypatch):
    path = ledger(tmp_path)
    monkeypatch.setattr(
        switch_review, "switch_states", lambda **kw: {"held_off": [], "on_but_idle": []}
    )
    monkeypatch.setattr(switch_review, "stale_runners", lambda: [])
    monkeypatch.setattr(switch_review, "mirror_drift", lambda: {"status": "ok"})
    monkeypatch.setattr(switch_review, "fleet_gates", lambda **kw: {})
    monkeypatch.setattr(switch_review, "_exploration_gate", lambda: {})
    monkeypatch.setattr(switch_review, "gate_expiry", lambda **kw: {})
    monkeypatch.setattr(
        monitor, "report", lambda **kw: (_ for _ in ()).throw(ValueError("fixture malformed event"))
    )
    rep = switch_review.review(now=NOW, env={}, path=path)
    assert not rep["value_chain"]["disabled"]
    assert "fixture malformed event" in switch_review.format_report(rep)


def test_weekly_collection_errors_remain_visible(monkeypatch, capsys):
    # Registration is no longer this caller's stage (2026-10-06): the declared row is seeded by the
    # writing load an active tick makes first, whose failure aborts the tick and refuses a sync.
    # The caller must still surface a collection failure, and must not register on the way.
    with monkeypatch.context() as patch:
        patch.setenv("ORCH_CAPABILITY_HEARTBEATS", "1")
        patch.setenv("ORCH_VALUE_CHAIN_MONITOR", "1")
        patch.setattr(capabilities, "load_declared", lambda *args: {})

        def register(*args):
            raise AssertionError("the weekly caller registered a row")

        patch.setattr(capabilities, "register", register)
        patch.setattr(
            monitor,
            "collect_inputs",
            lambda **kw: (_ for _ in ()).throw(ValueError("fixture collection failure")),
        )
        patch.setattr(
            switch_review, "review", lambda **kw: {"errors": kw["value_chain_inputs"]["errors"]}
        )
        assert switch_review.main(["--env", "process", "--json"]) == 0
        assert "fixture collection failure" in capsys.readouterr().out


@pytest.mark.usefixtures("runtime_ac_restored")
def test_input_off_reads_nested_declared_defaults(tmp_path, monkeypatch):
    # The one declaration with nested defaults was retired 2026-12-23; read it as a live row here.
    monkeypatch.delitem(monitor.capabilities.DECLARED_RETIREMENTS, "range-lane-rollout")
    path = ledger(tmp_path, ("runtime-ac-checks", "range-lane-rollout"))
    rows = {
        row["capability"]: row
        for row in monitor.report(
            now=NOW,
            path=path,
            env={"ORCH_RUNTIME_AC_ALLOW_COMMANDS": "0", "ORCH_RANGE_LANE_ROLLOUT": "0"},
            inputs={"edges": []},
        )["rows"]
    }
    assert rows["runtime-ac-checks"]["input_off"] == ["input_off:ORCH_RUNTIME_AC_ALLOW_COMMANDS"]
    assert rows["range-lane-rollout"]["input_off"] == ["input_off:ORCH_RANGE_LANE_ROLLOUT"]


@pytest.mark.usefixtures("runtime_ac_restored")
def test_nested_default_off_flag_requires_observed_disabled_input(tmp_path):
    path = ledger(tmp_path, ("runtime-ac-checks",))
    for env in ({}, {"ORCH_RUNTIME_AC_ALLOW_COMMANDS": "1"}):
        assert (
            monitor.report(now=NOW, path=path, env=env, inputs={"edges": []})["rows"][0][
                "input_off"
            ]
            == []
        )


def test_partial_probe_population_stays_unmeasured_in_weekly_report(tmp_path):
    path = ledger(tmp_path, ("deliberate-break-verifier",))
    for probes in (
        [{"precondition_met": False}, {"precondition_met": None}],
        [{"precondition_met": True}, {}],
        [{"precondition_met": False}, {"precondition_met": "false"}],
    ):
        section = monitor.report(
            path=path,
            env={},
            inputs={"edges": [], "precondition_probes": {"deliberate-break-verifier": probes}},
        )
        row = section["rows"][0]
        assert row["situation_count"] is None
        assert row["first_break"] is None
        text = "\n".join(monitor.format_lines(section))
        assert "demand unmeasured" in text
        assert "no_situation" not in text
    assert (
        monitor.situation_count("testgen-lane", {"precondition_probes": {"testgen-lane": []}}) == 0
    )
    assert (
        monitor.situation_count(
            "testgen-lane",
            {"precondition_probes": {"testgen-lane": [{"precondition_met": False}]}},
        )
        == 0
    )
    assert (
        monitor.situation_count(
            "testgen-lane",
            {
                "precondition_probes": {
                    "testgen-lane": [{"precondition_met": True}, {"precondition_met": False}]
                }
            },
        )
        == 1
    )


def test_historical_unknown_advisor_probe_prevents_measured_demand(tmp_path):
    path = ledger(tmp_path, ("deliberate-break-verifier",))
    for result in (False, None):
        capability_advisor._record_matches(
            {
                "task": f"bounded repair {result}",
                "capabilities": [
                    {"capability_id": "deliberate-break-verifier", "precondition_met": result}
                ],
            },
            surface="opener-lane",
            path=path,
        )
    row = monitor.report(path=path, env={}, inputs={"edges": []})["rows"][0]
    assert row["situation_count"] is None
    assert row["first_break"] is None


def test_acted_on_index_is_the_report_s_own_count(monkeypatch, tmp_path):
    """The admission gate's tenth part consumes this index: same edges, same window, same count."""
    edges = [
        {"capability_id": "c1", "accepted": 1},
        {"capability_id": "c1", "accepted": 1},
        {"capability_id": "c1", "accepted": 1, "counterfactual": 1},
        {"capability_id": "c2", "accepted": 1},
    ]
    seen = {}

    def fake_brain(db, since, now):
        seen["window"] = now - since
        return {"edges": edges, "errors": []}

    monkeypatch.setattr(monitor, "_brain", fake_brain)
    monkeypatch.setattr(monitor, "outcome_counts", lambda cid, own: {"acted_on": len(own)})
    index, reason = monitor.acted_on_index(tmp_path / "brain.db", NOW, ["c1", "c2", "c3"])
    assert index == {"c1": 2, "c2": 1, "c3": 0}
    assert seen["window"] == monitor.WINDOW_DAYS * 86400
    assert "value-chain monitor" in reason
    # An unreadable Brain is unmeasured, never zero.
    monkeypatch.setattr(
        monitor, "_brain", lambda db, since, now: {"edges": None, "errors": ["Brain unavailable"]}
    )
    assert monitor.acted_on_index(tmp_path / "brain.db", NOW, ["c1"]) == (None, "Brain unavailable")


def test_deadline_index_uses_each_fixed_window_and_existing_edge_classifier(monkeypatch, tmp_path):
    edges = [{"capability_id": "c1", "accepted": 1, "created_ts": t} for t in (9, 10, 20, 21)] + [
        {"capability_id": "c1", "accepted": 0, "created_ts": 15},
        {"capability_id": "c1", "accepted": 1, "counterfactual": 1, "created_ts": 15},
        {"capability_id": "c2", "accepted": 1, "created_ts": 30},
    ]
    calls = []

    def brain(db, since, until):
        calls.append((since, until))
        return {"edges": edges, "errors": []}

    monkeypatch.setattr(monitor, "_brain", brain)
    index, _ = monitor.acted_on_window_index(
        tmp_path / "brain.db", {"c1": (10, 20), "c2": (25, 35), "c3": (10, 20)}
    )
    assert index == {"c1": 2, "c2": 1, "c3": 0}
    assert calls == [(10, 35)]
    monkeypatch.setattr(
        monitor, "_brain", lambda *args: {"edges": None, "errors": ["Brain unavailable"]}
    )
    assert monitor.acted_on_window_index(tmp_path / "brain.db", {"c1": (10, 20)}) == (
        None,
        "Brain unavailable",
    )
    assert monitor.acted_on_window_index(tmp_path / "brain.db", {})[0] == {}


CLOSER_NOW = 1793577600


def _closer_round(stamp=CLOSER_NOW, actions=("complete",), fleet=12, errors=0):
    return {
        "ts": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
        "summary": f"closer-core test: targets {len(actions)}; fleet demand {fleet} (read errors {errors}; scope)",
        "items": [{"target": f"o/r#{n}", "action": action} for n, action in enumerate(actions)],
    }


def _core_journal_file(tmp_path, core, rows):
    path = tmp_path / core / "rounds.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def _coverage_autopilot_files(tmp_path, lines=(), repos=None):
    """The coverage autopilot's log and state file under ORCH_STATE_DIR (coverage-testgen-trigger)."""
    log = tmp_path / monitor.COVERAGE_AUTOPILOT_LOG
    log.write_text("".join(line + "\n" for line in lines))
    (tmp_path / monitor.COVERAGE_AUTOPILOT_STATE).write_text(
        json.dumps({"fleet_watch": {"repos": repos or {}}})
    )
    return log


def _closer_journal(tmp_path, rows):
    path = tmp_path / "closer-core/rounds.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return path


def _check_latest_demand_and_windowed_activity(tmp_path):
    actions = (
        "close-pass",
        "close-met",
        "followup",
        "request-verify",
        "rerequest-verify",
        "await-verdict",
        "complete",
        "wait-unmerged",
        "classify",
        "error",
    )
    rows = [
        _closer_round(CLOSER_NOW - monitor.WINDOW_DAYS * 86400 - 1),
        _closer_round(CLOSER_NOW - 10, actions),
        _closer_round(CLOSER_NOW, (), fleet=20),
        _closer_round(CLOSER_NOW + 1, fleet=999),
    ]
    counts = monitor._closer_core_rounds(CLOSER_NOW, _closer_journal(tmp_path, rows))
    assert counts == {"demand": 20, "invocation_count": 1, "usable": 7}
    assert monitor.situation_count("closer-core", {"closer_core": counts}) == 20
    rows[-2] = _closer_round(CLOSER_NOW, ("complete", "followup"), fleet=30)
    counts = monitor._closer_core_rounds(CLOSER_NOW, _closer_journal(tmp_path, rows))
    # Both latest items repeat targets that already received a usable action.
    assert counts == {"demand": 32, "invocation_count": 2, "usable": 7}
    fleet_round = _closer_round(CLOSER_NOW, ("complete", "followup"), fleet=98)
    fleet_round["summary"] = (
        "closer-core fleet: targets 7; handled 105; fleet demand 98 (read errors 0; scope fleet)"
    )
    fleet_round["items"][1]["target"] = "o/r#new"
    rows[-2] = fleet_round
    counts = monitor._closer_core_rounds(CLOSER_NOW, _closer_journal(tmp_path, rows))
    assert counts == {"demand": 105, "invocation_count": 2, "usable": 8}


def _check_unread_or_incomplete_rounds_are_unmeasured(tmp_path, damage):
    path = tmp_path / "absent.jsonl"
    if damage != "missing":
        row = _closer_round()
        if damage == "json":
            path.write_text("{unfinished")
        else:
            if damage in {"items", "ts", "summary"}:
                del row[damage]
            elif damage == "fleet":
                row["summary"] = "targets 1; fleet not read"
            else:
                row = _closer_round(errors=1)
            path = _closer_journal(tmp_path, [row])
    counts = monitor._closer_core_rounds(CLOSER_NOW, path)
    assert counts is None or counts["demand"] is None
    assert monitor.situation_count("closer-core", {"closer_core": counts}) is None


def _check_declaration_seeds_wired_without_activation_or_gate(tmp_path):
    path = tmp_path / "capabilities.json"
    capabilities.seed_declared(path)
    cap = capabilities.load_declared(path)["closer-core"]
    assert cap["status"] == "wired"
    assert cap["entrypoint"].endswith("/.codex/closer-core/closer_core.py")
    assert not cap["activation_evidence"]
    assert not cap["expiry"]
    assert "closer-core" not in capabilities.KNOWN_GATES
    assert cap["rollback"] == {"restore": "rebuild/controller.py.before-closer-core"}


def _check_real_brain_issue_closure_writes_supply_outcomes(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **kw: None)
    ledger = tmp_path / "capabilities.json"
    monkeypatch.setattr(capabilities, "REG", ledger)
    source = tmp_path / "closer_core.py"
    source.write_text("# recorded external entrypoint\n")
    declared = capabilities.KNOWN_DECLARATIONS["closer-core"]
    identity = capabilities.compiled_version_identity(
        "closer-core",
        artifact={
            "target_kind": "module",
            "entrypoint": declared["entrypoint"],
            "sources": [
                {"path": source.name, "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
            ],
        },
        lifecycle_policy={},
    )
    capabilities.register("closer-core", {**declared, **identity, "target_kind": "module"}, ledger)
    stamp = int(monitor.time.time())
    for n, verdict in enumerate(("PASS", "CONCERNS")):
        run_id = f"closer-core:fixture-{n}"
        feedback.record_run(
            run_id,
            f"o/r#{n}",
            "issue_closure",
            "orchestrator",
            mode="deterministic",
            source="orchestrator_local",
            capability_ids=["closer-core"],
            ts=stamp,
        )
        feedback.record_outcome(run_id, adjudicated_verdict=verdict, durability="durable")
    _closer_journal(tmp_path, [_closer_round(stamp, ("close-met", "followup"), fleet=8)])
    monkeypatch.setattr(monitor, "fleet_issues", lambda *a, **kw: [])
    _empty_experiments(tmp_path, monkeypatch)
    monkeypatch.setattr(monitor, "_dispute_count", lambda *a: 0)
    monkeypatch.setattr(monitor, "_local_loop_prs", lambda *a: [])  # no GitHub here (gh_fn=None)
    _core_journal_file(tmp_path, "opener-core", [])
    _core_journal_file(tmp_path, "sync-core", [])
    _coverage_autopilot_files(tmp_path)
    inputs = monitor.collect_inputs(now=stamp + 1, gh_fn=None, repos=[], db=feedback.DB_PATH)
    assert inputs["errors"] == []
    section = monitor.report(now=stamp + 1, path=ledger, env={}, inputs=inputs)
    row = section["rows"][0]
    assert [
        row[k]
        for k in (
            "situation_count",
            "invocation_count",
            "usable",
            "acted_on",
            "outcome",
            "outcome_success",
        )
    ] == [10, 1, 2, 2, 2, 1]
    assert row["first_break"] == "works"
    assert (
        "closer-core: demand 10; invocation 1; usable 2; acted_on 2; outcome 2; success 1 (durable issue closures (PASS)); first_break works"
        in "\n".join(monitor.format_lines(section))
    )


def _empty_experiments(tmp_path, monkeypatch):
    """The experiments directory exists and holds nothing: a measured zero. An ABSENT one is
    unmeasured since 2026-12-13 (monitor.EXPERIMENTS_ABSENT), and the checkout has none."""
    import exp_abcd

    exp_dir = tmp_path / "experiments-empty"
    exp_dir.mkdir(exist_ok=True)
    monkeypatch.setattr(exp_abcd, "EXP_DIR", exp_dir)


def _closer_core_fixture(tmp_path, monkeypatch):
    """Extend the existing situation fixture; no new collection/shard reference is needed."""
    _check_latest_demand_and_windowed_activity(tmp_path / "rounds")
    for damage in ("missing", "json", "items", "ts", "summary", "fleet", "errors"):
        case = tmp_path / damage
        case.mkdir()
        _check_unread_or_incomplete_rounds_are_unmeasured(case, damage)
    _check_declaration_seeds_wired_without_activation_or_gate(tmp_path / "declaration")
    case = tmp_path / "brain"
    case.mkdir()
    _check_real_brain_issue_closure_writes_supply_outcomes(case, monkeypatch)


def _local_loop_search(*prs):
    def gh(args):
        query = args[-1]
        assert "label:agents:local-loop" in query and "-repo:stranske/collab-admin" in query
        nodes = [{"number": n, "repository": {"nameWithOwner": "o/r"}} for n in prs]
        page = {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}
        return True, json.dumps({"data": {"search": page}}), ""

    return gh


def test_local_loop_row_reads_github_situations_its_own_rounds_and_brain_outcomes(
    tmp_path, monkeypatch
):
    """2026-11-09: the local keepalive loop had no monitor row; only pass queries with stop rules watched it.
    Situations come from GitHub (labelled PRs), not from the loop, so a silent loop reads not_invoked; a PR
    the loop called done that was closed unmerged (stranske/Orchestrator#1260) is an outcome, never a success.
    """
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("ORCH_LOCAL_LOOP_STATE", raising=False)
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **kw: None)
    ledger = tmp_path / "capabilities.json"
    monkeypatch.setattr(capabilities, "REG", ledger)
    capabilities.register(
        "local-loop",
        {**capabilities.KNOWN_DECLARATIONS["local-loop"], "target_kind": "module"},
        ledger,
    )
    stamp = int(monitor.time.time())
    state = tmp_path / "local-loop"
    state.mkdir()
    for n, status, updated in (
        (1, "done", stamp),
        (2, "done", stamp),
        (3, "active", stamp),
        (4, "done", stamp - monitor.WINDOW_DAYS * 86400 - 10),
    ):
        (state / f"o__r__{n}.json").write_text(
            json.dumps(
                {
                    "target": f"o/r#{n}",
                    "status": status,
                    "rounds": [{}, {}],
                    "created": updated,
                    "updated": updated,
                }
            )
        )
    for n, agent, durability, merged in ((1, "codex", "durable", 1), (2, "vibe", "abandoned", 0)):
        run_id = f"keepalive:o/r#{n}:{agent}"
        feedback.record_run(run_id, f"o/r#{n}", "keepalive", agent, source="keepalive", ts=stamp)
        feedback.record_outcome(
            run_id, adjudicated_verdict="PASS", durability=durability, merged=merged
        )
    monkeypatch.setattr(monitor, "fleet_issues", lambda *a, **kw: [])
    _empty_experiments(tmp_path, monkeypatch)
    monkeypatch.setattr(monitor, "_dispute_count", lambda *a: 0)
    monkeypatch.setattr(monitor, "_closer_core_rounds", lambda *a: {"demand": 0})
    monkeypatch.setattr(monitor, "_closer_core_outcomes", lambda *a: {})
    for core in ("closer-core", "opener-core", "sync-core"):
        _core_journal_file(tmp_path, core, [])
    _coverage_autopilot_files(tmp_path)
    # The offload row reads the lanes' own rounds: none of this machine's.
    lane = tmp_path / "lane-rounds"
    lane.mkdir()
    (lane / "rounds.jsonl").write_text('{"ts": "2027-01-01T00:00:00Z", "items": []}\n')
    monkeypatch.setattr(monitor.review_outcomes, "closer_state", lambda: lane)
    monkeypatch.setattr(monitor.review_outcomes, "opener_state", lambda: lane)
    inputs = monitor.collect_inputs(
        now=stamp + 1, gh_fn=_local_loop_search(1, 2, 3, 4, 5), repos=[], db=feedback.DB_PATH
    )
    assert inputs["errors"] == []
    section = monitor.report(now=stamp + 1, path=ledger, env={}, inputs=inputs)
    row = next(r for r in section["rows"] if r["capability"] == "local-loop")
    steps = (
        "situation_count",
        "invocation_count",
        "usable",
        "acted_on",
        "outcome",
        "outcome_success",
    )
    assert [row[k] for k in steps] == [5, 3, 2, 2, 2, 1]
    assert row["first_break"] == "works"
    assert (
        "local-loop: demand 5; invocation 3; usable 2; acted_on 2; outcome 2; success 1"
        in "\n".join(monitor.format_lines(section))
    )
    # a hand-off removes the label: the PR it handed off stays a situation, so demand >= invocation
    handed = monitor.collect_inputs(
        now=stamp + 1, gh_fn=_local_loop_search(1, 2), repos=[], db=feedback.DB_PATH
    )
    assert monitor.situation_count("local-loop", handed) == 3  # o/r#1, o/r#2 labelled; o/r#3 ran
    assert monitor.recurrence_fixture() is True
    # the loop never ticked anything: situations still exist, so the row breaks before invocation (the
    # monitor's first step for a row with neither offers nor invocations is `not_offered`), never no_situation
    for f in state.glob("*.json"):
        f.unlink()
    quiet = monitor.collect_inputs(
        now=stamp + 1, gh_fn=_local_loop_search(1, 2), repos=[], db=feedback.DB_PATH
    )
    row = next(
        r
        for r in monitor.report(now=stamp + 1, path=ledger, env={}, inputs=quiet)["rows"]
        if r["capability"] == "local-loop"
    )
    assert (row["situation_count"], row["invocation_count"], row["first_break"]) == (
        2,
        0,
        "not_offered",
    )
    # an unread population is unmeasured, never zero
    failed = monitor.collect_inputs(
        now=stamp + 1, gh_fn=lambda args: (False, "", "rate limited"), repos=[], db=feedback.DB_PATH
    )
    assert "local-loop PR population unavailable (GitHub search failed)" in failed["errors"]
    row = next(
        r
        for r in monitor.report(now=stamp + 1, path=ledger, env={}, inputs=failed)["rows"]
        if r["capability"] == "local-loop"
    )
    assert (row["situation_count"], row["first_break"]) == (None, None)


STEPS = ("situation_count", "invocation_count", "usable", "acted_on", "outcome", "outcome_success")


def _round(stamp, items):
    return {
        "ts": datetime.fromtimestamp(stamp, timezone.utc).isoformat(),
        "summary": "",
        "items": items,
    }


def _row(section, cid):
    return next(r for r in section["rows"] if r["capability"] == cid)


def test_opener_core_row_reads_its_journal_the_closer_hand_off_and_brain_closures(
    tmp_path, monkeypatch
):
    """2026-11-09: opener-core had no monitor row, so the value-chain gate could not grade it. Its
    situations are the issues it considered plus those it started; an issue is acted on only once
    closer-core's rounds carry it; outcome and success are closer-core's issue_closure Brain rows.
    """
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **kw: None)
    ledger = tmp_path / "capabilities.json"
    monkeypatch.setattr(capabilities, "REG", ledger)
    source = tmp_path / "closer_core.py"
    source.write_text("# recorded external entrypoint\n")
    declared = capabilities.KNOWN_DECLARATIONS["closer-core"]
    identity = capabilities.compiled_version_identity(
        "closer-core",
        artifact={
            "target_kind": "module",
            "entrypoint": declared["entrypoint"],
            "sources": [
                {"path": source.name, "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
            ],
        },
        lifecycle_policy={},
    )
    capabilities.register("closer-core", {**declared, **identity, "target_kind": "module"}, ledger)
    capabilities.register(
        "opener-core",
        {**capabilities.KNOWN_DECLARATIONS["opener-core"], "target_kind": "module"},
        ledger,
    )
    stamp = int(monitor.time.time())
    old = stamp - monitor.WINDOW_DAYS * 86400 - 10
    opener = _core_journal_file(
        tmp_path,
        "opener-core",
        [
            _round(old, [{"target": "o/r#9", "action": "start"}]),  # outside the window
            _round(
                stamp - 20,
                [
                    {"target": "o/r#1", "action": "start"},
                    {"target": "o/r#2", "action": "skip", "reason": "held: agents:paused"},
                    {"target": "o/r#3", "action": "start"},
                    # linked in the core's cache, but never started in the window: not usable
                    {"target": "o/r#4", "action": "already-pr_linked"},
                    # started before the window's first round, still waiting: an invocation
                    {"target": "o/r#5", "action": "starting", "phase": "watch"},
                ],
            ),
            _round(
                stamp - 10,
                [
                    {"target": "o/r#1", "action": "pr-linked", "phase": "watch"},
                    {"target": "o/r#3", "action": "pr-linked", "phase": "watch"},
                    {"target": "o/r#5", "action": "invite-pr-opened", "phase": "watch", "pr": 7},
                    {"target": "o/r#6", "action": "format-unfixed"},
                ],
            ),
        ],
    )
    _closer_journal(
        tmp_path,
        [
            _round(stamp - 5, [{"target": "o/r#1", "action": "merge", "pr": 11}]),
            _round(stamp - 4, [{"target": "o/r#3", "action": "wait-unmerged", "pr": 13}]),
            _round(stamp - 3, [{"target": "o/r#8", "action": "complete", "pr": 18}]),
        ],
    )
    for target in ("o/r#1", "o/r#8"):  # o/r#8 was never the opener's: not its outcome
        run_id = f"closer-core:fixture-{target[-1]}"
        feedback.record_run(
            run_id,
            target,
            "issue_closure",
            "orchestrator",
            mode="deterministic",
            source="orchestrator_local",
            capability_ids=["closer-core"],
            ts=stamp,
        )
        feedback.record_outcome(run_id, adjudicated_verdict="PASS", durability="durable")
    _core_journal_file(tmp_path, "sync-core", [])
    _coverage_autopilot_files(tmp_path)
    monkeypatch.setattr(monitor, "fleet_issues", lambda *a, **kw: [])
    _empty_experiments(tmp_path, monkeypatch)
    monkeypatch.setattr(monitor, "_dispute_count", lambda *a: 0)
    monkeypatch.setattr(monitor, "_local_loop_prs", lambda *a: [])
    inputs = monitor.collect_inputs(now=stamp + 1, gh_fn=None, repos=[], db=feedback.DB_PATH)
    assert inputs["errors"] == []
    section = monitor.report(now=stamp + 1, path=ledger, env={}, inputs=inputs)
    row = _row(section, "opener-core")
    # demand {1..6}; started {1,3,5}; linked {1,3}; handed {1,3}; closed {1}, durable PASS {1}
    assert [row[k] for k in STEPS] == [6, 3, 2, 2, 1, 1]
    assert (row["outcome_open"], row["first_break"]) == (1, "works")
    assert (
        "opener-core: demand 6; invocation 3; usable 2; acted_on 2; outcome 1 (+1 open); success 1"
        in "\n".join(monitor.format_lines(section))
    )
    # a readable journal with nothing in the window is a measured zero, never unmeasured
    opener.write_text("")
    empty = monitor.collect_inputs(now=stamp + 1, gh_fn=None, repos=[], db=feedback.DB_PATH)
    row = _row(monitor.report(now=stamp + 1, path=ledger, env={}, inputs=empty), "opener-core")
    assert (row["situation_count"], row["invocation_count"], row["acted_on"]) == (0, 0, 0)
    assert row["first_break"] == "no_situation"
    # an unread journal is unmeasured, never zero, and says so
    opener.unlink()
    gone = monitor.collect_inputs(now=stamp + 1, gh_fn=None, repos=[], db=feedback.DB_PATH)
    assert "opener-core round journal unread" in gone["errors"]
    section = monitor.report(now=stamp + 1, path=ledger, env={}, inputs=gone)
    row = _row(section, "opener-core")
    assert (row["situation_count"], row["invocation_count"], row["acted_on"]) == (None, None, None)
    assert row["first_break"] is None
    assert "opener-core: demand unmeasured; invocation None" in "\n".join(
        monitor.format_lines(section)
    )


def test_opener_core_hand_off_is_unmeasured_while_the_closer_journal_is_unread(tmp_path):
    stamp = NOW
    path = _core_journal_file(
        tmp_path,
        "opener-core",
        [
            _round(stamp - 2, [{"target": "o/r#1", "action": "start"}]),
            _round(stamp - 1, [{"target": "o/r#1", "action": "pr-linked", "phase": "watch"}]),
        ],
    )
    assert monitor._opener_core_rounds(stamp, path) == {
        "demand": ["o/r#1"],
        "invoked": ["o/r#1"],
        "usable": ["o/r#1"],
    }
    assert monitor._closer_core_targets(stamp, tmp_path / "missing.jsonl") is None
    bad = tmp_path / "bad.jsonl"
    bad.write_text("{unfinished")
    assert monitor._opener_core_rounds(stamp, bad) is None
    assert monitor._closer_core_targets(stamp, bad) is None


def _sync_item(target, disposition, **extra):
    return {"target": target, "disposition": disposition, "handoffs": [], "reasons": [], **extra}


def test_sync_core_row_counts_sync_prs_and_only_acted_on_deliveries(tmp_path, monkeypatch):
    """2026-11-09: sync-core had no monitor row. A PR that merged with no sync-core action is printed
    beside the row and never counted as its outcome; `delivered` (blobs verified on main) is success,
    `delivered-mismatch` an outcome only; an empty journal is zero and an unread one unmeasured."""
    ledger = tmp_path / "capabilities.json"
    monkeypatch.setattr(capabilities, "REG", ledger)
    capabilities.register(
        "sync-core",
        {**capabilities.KNOWN_DECLARATIONS["sync-core"], "target_kind": "module"},
        ledger,
    )
    handoff = [{"kind": "review-finding", "repo": "o/w", "result": "#9 (filed)"}]
    path = _core_journal_file(
        tmp_path,
        "sync-core",
        [
            _round(NOW - monitor.WINDOW_DAYS * 86400 - 10, [_sync_item("o/r#9", "delivered")]),
            _round(
                NOW - 20,
                [
                    _sync_item("o/r#1", "ready-for-maint71"),
                    _sync_item("o/r#2", "review-finding", handoffs=handoff, terminal="handed-off"),
                    _sync_item("o/r#4", "not-a-sync-pr", terminal="not-a-sync-pr"),
                    _sync_item("o/r#5", "error"),
                    _sync_item("o/r#6", "waiting"),
                    _sync_item("o/r#7", "ready-for-maint71"),
                    _sync_item(
                        "o/r#8",
                        "pre-existing",
                        reasons=["consumer repair complete; frozen refresh dispatched on base x"],
                    ),
                ],
            ),
            _round(
                NOW - 10,
                [
                    _sync_item("o/r#1", "delivered", terminal="delivered"),
                    _sync_item("o/r#3", "delivered", terminal="delivered"),  # never acted on
                    _sync_item("o/r#7", "superseded", terminal="superseded"),
                    _sync_item("o/r#8", "delivered-mismatch", terminal="delivered-mismatch"),
                ],
            ),
        ],
    )
    sync = monitor._sync_core_rounds(NOW, path)
    assert sync == {
        "demand": 7,  # o/r#1,2,3,5,6,7,8; not-a-sync-pr and the out-of-window PR are no situation
        "invocation_count": 7,
        "usable": 5,  # error and waiting are nothing to act on
        "acted_on": 4,  # o/r#1 ready, o/r#2 hand-off, o/r#7 ready, o/r#8 refresh
        "outcome": 2,  # o/r#1 delivered, o/r#8 delivered-mismatch
        "outcome_success": 1,
        "outcome_no_merge": 1,
        "outcome_open": 1,
        "delivered_unacted": 1,
    }
    section = monitor.report(now=NOW, path=ledger, env={}, inputs={"sync_core": sync})
    row = _row(section, "sync-core")
    assert [row[k] for k in STEPS] == [7, 7, 5, 4, 2, 1]
    assert row["first_break"] == "works"
    assert (
        "sync-core: demand 7; invocation 7; usable 5; acted_on 4; outcome 2 (+1 nomerge, +1 open); "
        "success 1 (acted-on sync PRs merged with blobs verified on main; +1 merged with no "
        "sync-core action, not counted); first_break works"
        in "\n".join(monitor.format_lines(section))
    )
    path.write_text("")
    empty = monitor._sync_core_rounds(NOW, path)
    assert (empty["demand"], empty["acted_on"], empty["outcome"]) == (0, 0, 0)
    row = _row(
        monitor.report(now=NOW, path=ledger, env={}, inputs={"sync_core": empty}), "sync-core"
    )
    assert (row["situation_count"], row["first_break"]) == (0, "no_situation")
    assert monitor._sync_core_rounds(NOW, tmp_path / "missing.jsonl") is None
    row = _row(
        monitor.report(now=NOW, path=ledger, env={}, inputs={"sync_core": None}), "sync-core"
    )
    assert [row[k] for k in STEPS] == [None] * 6
    assert row["first_break"] is None


def test_coverage_testgen_trigger_row_reads_the_autopilots_rounds_and_brain_outcomes(
    tmp_path, monkeypatch
):
    """2026-12-06 owner decision: coverage-testgen-trigger reads the delivery that happens, the coverage
    autopilot. Situations are repos its coverage reading put below target (a repo with no round
    counts); invocation is round issues opened; usable is rounds an agent was dispatched onto; acted
    on, outcome and success are the latest testgen Brain run per round by the one classifier. An
    unread log is unmeasured, never zero."""
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("ORCH_LOCAL_LOOP_STATE", raising=False)
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **kw: None)
    ledger = tmp_path / "capabilities.json"
    monkeypatch.setattr(capabilities, "REG", ledger)
    cid = monitor.COVERAGE_AUTOPILOT_CAPABILITY
    capabilities.register(
        cid,
        {**capabilities.KNOWN_DECLARATIONS[cid], "status": "wired", "target_kind": "module"},
        ledger,
    )
    stamp = int(monitor.time.time())

    def at(ago):
        return datetime.fromtimestamp(stamp - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")

    lines = [
        f"{at(monitor.WINDOW_DAYS * 86400 + 60)} [Old] opened issue #1: https://github.com/o/Old/issues/1",
        f"{at(900)} fleet watch: [Ready] episode opened (below); main reads 89.1%",
        f"{at(800)} [Alpha] opened issue #10 (lane B, 2 target(s), 60 units): "
        "https://github.com/o/Alpha/issues/10",
        f'{at(790)} [Alpha] dispatched o/Alpha#10: {{"pid": 1, "run_id": "o__Alpha_10-co',
        f"{at(700)} [Beta] opened issue #20: https://github.com/o/Beta/issues/20",
        f"{at(650)} [Gamma] opened issue #30: https://github.com/o/Gamma/issues/30",
        f'{at(640)} [Gamma] dispatched o/Gamma#30: {{"pid": 2',
        f"{at(600)} [Alpha#B] round 1 outcome: 1 merged PR(s) covered 50 of 60 chunk units",
        f"{at(500)} [Alpha] at target: 90.5% (three consecutive heads) -- no further round",
    ]
    _coverage_autopilot_files(tmp_path, lines, {"o/Delta": {"below_since": 1.0, "episode": None}})
    # Alpha: merged and durable; Gamma: running, no outcome yet; an older Alpha run is not the latest.
    feedback.record_run("alpha-old", "o/Alpha#10", "testgen", "vibe", ts=stamp - 795)
    feedback.record_outcome("alpha-old", adjudicated_verdict="FAIL", merged=0)
    feedback.record_run("alpha", "o/Alpha#10", "testgen", "codex", ts=stamp - 780)
    feedback.record_outcome("alpha", adjudicated_verdict="PASS", durability="durable", merged=1)
    feedback.record_run("gamma", "o/Gamma#30", "testgen", "codex", ts=stamp - 630)
    feedback.record_run("other", "o/Gamma#30", "implement", "codex", ts=stamp - 620)
    monkeypatch.setattr(monitor, "fleet_issues", lambda *a, **kw: [])
    _empty_experiments(tmp_path, monkeypatch)
    monkeypatch.setattr(monitor, "_dispute_count", lambda *a: 0)
    monkeypatch.setattr(monitor, "_local_loop_prs", lambda *a: [])
    for core in ("closer-core", "opener-core", "sync-core"):
        _core_journal_file(tmp_path, core, [])
    inputs = monitor.collect_inputs(now=stamp + 1, gh_fn=None, repos=[], db=feedback.DB_PATH)
    assert inputs["errors"] == []
    section = monitor.report(now=stamp + 1, path=ledger, env={}, inputs=inputs)
    row = _row(section, cid)
    assert [row[k] for k in STEPS] == [3, 3, 2, 2, 1, 1]
    assert (row["outcome_open"], row["units_covered"], row["first_break"]) == (1, 50, "works")
    assert (
        f"{cid}: demand 3; invocation 3; usable 2; acted_on 2; outcome 1 (+1 open); success 1 "
        "(autopilot rounds whose testgen run merged and was judged durable (PASS); merged round "
        "PRs covered 50 units over 1 measured rounds); first_break works"
        in "\n".join(monitor.format_lines(section))
    )
    # the admission gate's tenth part reads the same acted-on count as the row
    index, _ = monitor.acted_on_index(feedback.DB_PATH, stamp + 1, [cid])
    assert index == {cid: 2}
    # the fleet at target and nothing in the window: a measured zero, so no_situation
    _coverage_autopilot_files(tmp_path)
    row = _row(
        monitor.report(
            now=stamp + 1,
            path=ledger,
            env={},
            inputs=monitor.collect_inputs(now=stamp + 1, gh_fn=None, repos=[], db=feedback.DB_PATH),
        ),
        cid,
    )
    assert (row["situation_count"], row["invocation_count"], row["first_break"]) == (
        0,
        0,
        "no_situation",
    )
    # an unread log is unmeasured, never zero
    (tmp_path / monitor.COVERAGE_AUTOPILOT_LOG).unlink()
    gone = monitor.collect_inputs(now=stamp + 1, gh_fn=None, repos=[], db=feedback.DB_PATH)
    assert "coverage autopilot log or state unread" in gone["errors"]
    row = _row(monitor.report(now=stamp + 1, path=ledger, env={}, inputs=gone), cid)
    assert [row[k] for k in STEPS] == [None] * 6
    assert row["first_break"] is None
    assert monitor.acted_on_index(feedback.DB_PATH, stamp + 1, [cid])[0] == {cid: None}


def test_coverage_testgen_trigger_declaration_names_the_autopilot():
    """The row's caller, heartbeat window and consumer point at the coverage autopilot, and the in-tree
    trigger's flag is not what stops the delivery (ORCH_COVERAGE_TESTGEN stays off)."""
    declared = capabilities.KNOWN_DECLARATIONS[monitor.COVERAGE_AUTOPILOT_CAPABILITY]
    assert declared["entrypoint"].endswith("/.codex/bin/coverage-autopilot.py")
    assert declared["external_caller"]["path"] == declared["entrypoint"]
    assert declared["external_caller"]["function"] == "main"
    assert declared["external_heartbeat_max_age_seconds"] == 2 * 86400
    assert declared["downstream_consumer"].startswith("value_chain_monitor.py:report")
    assert "com.stranske.coverage-autopilot" in declared["kill_switch"]
    assert "status" not in declared  # an overlay on the existing row, never a seeded registration
    assert "dedup" in declared["notes"]
    assert monitor.COVERAGE_AUTOPILOT_CAPABILITY in monitor.SITUATION_QUERIES


def test_coverage_autopilot_re_measure_replaces_the_rounds_measurement(tmp_path):
    """A `(re-measured)` line replaces its round's measurement (50 then 60 is 60 over 1 round, never
    110 over 2); an UNMEASURED round's re-measure is its first number; and a lane reopened with the
    same track and round number is a new round, not a re-measure."""
    stamp = int(monitor.time.time())

    def at(ago):
        return datetime.fromtimestamp(stamp - ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S%z")

    log = _coverage_autopilot_files(
        tmp_path,
        [
            f"{at(900)} [Alpha#B] round 1 outcome: 1 merged PR(s) covered 50 of 60 chunk units",
            f"{at(800)} [Alpha#B] round 1 outcome (re-measured): 1 merged PR(s) covered 60 of 60 chunk units",
            f"{at(750)} [Beta#C] round 2 outcome: 1 merged PR(s) covered 3 of 9 chunk units",
            f"{at(700)} [Beta#C] round 2 outcome UNMEASURED: 1 merged PR(s) but no coverage payload",
            f"{at(600)} [Beta#C] round 2 outcome (re-measured): 1 merged PR(s) covered 7 of 9 chunk units",
            f"{at(500)} [Alpha#B] round 1 outcome: 1 merged PR(s) covered 5 of 8 chunk units",
            f"{at(400)[:-5]}.250000{at(400)[-5:]} [Gamma] round 3 outcome: 1 merged PR(s) covered 1 of 2 chunk units",
        ],
    )
    got = monitor._coverage_autopilot_rounds(
        stamp, log, tmp_path / monitor.COVERAGE_AUTOPILOT_STATE
    )
    assert (got["units_covered"], got["rounds_measured"]) == (60 + 3 + 7 + 5 + 1, 5)
    # the Gamma line's fractional-second timestamp is read like a whole-second one
    assert monitor.log_stamp("2026-12-06T12:00:00.123+00:00") == 1796558400
    assert monitor.log_stamp("  File") is None


def test_coverage_autopilot_episode_kind_demand(tmp_path):
    """An episode opened solely because coverage is unread contributes zero demand.
    A real below_since or an episode with kind=below still contributes demand without a round.
    With below_since absent, only episode with kind=below contributes."""
    stamp = int(monitor.time.time())
    # State with various episode kinds and below_since values
    repos = {
        "o/NoIssue": {"below_since": None, "episode": None},
        "o/EmptyEpisode": {"below_since": None, "episode": {}},
        "o/OtherKind": {"below_since": None, "episode": {"kind": "other"}},
        "o/BelowKind": {"below_since": None, "episode": {"kind": "below"}},
        "o/WithBelowSince": {"below_since": 1.0, "episode": None},
        "o/Both": {"below_since": 1.0, "episode": {"kind": "below"}},
        "o/StringEpisode": {"below_since": None, "episode": "not_a_dict"},
    }
    log = _coverage_autopilot_files(tmp_path, [], repos)
    got = monitor._coverage_autopilot_rounds(
        stamp, log, tmp_path / monitor.COVERAGE_AUTOPILOT_STATE
    )
    # Only BelowKind, WithBelowSince, and Both should contribute demand
    # NoIssue, EmptyEpisode, OtherKind, StringEpisode should NOT contribute
    assert got["demand"] == 3


def test_route_weights_export_value_chain_units():
    """Regression test for route-weights-export inconsistent_chain (issue #2140).

    The old reader used policy_switches (PRs) for acted_on, outcome, success, but the ledger's
    invocation and usable are run-based (days). This caused acted_on > usable, a unit mismatch.
    The fix removes the custom reader, leaving demand, acted_on, outcome, outcome_success as None
    for route-weights-export, so only invocation and usable (both from ledger runs) are measured,
    which are consistent: invocation >= usable.
    """
    # Build a minimal ledger with route-weights-export having invocation and success events.
    # The old reader would have read demand and acted_on from policy_switches (PRs), while
    # invocation and usable are from ledger runs, causing acted_on > usable.
    # The new reader leaves demand, acted_on, outcome, outcome_success as None.

    # Create a ledger with route-weights-export
    import datetime as dt

    now = int(dt.datetime.now(dt.timezone.utc).timestamp())

    # Mock capabilities.load_declared to return route-weights-export with some events
    original_load = capabilities.load_declared

    def mock_load(path=None):
        return {
            "route-weights-export": {
                "status": "shadow",
                "event_history": [
                    # 10 invocation events
                    *[
                        {
                            "type": "invocation",
                            "timestamp": now - i * 86400,
                            "ref": "route_weights_export.main",
                        }
                        for i in range(10)
                    ],
                    # 8 success events (subset of invocations)
                    *[
                        {
                            "type": "success",
                            "timestamp": now - i * 86400,
                            "ref": "exports/route-weights",
                        }
                        for i in range(8)
                    ],
                ],
            }
        }

    # Mock _brain to return data with policy_switches (which the old reader would have used)
    original_brain = monitor._brain

    def mock_brain(db, s, n):
        return {
            "edges": [],
            "policy_switches": [
                # These would cause the old reader to set acted_on=2
                {"pr_ref": "pr1", "delegation_source": "route_weights", "durability": "durable"},
                {"pr_ref": "pr2", "delegation_source": "route_weights", "durability": "durable"},
            ],
            "populations": {},
            "errors": [],
        }

    try:
        # Patch the functions
        import unittest.mock as mock

        with (
            mock.patch.object(capabilities, "load_declared", mock_load),
            mock.patch.object(monitor, "_brain", mock_brain),
        ):
            report_data = monitor.report(now=now)

            # Find the route-weights-export row
            rwe_row = next(
                (r for r in report_data["rows"] if r["capability"] == "route-weights-export"), None
            )

            assert rwe_row is not None, "route-weights-export row not found"

            # With the fix: demand, acted_on, outcome, outcome_success should be None
            # invocation should be 10, usable should be 8
            assert rwe_row["demand"] is None, f"Expected demand=None, got {rwe_row['demand']}"
            assert (
                rwe_row["invocation_count"] == 10
            ), f"Expected invocation_count=10, got {rwe_row['invocation_count']}"
            assert rwe_row["usable"] == 8, f"Expected usable=8, got {rwe_row['usable']}"
            assert rwe_row["acted_on"] is None, f"Expected acted_on=None, got {rwe_row['acted_on']}"
            assert rwe_row["outcome"] is None, f"Expected outcome=None, got {rwe_row['outcome']}"
            assert (
                rwe_row["outcome_success"] is None
            ), f"Expected outcome_success=None, got {rwe_row['outcome_success']}"

            # Check that the row has no chain violations
            violations = monitor.chain_violations(rwe_row)
            assert violations == [], f"Expected no chain violations, got {violations}"

            # Check integrity - should be "unverifiable" (ledger's generic invocation, not own_record)
            # or "consistent" (if invocation_source is own_record). The key is it's NOT "inconsistent".
            integrity = monitor.integrity_of(rwe_row)
            assert (
                integrity != "inconsistent"
            ), f"Expected integrity to not be inconsistent, got {integrity}"

    finally:
        # Restore originals
        capabilities.load_declared = original_load
        monitor._brain = original_brain


def test_route_weights_export_old_reader_inconsistent():
    """Deliberate break: restore old reader to show it produces inconsistent_chain.

    This is the regression that test_route_weights_export_value_chain_units guards against.
    The old reader used policy_switches (PRs) for acted_on, while invocation and usable are
    run-based, causing acted_on > usable.
    """
    import datetime as dt

    now = int(dt.datetime.now(dt.timezone.utc).timestamp())

    # Mock capabilities.load_declared
    original_load = capabilities.load_declared

    def mock_load(path=None):
        return {
            "route-weights-export": {
                "status": "shadow",
                "event_history": [
                    # 8 invocation events (runs)
                    *[
                        {
                            "type": "invocation",
                            "timestamp": now - i * 86400,
                            "ref": "route_weights_export.main",
                        }
                        for i in range(8)
                    ],
                    # 8 success events (all invocations succeeded)
                    *[
                        {
                            "type": "success",
                            "timestamp": now - i * 86400,
                            "ref": "exports/route-weights",
                        }
                        for i in range(8)
                    ],
                ],
            }
        }

    # Mock _brain to return policy_switches
    original_brain = monitor._brain

    def mock_brain(db, s, n):
        return {
            "edges": [],
            "policy_switches": [
                # 10 policy switches from route_weights - more than the 8 runs!
                *[
                    {
                        "pr_ref": f"pr{i}",
                        "delegation_source": "route_weights",
                        "durability": "durable",
                    }
                    for i in range(10)
                ],
            ],
            "populations": {},
            "errors": [],
        }

    # Temporarily restore the old reader behavior
    original_situation_queries = monitor.SITUATION_QUERIES.copy()

    try:
        # Add route-weights-export back to SITUATION_QUERIES with the old reader
        monitor.SITUATION_QUERIES["route-weights-export"] = monitor._route_weights_export_situations

        # Instead of patching the code, let's just build the row manually with the old logic
        # This is simpler and more reliable
        inputs = mock_brain(None, 0, 0)

        # Old situation: from policy_switches
        old_demand = monitor._route_weights_export_situations(inputs)

        # Old acted_on: from policy_switches
        old_outcomes = monitor._route_weights_export_outcomes(inputs.get("policy_switches"))

        # Build a row with the old logic
        old_row = {
            "capability": "route-weights-export",
            "situation_count": old_demand,
            "invocation_count": 8,
            "usable": 8,
            "acted_on": old_outcomes["acted_on"],
            "outcome": old_outcomes["outcome"],
            "outcome_success": old_outcomes["outcome_success"],
        }

        # Verify the old reader produces inconsistency
        violations = monitor.chain_violations(old_row)
        assert violations != [], f"Expected chain violations with old reader, got {violations}"

        # Verify integrity is inconsistent
        integrity = monitor.integrity_of(old_row)
        assert (
            integrity == "inconsistent"
        ), f"Expected integrity=inconsistent with old reader, got {integrity}"

        # Verify the specific violation: acted_on > usable
        assert "acted_on" in violations[0], f"Expected acted_on violation, got {violations}"

    finally:
        # Restore
        capabilities.load_declared = original_load
        monitor._brain = original_brain
        monitor.SITUATION_QUERIES = original_situation_queries


@pytest.fixture
def runtime_ac_restored(monkeypatch):
    """The check as it runs when restored; see test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(
        monitor.capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False
    )
