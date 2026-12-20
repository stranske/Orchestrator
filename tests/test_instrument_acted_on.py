"""acted_on for two instruments whose findings nothing was seen acting on (2026-12-13).

value-chain-monitor: a merged Orchestrator PR that QUOTES a row line acts on the monitor's finding;
its outcome is the quoted row still graded, its success the quoted break now later in the chain.
feature-scan: an admission preflight whose dedup scan named an existing structure acts on the
scan's finding; its outcome is the capability registered, its success the row's notes citing a
match. Both read from records that already exist; neither adds a store.
"""

from __future__ import annotations

import json

import capabilities
import value_chain_monitor as monitor

NOW = 1_800_000_000
DAY = 86400

ROW = (
    "  switch-review: demand 6; invocation 6; usable 4; acted_on 0; outcome 0; success 0; "
    "first_break not_acted_on"
)


def _iso(ts: int) -> str:
    import datetime as dt

    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _gh(nodes, *, ok=True):
    calls = []

    def gh_fn(args):
        calls.append(args)
        page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}
        return ok, json.dumps({"data": {"search": page}}), ""

    gh_fn.calls = calls
    return gh_fn


def test_a_row_line_is_a_quote_and_a_bare_mention_is_not():
    assert monitor.quoted_rows("Before:\n" + ROW + "\n") == [("switch-review", "not_acted_on")]
    assert monitor.quoted_rows("> " + ROW.strip()) == [("switch-review", "not_acted_on")]
    assert monitor.quoted_rows("the first_break moved to works") == []
    assert monitor.quoted_rows(None) == []


def test_citations_keep_merged_in_window_prs_that_quote_a_row():
    gh_fn = _gh(
        [
            {"number": 7, "mergedAt": _iso(NOW - DAY), "body": ROW},
            {"number": 8, "mergedAt": _iso(NOW - DAY), "body": "first_break mentioned only"},
            {"number": 9, "mergedAt": _iso(NOW - 40 * DAY), "body": ROW},
            {"number": 10, "mergedAt": None, "body": ROW},
            {},
        ]
    )
    cites = monitor.monitor_citations(gh_fn, NOW - 30 * DAY, NOW)
    assert cites == [{"pr": 7, "merged_at": NOW - DAY, "rows": [("switch-review", "not_acted_on")]}]
    assert "stranske/Orchestrator" in gh_fn.calls[0][-1]
    assert monitor.monitor_citations(_gh([], ok=False), NOW - DAY, NOW) is None


def test_the_chain_counts_a_break_that_moved_later_as_success():
    cites = [
        {"pr": 1, "rows": [("switch-review", "not_acted_on")]},  # now works: moved later
        {"pr": 2, "rows": [("feature-scan", "not_acted_on")]},  # unchanged
        {"pr": 3, "rows": [("codemod-campaign", "unmeasured")]},  # quoted unranked: no outcome
        {"pr": 4, "rows": [("gone-row", "unusable")]},  # no current row: no outcome
    ]
    rows = [
        {"capability": "switch-review", "first_break": "works"},
        {"capability": "feature-scan", "first_break": "not_acted_on"},
        {"capability": "codemod-campaign", "first_break": "not_offered"},
    ]
    assert monitor.monitor_citation_chain(cites, rows) == {
        "acted_on": 4,
        "outcome": 2,
        "outcome_success": 1,
    }
    assert monitor.monitor_citation_chain([], rows) == {
        "acted_on": 0,
        "outcome": 0,
        "outcome_success": 0,
    }
    unread = monitor.monitor_citation_chain(None, rows)
    assert unread == {"acted_on": None, "outcome": None, "outcome_success": None}


def test_the_monitor_row_reads_its_citations(tmp_path):
    path = tmp_path / "capabilities.json"
    for name in ("value-chain-monitor", "switch-review"):
        capabilities.register(name, {"status": "wired"}, path)
    cites = [{"pr": 1, "rows": [("switch-review", "unusable")]}]
    rep = monitor.report(now=NOW, path=path, env={}, inputs={"monitor_citations": cites})
    own = next(r for r in rep["rows"] if r["capability"] == "value-chain-monitor")
    assert own["acted_on"] == 1, own
    assert "quoting a row" in own["success_scope"]
    without = monitor.report(now=NOW, path=path, env={}, inputs={})
    own = next(r for r in without["rows"] if r["capability"] == "value-chain-monitor")
    assert "success_scope" not in own or "quoting a row" not in own["success_scope"]


def _write_runs(state, rows):
    import capability_admission

    (state / capability_admission.PREFLIGHT_RUNS_NAME).write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )


