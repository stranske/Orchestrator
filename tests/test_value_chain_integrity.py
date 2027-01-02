"""The value chain's integrity section, the coverage grade and instrument-first improvement questions
(owner decisions F2 and F5, 2026-12-21; the measurement-integrity program's Phase 3).

Every assertion is on a COUNT or an exact string, never on truthiness: the drained section must
print zeros, and only an unread input may print None.
"""

import inspect
import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import capabilities
import capability_improvement as ci
import instrument_findings as f
import value_chain_monitor as monitor

NOW = 1_800_000_000
IN = NOW - 3600
DAY = 86400


def _iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _row(**kw):
    row = {
        "capability": "x",
        "situation_count": 100,
        "offered": 3,
        "invocation_count": 30,
        "usable": 30,
        "acted_on": 20,
        "outcome": 10,
        "outcome_success": 5,
        "invocation_source": "own_record",
        "coverage_basis": "window",
    }
    row.update(kw)
    row["integrity"] = monitor.integrity_of(row)
    return row


# --- chain consistency ---------------------------------------------------------------------------


def test_a_step_above_its_upstream_is_inconsistent_and_names_both_counts():
    row = _row(usable=95, invocation_count=79)
    assert monitor.chain_violations(row) == ["usable 95 > invocation 79"]
    assert row["integrity"] == "inconsistent"
    assert _row()["integrity"] == "consistent"
    assert _row(invocation_source="ledger")["integrity"] == "unverifiable"


def test_two_readers_of_one_population_that_disagree_are_inconsistent():
    row = _row(primary_count=58, primary_scope="panel artifacts", invocation_count=59, usable=57)
    assert monitor.chain_violations(row) == ["invocation 59 != panel artifacts 58"]
    agree = _row(primary_count=59, primary_scope="panel artifacts", invocation_count=59, usable=57)
    assert agree["integrity"] == "consistent"


# --- the coverage grade (F2) ---------------------------------------------------------------------


def test_under_reached_needs_an_own_record_a_consistent_chain_a_basis_and_enough_demand():
    assert monitor.first_break(_row()) == "under_reached"  # 30 of 100
    assert monitor.first_break(_row(invocation_count=50, usable=50)) == "works"  # half reached
    assert monitor.first_break(_row(invocation_source="ledger")) == "works"
    assert monitor.first_break(_row(coverage_basis=None)) == "works"  # demand may predate it
    assert monitor.first_break(_row(situation_count=19, invocation_count=1, usable=1)) == "works"
    bad = _row(usable=40)  # usable 40 > invocation 30: the ratio means nothing
    assert bad["integrity"] == "inconsistent" and monitor.first_break(bad) == "works"
    assert monitor.BREAK_RANK["no_success"] < monitor.BREAK_RANK["under_reached"]
    assert monitor.BREAK_RANK["under_reached"] < monitor.BREAK_RANK["works"]


def test_capability_maturity_passes_the_new_grade_through_unchanged():
    graded = {"grades": {"x": "under_reached"}}
    assert capabilities.maturity_of("x", {"status": "generated"}, graded) == "under_reached"


def _ledger(tmp_path, cid, events, first_ts):
    path = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=path)
    data = json.loads(path.read_text())
    data["capabilities"][cid]["event_history"] = [
        {"type": "declaration_registered", "ref": "seed", "timestamp": first_ts},
        *events,
    ]
    path.write_text(json.dumps(data))
    return path


def test_the_report_marks_where_invocation_came_from_and_grades_coverage(tmp_path):
    path = _ledger(tmp_path, "adversarial-review", [], first_ts=NOW - 200 * DAY)
    chain = {
        **dict.fromkeys(monitor.ADVERSARIAL_FOLLOWUP_FIELDS, 0),
        "followups_filed": 33,
        "acted_on": 31,
        "outcome": 21,
        "outcome_success": 18,
    }
    inputs = {
        "edges": [],
        "adversarial_followups": chain,
        "adversarial_panels": 55,
        "populations": {
            "adversarial-review": {
                "demand": 147,
                "invocation_count": 55,
                "usable": 53,
                "demand_before_surface": 1392,
                "demand_before_surface_basis": "merged",
                "surface_live": "2026-12-06",
            }
        },
    }
    section = monitor.report(now=NOW, path=path, inputs=inputs)
    row = next(r for r in section["rows"] if r["capability"] == "adversarial-review")
    assert (row["invocation_source"], row["integrity"], row["coverage_basis"]) == (
        "own_record",
        "consistent",
        "since_live",
    )
    assert row["first_break"] == "under_reached"  # 55 of 147 since the trigger went live
    line = next(x for x in monitor.format_lines(section) if x.startswith("  adversarial-review:"))
    assert "[panel artifacts 55]" in line
    assert "(+1392 merged before its surface went live 2026-12-06, never offerable)" in line
    # The same row read from the generic heartbeat count is never graded on coverage.
    generic = monitor.report(now=NOW, path=path, inputs={"edges": []})
    g = next(r for r in generic["rows"] if r["capability"] == "adversarial-review")
    assert (g["invocation_source"], g["integrity"]) == ("ledger", "unverifiable")
    assert g["first_break"] != "under_reached"


def test_report_strips_ledger_count_to_plain_int_and_clamps_observer_usable(tmp_path):
    """Issue #2021: report() coerces _LedgerCount to plain int and clamps observer usable ints."""
    path = _ledger(
        tmp_path,
        "capability-activation-audit",
        [
            {"type": "invocation", "ref": "r1", "timestamp": IN},
            {"type": "invocation", "ref": "r2", "timestamp": IN + 1},
        ],
        first_ts=NOW - 200 * DAY,
    )
    clamped = monitor.report(
        now=NOW,
        path=path,
        inputs={
            "edges": [],
            "populations": {"capability-activation-audit": {"usable": 99}},
        },
    )
    row = next(r for r in clamped["rows"] if r["capability"] == "capability-activation-audit")
    assert row["invocation_source"] == "ledger"
    assert row["invocation_count"] == 2
    assert type(row["invocation_count"]) is int
    assert row["situation_count"] == len(clamped["rows"])
    assert row["usable"] == len(clamped["rows"])

    unread = monitor.report(
        now=NOW,
        path=path,
        inputs={
            "edges": [],
            "populations": {"capability-activation-audit": {"usable": None}},
        },
    )
    unread_row = next(r for r in unread["rows"] if r["capability"] == "capability-activation-audit")
    assert unread_row["situation_count"] == len(unread["rows"])
    assert unread_row["usable"] is None


# --- the integrity section -----------------------------------------------------------------------


def test_the_integrity_header_counts_each_kind_with_blocking_and_drainable():
    rows = [
        _row(capability="a"),
        # An improvement candidate (95 usable, none acted on) on an inconsistent row: held, filed.
        _row(
            capability="b", usable=95, invocation_count=79, acted_on=0, outcome=0, outcome_success=0
        ),
        # Inconsistent and no improvement candidate: filed all the same (owner, 2026-12-22).
        _row(capability="e", acted_on=40),
        _row(capability="c", invocation_source="ledger"),
        {"capability": "d"},  # built on a path that skipped integrity_of
    ]
    summary = monitor.integrity_summary(rows, env={f.KILL_SWITCH: "1"})
    assert (summary["inconsistent"], summary["unverifiable"], summary["unclassified"]) == (2, 1, 1)
    assert (summary["blocking"], summary["drainable"]) == (2, 2)
    lines = monitor.format_integrity(summary)
    assert lines[0].startswith(
        "  integrity: 2 inconsistent, 1 unverifiable, 1 unclassified (of 5 rows; 1 consistent); "
        "blocking 2, drainable 2"
    )
    assert "    inconsistent: b: usable 95 > invocation 79" in lines
    off = monitor.integrity_summary(rows, env={f.KILL_SWITCH: "0"})
    assert (off["blocking"], off["drainable"]) == (2, 0)  # no drain: says so, never hides it