def test_feature_scan_acted_on_is_a_preflight_that_showed_a_hit(tmp_path):
    absent = monitor._preflight_hits(tmp_path, NOW)
    chain = monitor._feature_scan_chain(absent, {})
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (0, 0, 0)
    assert "no CLI preflight ran" in chain["scope_note"]
    _write_runs(
        tmp_path,
        [
            {"ts": NOW - DAY, "capability_id": "new-cap", "hits": 2, "matched": ["router.py"]},
            {"ts": NOW - DAY, "capability_id": "other-cap", "hits": 1, "matched": ["claims.py"]},
            {"ts": NOW - DAY, "capability_id": "no-hit", "hits": 0, "matched": []},
            {"ts": NOW - 100 * DAY, "capability_id": "old", "hits": 3, "matched": ["x.py"]},
            "not json",
        ],
    )
    hits = monitor._preflight_hits(tmp_path, NOW)
    ledger = {
        "new-cap": {"notes": "dedup: exists at router.py; extending"},
        "other-cap": {"notes": "dedup: checked; building new"},
    }
    chain = monitor._feature_scan_chain(hits, ledger)
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (2, 2, 1)
    assert "scope_note" not in chain
    assert monitor._feature_scan_chain({"status": "unreadable", "runs": None}, ledger) == {
        "acted_on": None,
        "outcome": None,
        "outcome_success": None,
    }


def test_the_ledger_pass_turns_the_hits_into_the_rows_chain():
    populations = {
        monitor.FEATURE_SCAN_CAPABILITY: {
            "demand": 5,
            "usable": 3,
            "preflight_hits": {"status": "ok", "runs": [{"capability_id": "c", "matched": ["m"]}]},
        }
    }
    out = monitor._ledger_populations({"c": {"notes": "m"}}, {"populations": populations}, NOW)
    row = out[monitor.FEATURE_SCAN_CAPABILITY]
    assert "preflight_hits" not in row
    assert row["situation_chain"]["acted_on"] == 1
    assert row["situation_chain"]["outcome_success"] == 1


def _registration_event(name, capabilities_mod, monkeypatch, record):
    monkeypatch.setenv("ORCH_ADMISSION_PREFLIGHT_RUNS", str(record))
    rows: dict = {}
    capabilities_mod._seed_declared_rows(rows, NOW)
    return rows[name]["event_history"][-1]


def test_registration_records_whether_its_preflight_ran(tmp_path, monkeypatch):
    import capabilities

    name = capabilities.declared_row_ids()[0]
    record = tmp_path / "runs.jsonl"
    # no record at all: no preflight has ever run here, a measured zero
    assert _registration_event(name, capabilities, monkeypatch, record)["preflight_runs"] == 0
    record.write_text(
        json.dumps({"ts": NOW, "capability_id": name, "hits": 0}) + "\n" + "not json\n",
        encoding="utf-8",
    )
    assert _registration_event(name, capabilities, monkeypatch, record)["preflight_runs"] == 1
    other = tmp_path / "other.jsonl"
    other.write_text(json.dumps({"ts": NOW, "capability_id": "x"}) + "\n", encoding="utf-8")
    assert _registration_event(name, capabilities, monkeypatch, other)["preflight_runs"] == 0
    # unreadable is unknown, never "did not run"
    assert _registration_event(name, capabilities, monkeypatch, tmp_path)["preflight_runs"] is None


def test_feature_scan_row_shows_the_registration_gap():
    def row(**event):
        return {
            "event_history": [
                {"type": "declaration_registered", "timestamp": NOW - DAY, **event},
            ]
        }

    ledger = {
        "ran": row(preflight_runs=2),
        "skipped": row(preflight_runs=0),
        "blind": row(preflight_runs=None),
        "old": row(),
        "ancient": {
            "event_history": [{"type": "declaration_registered", "timestamp": NOW - 200 * DAY}]
        },
    }
    absent = {"status": "absent", "runs": []}
    chain = monitor._feature_scan_chain(absent, ledger, NOW)
    assert chain["registration_preflight"] == {
        "registered": 4,
        "ran": 1,
        "not_run": 1,
        "unknown": 1,
        "unrecorded": 1,
    }
    assert "no admission preflight record on this machine" not in chain["scope_note"]
    assert "did not run for 1" in chain["scope_note"]
    # no registered row in the window: the old absent-record note stands
    quiet = monitor._feature_scan_chain(absent, {}, NOW)
    assert "no CLI preflight ran" in quiet["scope_note"]


def test_registration_gap_is_reported_when_the_scan_record_is_unreadable():
    ledger = {
        "skipped": {
            "event_history": [
                {"type": "declaration_registered", "timestamp": NOW - DAY, "preflight_runs": 0}
            ]
        }
    }
    chain = monitor._feature_scan_chain({"status": "unreadable", "runs": None}, ledger, NOW)
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (None, None, None)
    assert chain["registration_preflight"]["not_run"] == 1
    assert "did not run for 1" in chain["scope_note"]


def test_a_fresh_ledger_stamps_its_gate_registrations_too(tmp_path, monkeypatch):
    gate = sorted(capabilities.KNOWN_GATES)[0]
    record = tmp_path / "runs.jsonl"
    record.write_text(json.dumps({"ts": NOW, "capability_id": gate}) + "\n", encoding="utf-8")
    monkeypatch.setenv("ORCH_ADMISSION_PREFLIGHT_RUNS", str(record))
    rows = capabilities.load(tmp_path / "ledger.json", create=True)
    events = [e for e in rows[gate]["event_history"] if e["type"] == "gate_registered"]
    assert events and events[-1]["preflight_runs"] == 1