def test_the_drained_integrity_section_prints_zeros():
    summary = monitor.integrity_summary([_row(capability="a")], env={f.KILL_SWITCH: "1"})
    assert (summary["inconsistent"], summary["unverifiable"], summary["unclassified"]) == (0, 0, 0)
    assert (summary["blocking"], summary["drainable"], summary["test_events_excluded"]) == (0, 0, 0)
    assert monitor.format_integrity(summary)[0].startswith(
        "  integrity: 0 inconsistent, 0 unverifiable, 0 unclassified (of 1 rows; 1 consistent); "
        "blocking 0, drainable 0"
    )
    empty = monitor.integrity_summary([], env={f.KILL_SWITCH: "1"})
    assert (empty["rows"], empty["blocking"]) == (0, 0)


def test_every_reported_row_carries_an_integrity_verdict(tmp_path):
    path = _ledger(
        tmp_path,
        "testgen-lane",
        [{"type": "invocation", "ref": "r", "timestamp": IN}],
        first_ts=NOW - 200 * DAY,
    )
    section = monitor.report(now=NOW, path=path, inputs={"edges": []})
    assert section["integrity"]["unclassified"] == 0
    assert section["integrity"]["rows"] == len(section["rows"])
    assert monitor.format_lines(section)[2].startswith("  integrity: ")


def test_panel_artifacts_in_the_window_are_counted_and_an_absent_folder_is_zero(tmp_path):
    import adversarial

    folder = tmp_path / adversarial.PANEL_ARTIFACT_DIR
    assert monitor.adversarial_panel_count(NOW, tmp_path) == 0
    folder.mkdir()
    (folder / "a.json").write_text(json.dumps({"recorded_at": _iso(IN)}))
    (folder / "b.json").write_text(json.dumps({"recorded_at": _iso(NOW - 400 * DAY)}))
    (folder / "a.followup.json").write_text(json.dumps({"issue": 1}))
    assert monitor.adversarial_panel_count(NOW, tmp_path) == 1
    (folder / "c.json").write_text("{torn")
    assert monitor.adversarial_panel_count(NOW, tmp_path) is None


# --- demand since the mechanism went live ---------------------------------------------------------


def test_every_situation_chain_capability_is_counted_from_its_own_record():
    """Orchestrator#2099: rows with situation_chain must not fall through to Brain edge counts."""
    module = Path(monitor.__file__).read_text()
    acted_on = module[
        module.index("def acted_on_index") : module.index("def acted_on_window_index")
    ]
    acted_on_window = module[
        module.index("def acted_on_window_index") : module.index("\ndef report(")
    ]
    rolling_fallback = "outcome_counts(cid, own_edges_of(edges, cid))"
    window_fallback = "own = own_edges_of(edges, cid)"
    before_rolling_fallback = acted_on.split(rolling_fallback, 1)[0]
    before_window_fallback = acted_on_window.split(window_fallback, 1)[0]
    for fragment in (before_rolling_fallback, before_window_fallback):
        assert "STALL_HOOK_CAPABILITIES" in fragment
        assert "LANE_ARM_CAPABILITIES" in fragment
    assert monitor.ACTED_ON_SITUATION_CHAIN_CAPABILITIES >= frozenset(
        monitor.STALL_HOOK_CAPABILITIES
    ) | frozenset(monitor.LANE_ARM_CAPABILITIES)
    # cross-repo-coordination: PR-body fetch gates acted_on; must stay on the lane-arm path (#2099).
    assert monitor.PLAN_SECTION_CAPABILITY == "cross-repo-coordination"
    assert monitor.PLAN_SECTION_CAPABILITY in monitor.LANE_ARM_CAPABILITIES
    own_record_markers = (
        "ROUTE_WEIGHTS_EXPORT_CAPABILITY",
        "COMPARATIVE_TILT_CAPABILITY",
        "REVIEW_OUTCOMES_CAPABILITY",
        "COVERAGE_AUTOPILOT_CAPABILITY",
        "CORPUS_REVIEW_CAPABILITY",
        "RESEARCH_USAGE_GUARD_CAPABILITY",
        "AGY_CAPABILITY",
        "DELIBERATE_BREAK_CAPABILITY",
        "SYNTHESIS_CAPABILITY",
        "ROW_ACTS",
        "CONSUMER_ACT_SCOPES",
    )
    for marker in own_record_markers:
        assert marker in before_rolling_fallback, marker
    for body_fn in (monitor.acted_on_index, monitor.acted_on_window_index):
        body = inspect.getsource(body_fn)
        assert "_closer_hook_populations" in body
        assert "_lane_arm_populations" in body


def test_acted_on_index_equals_the_printed_row(tmp_path, monkeypatch):
    """Orchestrator#2282: 13 of 39 capabilities differed. Every declared row, with own records that
    disagree with the Brain's generic edges."""
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    db, path = tmp_path / "brain.db", tmp_path / "capabilities.json"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(capabilities, "REG", path)
    feedback._conn().close()
    ids = sorted({**capabilities.KNOWN_GATES, **capabilities.KNOWN_DECLARATIONS})
    capabilities.save(
        {cid: {**capabilities._blank_capability(cid), "status": "wired"} for cid in ids}, path
    )
    edges = [
        {"capability_id": cid, "accepted": 1, "created_ts": IN} for cid in ids for _ in range(9)
    ]
    acts = {"acted_on": 4, **dict.fromkeys(monitor.CLASS_FIELDS.values(), 0), "outcome_success": 1}
    real = monitor.collect_inputs

    def collected(**kwargs):
        assert kwargs["gh_fn"] is None, "the index never reads GitHub"
        inputs = real(**kwargs)
        inputs.update(edges=edges, closer_core_outcomes=acts, opener_core_outcomes=acts)
        return inputs

    monkeypatch.setattr(monitor, "collect_inputs", collected)
    index, _ = monitor.acted_on_index(db, NOW, ids)
    page = monitor.report(
        now=NOW, path=path, inputs=collected(now=NOW, gh_fn=None, repos=[], db=db)
    )
    printed = {r["capability"]: r["acted_on"] for r in page["rows"]}
    assert len(printed) > 30
    # Deliberate differences: GitHub completes these rows on the page, and the export's hosted
    # switches count for its renewal only (#2140).
    apart = {*monitor.ROW_ACTS, monitor.ROUTE_WEIGHTS_EXPORT_CAPABILITY}
    apart.add(monitor.RESEARCH_USAGE_GUARD_CAPABILITY)  # without a stopped request: None, never 0
    assert {c: index[c] for c in printed if c not in apart} == {
        c: acts for c, acts in printed.items() if c not in apart
    }
    assert index[monitor.CAPABILITY_ID] is None  # its weekly record is absent here: unmeasured
    assert (index["closer-core"], index["opener-core"]) == (4, 4)  # not the 9 generic edges


def test_the_page_is_read_once_and_its_failure_stays_with_its_own_rows(
    tmp_path, monkeypatch, capsys
):
    """Orchestrator#2282: the page takes 20 to 35 seconds. A row with a reader of its own keeps its
    figure when the page fails; a row that needs the page is unmeasured, never its Brain edges or a 0.
    """
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    db, path = tmp_path / "brain.db", tmp_path / "capabilities.json"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(capabilities, "REG", path)
    feedback._conn().close()
    ids = ["closer-core", monitor.REVIEW_OUTCOMES_CAPABILITY]
    capabilities.save(
        {cid: {**capabilities._blank_capability(cid), "status": "wired"} for cid in ids}, path
    )
    edges = [{"capability_id": "closer-core", "accepted": 1, "created_ts": IN}] * 9
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda *_args: {"edges": edges, "errors": [], "review_outcomes": {"acted_on": 5}},
    )
    monkeypatch.setattr(monitor, "collect_inputs", lambda **_kwargs: {})
    reads: list[int] = []

    def report(**_kwargs):
        reads.append(1)
        if len(reads) == 1:
            raise ValueError("a torn record")
        return {"rows": [{"capability": "closer-core", "acted_on": 4}]}

    monkeypatch.setattr(monitor, "report", report)
    index, _ = monitor.acted_on_index(db, NOW, ids)
    assert index == {"closer-core": None, monitor.REVIEW_OUTCOMES_CAPABILITY: 5}
    assert "page not read, ValueError: a torn record" in capsys.readouterr().err
    for _ in range(3):  # the failure was not kept, the reading is
        index, _ = monitor.acted_on_index(db, NOW, ids)
        assert index == {"closer-core": 4, monitor.REVIEW_OUTCOMES_CAPABILITY: 5}
    assert len(reads) == 2


def _brain_readers_with_situation_chain(db: Path) -> set[str]:
    """BRAIN_READERS whose population, read from a real Brain schema, carries a situation_chain."""
    with closing(sqlite3.connect(db)) as con:
        populations = monitor._brain_populations(con, NOW - monitor.WINDOW_DAYS * DAY, NOW)
    return {
        cid
        for cid in monitor.BRAIN_READERS
        if isinstance(populations.get(cid, {}).get("situation_chain"), Mapping)
    }


def test_every_brain_reader_with_a_situation_chain_ignores_miscounted_edges(tmp_path, monkeypatch):
    """Orchestrator#2126: the set comes from the populations, never from a marker list."""
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    feedback._conn().close()
    chained = _brain_readers_with_situation_chain(db)
    assert monitor.TESTGEN_CAPABILITY in chained, chained
    assert chained <= monitor.ACTED_ON_SITUATION_CHAIN_CAPABILITIES

    # Edges deliberately miscounted: nine accepted edges per capability, never its own record.
    miscounted = [
        {"capability_id": cid, "accepted": 1, "created_ts": IN} for cid in chained for _ in range(9)
    ]
    populations = {cid: {"demand": 3, "situation_chain": {"acted_on": 2}} for cid in chained}
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda *_args: {"edges": miscounted, "errors": [], "populations": populations},
    )
    index, _ = monitor.acted_on_index(db, NOW, sorted(chained))
    assert index == {cid: populations[cid]["situation_chain"]["acted_on"] for cid in chained}

    window = (NOW - monitor.WINDOW_DAYS * DAY, NOW)
    window_index, _ = monitor.acted_on_window_index(db, {cid: window for cid in chained})
    with closing(sqlite3.connect(db)) as con:
        rows = {cid: monitor.BRAIN_READERS[cid](con, *window) for cid in chained}
    assert window_index == {cid: rows[cid]["situation_chain"]["acted_on"] for cid in chained}
    assert window_index[monitor.TESTGEN_CAPABILITY] != 9


def test_stalls_before_the_first_stall_hook_print_beside_demand(tmp_path):
    hook_ts = IN
    rows = [
        {
            "ts": _iso(hook_ts - 3 * DAY),
            "items": [{"action": "repair-dispatch", "verdict": "UNMERGED", "target": "o/r#1"}],
        },
        {
            "ts": _iso(hook_ts),
            "items": [
                {"action": "repair-dispatch", "verdict": "UNMERGED", "target": "o/r#2"},
                {"target": "o/r#3", "stall_hook": {"invoke": ["stall-watcher"]}},
            ],
        },
    ]
    path = tmp_path / "rounds.jsonl"
    path.write_text("".join(json.dumps({**r, "summary": ""}) + "\n" for r in rows))
    got = monitor._closer_hook_populations(NOW, path)["stall-watcher"]
    assert got["demand"] == 2
    assert (got["demand_before_surface"], got["demand_before_surface_basis"]) == (1, "stalled")


# --- improvement questions: ratio first, instrument first (F5) ------------------------------------


def _vc(cap, **kw):
    row = {
        "capability": cap,
        "situation_count": None,
        "invocation_count": 500,
        "usable": None,
        "acted_on": 0,
        "outcome": 0,
        "outcome_success": 0,
        "outcome_open": 0,
        "outcome_awaiting_sweep": 0,
    }
    row.update(kw)
    return row


def _section(rows):
    return ci.section(
        {"value_chain": {"rows": rows}},
        raise_questions=False,
        now=NOW,
        env={},
        history_fn=lambda prefix: [],
        record_fn=lambda *a, **k: {},
    )


def test_the_lowest_conversion_is_asked_first_and_evidence_size_breaks_ties():
    rows = [
        _vc("big-but-converting", usable=400, acted_on=19),  # 4.75%
        _vc("small-converting-nothing", usable=12, acted_on=0),  # 0%
        _vc("mid", usable=100, acted_on=3),  # 3%
    ]
    sec = _section(rows)
    assert [it["key"] for it in sec["would_raise"]] == ["small-converting-nothing", "mid"]
    assert [it["key"] for it in sec["held_by_cap"]] == ["big-but-converting"]


def test_an_inconsistent_row_is_held_for_the_instrument_never_asked():
    rows = [
        _vc("broken-reader", usable=11640, acted_on=0, integrity="inconsistent"),
        _vc("real", usable=50, acted_on=0, integrity="consistent"),
    ]
    sec = _section(rows)
    assert [it["key"] for it in sec["would_raise"]] == ["real"]
    assert [it["key"] for it in sec["held_for_instrument"]] == ["broken-reader"]
    assert "held for instrument: 1" in sec["lines"][0]
    assert any(line.startswith("  held for instrument: broken-reader") for line in sec["lines"])
    drained = _section([_vc("real", usable=50, acted_on=0, integrity="consistent")])
    assert "held for instrument: 0" in drained["lines"][0]


# --- the drain: one agent issue per inconsistent row ----------------------------------------------


def _switch_review(tmp, rows, *, integrity=True):
    section = {"rows": rows}
    if integrity:
        section["integrity"] = monitor.integrity_summary(rows, env={f.KILL_SWITCH: "1"})
    (tmp / f.ARTIFACTS[f.VALUE_CHAIN]).write_text(
        json.dumps({"generated_at": NOW, "value_chain": section})
    )


def test_an_inconsistent_row_becomes_one_issue_and_closes_when_the_row_is_consistent(tmp_path):
    from test_instrument_findings import ENV, FakeGH

    held = dict(acted_on=0, outcome=0, outcome_success=0)
    _switch_review(
        tmp_path,
        [
            _row(capability="offload", usable=11640, invocation_count=1601, **held),
            _row(capability="not-a-candidate", acted_on=40),  # inconsistent, never asked: filed too
        ],
    )
    gh = FakeGH()
    first = f.reconcile(f.VALUE_CHAIN, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    assert (first["findings"], first["created"], first["open"]) == (2, 2, 2)
    issue = next(i for i in gh.issues.values() if "offload" in i["title"])
    assert f.marker(f.VALUE_CHAIN, "offload", "inconsistent_chain") in issue["body"]
    assert "usable 11640 > invocation 1601" in issue["body"]
    assert "Do not edit or loosen the consistency check" in issue["body"]
    _switch_review(tmp_path, [_row(capability="offload")])
    second = f.reconcile(f.VALUE_CHAIN, gh=gh, now=NOW + 60, state_dir=tmp_path, env=ENV)
    assert (second["findings"], second["closed"], second["open"]) == (0, 2, 0)


def _reconciler(tmp_path):
    """run(rows, at, shown=rows): one weekly artifact, integrity over `rows`, displaying `shown`."""
    from test_instrument_findings import ENV, FakeGH

    gh = FakeGH()

    def run(rows, at, shown=None, **section):
        section = {
            "rows": rows if shown is None else shown,
            "integrity": monitor.integrity_summary(rows, env=ENV),
            **section,
        }
        (tmp_path / f.ARTIFACTS[f.VALUE_CHAIN]).write_text(
            json.dumps({"generated_at": at, "value_chain": section})
        )
        return f.reconcile(f.VALUE_CHAIN, gh=gh, now=at, state_dir=tmp_path, env=ENV)

    return gh, run


BAD = dict(capability="offload", usable=99, invocation_count=1)
UNREAD = dict(capability="offload", usable=None, acted_on=None)


def test_an_unread_column_never_clears_the_finding_that_compared_it(tmp_path):
    """Orchestrator#1954: a locked Brain leaves the steps None, nothing is inconsistent, and every
    open issue closed as cleared. No number of unread runs may do that."""
    gh, run = _reconciler(tmp_path)
    run([_row(**BAD)], NOW)
    for i in range(1, 6):
        got = run([_row(**UNREAD)], NOW + 60 * i)
        assert (got["closed"], got["open"], got["held_unread"]) == (0, 1, 1)
    (rec,) = f.load_record(tmp_path)["findings"].values()
    assert rec["cleared_ts"] is None
    # Read again and consistent: that clears it.
    assert run([_row(capability="offload")], NOW + 600)["closed"] == 1


def test_a_repair_that_leaves_the_column_unmeasured_clears_when_its_pr_closes_the_issue(tmp_path):
    """The hold's drain, exercised while the hold stands. A later inconsistent run reopens it."""
    gh, run = _reconciler(tmp_path)
    run([_row(**BAD)], NOW)
    assert run([_row(**UNREAD)], NOW + 60)["held_unread"] == 1
    (issue,) = gh.issues.values()
    issue.update(state="closed", state_reason="completed")
    got = run([_row(**UNREAD)], NOW + 120)
    assert (got["open"], got.get("held_unread")) == (0, None)
    assert run([_row(**BAD)], NOW + 180)["reopened"] == 1


def test_an_unread_step_the_finding_never_compared_does_not_hold_it(tmp_path):
    gh, run = _reconciler(tmp_path)
    run([_row(**BAD)], NOW)
    assert run([_row(capability="offload", outcome_success=None)], NOW + 60)["closed"] == 1


def test_a_second_violation_does_not_forget_an_earlier_unread_comparison(tmp_path):
    """usable > invocation opens the issue; invocation goes unread while success > outcome appears;
    then the second clears with invocation still unread. The first was never compared again."""
    gh, run = _reconciler(tmp_path)
    run([_row(**BAD)], NOW)
    second = dict(capability="offload", invocation_count=None, outcome=1, outcome_success=2)
    assert run([_row(**second)], NOW + 60)["open"] == 1
    got = run([_row(capability="offload", invocation_count=None)], NOW + 120)
    assert (got["closed"], got["held_unread"]) == (0, 1)
    # The other half of the pair unread is no comparison either.
    got = run([_row(capability="offload", usable=None)], NOW + 180)
    assert (got["closed"], got["held_unread"]) == (0, 1)
    assert run([_row(capability="offload")], NOW + 240)["closed"] == 1
    # A new episode starts with its own columns only.
    run([_row(capability="offload", outcome=1, outcome_success=2)], NOW + 300)
    assert run([_row(capability="offload", usable=None)], NOW + 360)["closed"] == 1


def _forget_columns(tmp_path):
    record = f.load_record(tmp_path)
    for rec in record["findings"].values():
        rec.pop("columns")  # as a record written before `columns` existed
    f._write_record(record, tmp_path)


def test_a_record_without_columns_stays_held_through_another_violation(tmp_path):
    gh, run = _reconciler(tmp_path)
    run([_row(**BAD)], NOW)
    _forget_columns(tmp_path)
    second = dict(capability="offload", invocation_count=None, outcome=1, outcome_success=2)
    run([_row(**second)], NOW + 60)
    got = run([_row(capability="offload", invocation_count=None)], NOW + 120)
    assert (got["closed"], got["held_unread"]) == (0, 1)
    assert run([_row(capability="offload")], NOW + 180)["closed"] == 1


def test_closing_the_issue_settles_what_it_compared_even_when_it_is_reopened(tmp_path):
    """The repair closes the issue and leaves `invocation_count` unmeasured; another violation reopens
    it, then clears. The closed comparison must not hold it again."""
    gh, run = _reconciler(tmp_path)
    run([_row(**BAD)], NOW)
    (issue,) = gh.issues.values()
    issue.update(state="closed", state_reason="completed")
    second = dict(capability="offload", invocation_count=None, outcome=1, outcome_success=2)
    assert run([_row(**second)], NOW + 60)["reopened"] == 1
    assert run([_row(capability="offload", invocation_count=None)], NOW + 120)["closed"] == 1


def test_a_second_reader_the_row_never_had_is_not_an_unread_column(tmp_path):
    gh, run = _reconciler(tmp_path)
    plain, failed = _row(capability="offload"), _row(capability="offload", primary_count=None)
    plain.pop("primary_count", None)
    assert monitor.integrity_summary([plain])["unread"] == {}
    assert monitor.integrity_summary([failed])["unread"] == {"offload": ["primary_count"]}
    run([_row(**BAD)], NOW)
    _forget_columns(tmp_path)
    assert run([plain], NOW + 60)["closed"] == 1


def test_a_run_that_displays_no_row_still_files_the_ones_it_judged(tmp_path):
    gh, run = _reconciler(tmp_path)
    assert run([_row(**BAD)], NOW, shown=[])["created"] == 1
    assert run([_row(capability="offload")], NOW + 60, shown=[])["closed"] == 1


def test_a_row_hidden_from_display_still_holds_its_finding(tmp_path):
    """switch_review drops some expiry-retired rows from `rows`; integrity counts them all."""
    gh, run = _reconciler(tmp_path)
    other = _row(capability="shown")
    run([_row(**BAD), other], NOW)
    got = run([_row(**UNREAD), other], NOW + 60, shown=[other])
    assert (got["closed"], got["held_unread"]) == (0, 1)


def test_a_run_whose_whole_input_read_failed_opens_and_clears_nothing(tmp_path):
    gh, run = _reconciler(tmp_path)
    run([_row(**BAD)], NOW)
    fallback = _row(capability="research-usage-guard", usable=132, invocation_count=125)
    assert "skipped" in run([fallback], NOW + 60, inputs_unread=True)
    assert "skipped" in run([], NOW + 120)
    assert len(gh.issues) == 1
    ledger = tmp_path / "capabilities.json"
    monitor.capabilities.register("offload", {"status": "shadow"}, ledger)
    rep = monitor.report(now=NOW, path=ledger, inputs={"errors": [], "collection_failed": True})
    assert rep["inputs_unread"] is True
    # The weekly review is what marks it, in the one place that catches the failed collection.
    source = (monitor.Path(monitor.__file__).parent / "switch_review.py").read_text()
    assert source.count('"collection_failed": ' + "True") == 1


def test_an_artifact_without_integrity_verdicts_clears_nothing(tmp_path):
    from test_instrument_findings import ENV, FakeGH

    _switch_review(
        tmp_path,
        [
            _row(
                capability="offload",
                usable=99,
                invocation_count=1,
                acted_on=0,
                outcome=0,
                outcome_success=0,
            )
        ],
    )
    gh = FakeGH()
    f.reconcile(f.VALUE_CHAIN, gh=gh, now=NOW, state_dir=tmp_path, env=ENV)
    _switch_review(tmp_path, [], integrity=False)
    got = f.reconcile(f.VALUE_CHAIN, gh=gh, now=NOW + 60, state_dir=tmp_path, env=ENV)
    assert got["skipped"] == "switch-review.json carries no value-chain integrity verdicts"
    assert [i["state"] for i in gh.issues.values()] == ["open"]


def test_the_tick_reconciles_the_value_chain_after_the_switch_review():
    import paths

    script = (paths.REPO_ROOT / "orchestrate.sh").read_text()
    needle = "reconcile --instrument " + "value-chain-monitor"
    assert script.count(needle) == 1
    assert script.index("switch_review.py") < script.index(needle)
