"""Demand and usable populations recorded by components other than the capability (2026-12-10).

Each population must count situations whether or not the capability fired, and an unread source must
print as unmeasured (None), never as a measured zero (CLAUDE.md §6, A1)."""

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import value_chain_monitor as monitor

NOW = 1_800_000_000
IN = NOW - 3600
OLD = NOW - (monitor.WINDOW_DAYS + 5) * 86400


def _brain(path):
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE runs (run_id TEXT, ts INTEGER, task_type TEXT, agent TEXT, mode TEXT);
        CREATE TABLE run_pushes (run_id TEXT, status TEXT, branches_json TEXT);
        CREATE TABLE execution_attempts (run_id TEXT, operation_role TEXT, status TEXT);
        CREATE TABLE route_weights (version INTEGER, ts INTEGER, task_type TEXT, agent TEXT, n_obs REAL);
        CREATE TABLE research_subjects (subject_id TEXT, created_ts INTEGER);
        """)
    runs = [
        ("t1", IN, "testgen", "codex", "local"),  # lane run, pushed: usable
        ("t2", IN, "testgen", "codex", "local"),  # lane run, empty push record: not usable
        ("t3", IN, "testgen", "codex", "remote"),  # a situation the lane never entered
        ("t4", OLD, "testgen", "codex", "local"),  # out of window
        ("o1", IN, "review", "gemini", "offload"),  # offload, completed worker
        ("o2", IN, "review", "claude", "full"),  # a bounded job not offloaded
        (
            "o3",
            IN,
            "role:triage",
            "gemini",
            "role",
        ),  # role record: its backend run is counted instead
        ("g1", IN, "implement", "gemini", "remote"),  # remote gemini: outside isolation
    ]
    con.executemany("INSERT INTO runs VALUES (?,?,?,?,?)", runs)
    con.executemany(
        "INSERT INTO run_pushes VALUES (?,?,?)",
        [("t1", "read", '["codex/x"]'), ("t2", "read", "[]")],
    )
    con.execute("INSERT INTO execution_attempts VALUES ('o1','worker','complete')")
    con.executemany(
        "INSERT INTO route_weights VALUES (?,?,?,?,?)",
        [
            (1, OLD, "implement", "codex", 1),
            (2, IN, "implement", "codex", 2),
            (2, IN, "review", "codex", 30),
        ],
    )
    con.executemany("INSERT INTO research_subjects VALUES (?,?)", [("s1", IN), ("s2", OLD)])
    con.commit()
    return con


def test_brain_populations_count_situations_independent_of_invocation(tmp_path):
    con = _brain(tmp_path / "b.db")
    got = monitor._brain_populations(con, NOW - monitor.WINDOW_DAYS * 86400, NOW)
    assert got["testgen-lane"]["demand"] == 3 and got["testgen-lane"]["usable"] == 1
    assert got["offload"]["demand"] == 2 and got["offload"]["usable"] == 1
    # gemini o1 (offload) and o3 (role) build a local command; remote g1 runs on GitHub, outside it.
    assert got["agy-runtime-isolation"]["demand"] == 2
    assert got["agy-runtime-isolation"]["usable"] == 1
    assert (
        got["research-scheduler"]["demand"] == 1
    )  # latest version's cells below the prior strength
    assert got["abcd-experiment"]["demand"] == 1
    assert "usable" not in got["research-scheduler"]  # declared by usable_signal, not overridden


def test_brain_population_unread_is_unmeasured_not_zero(tmp_path):
    con = sqlite3.connect(tmp_path / "empty.db")  # no tables at all
    got = monitor._brain_populations(con, 0, NOW)
    assert all(row.get("demand") is None and row.get("usable") is None for row in got.values())
    assert monitor.situation_count("testgen-lane", {"populations": got}) is None
    assert (
        monitor.situation_count("testgen-lane", {"populations": {"testgen-lane": {"demand": 0}}})
        == 0
    )


def _iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


def test_closer_hook_populations_read_the_closers_journal(tmp_path):
    items = [
        {"action": "repair-dispatch", "verdict": "UNMERGED", "target": "o/r#1"},  # pre-hook stall
        {
            "action": "repair-dispatch",
            "verdict": "UNMERGED",
            "target": "o/r#2",
            "stall_hook": {
                "hook": "closer:stall",
                "invoke": ["redirect-plan", "live-keepalive-supervisor"],
                "hold": ["redirect-policy"],
                "not_applicable": ["stall-watcher"],
            },
        },
        {"action": "complete", "verdict": "PASS", "target": "o/r#3"},
        {
            "action": "judge",
            "target": "o/r#4",
            "judge_hook": {
                "invoke": ["partitioned-review"],
                "ran": {"partitioned-review": {"status": "complete", "findings": 3}},
            },
            "judge": {"decision": "followup"},
        },
        {
            "action": "judge",
            "target": "o/r#5",
            "judge_hook": {"ran": {"partitioned-review": {"status": "failed", "findings": 0}}},
        },
    ]
    path = tmp_path / "rounds.jsonl"
    path.write_text(
        json.dumps({"ts": _iso(IN), "items": items, "summary": ""})
        + "\n"
        + json.dumps(
            {
                "ts": _iso(OLD),
                "items": [{"action": "repair-dispatch", "verdict": "UNMERGED", "target": "o/r#9"}],
                "summary": "",
            }
        )
        + "\n"
    )
    got = monitor._closer_hook_populations(NOW, path)
    assert got["stall-watcher"] == {**got["stall-watcher"], "demand": 2, "usable": 0}
    assert got["redirect-policy"]["usable"] == 1  # the hold arm's text is usable output
    assert got["redirect-plan"]["usable"] == 1
    assert got["live-keepalive-supervisor"]["usable"] == 1
    assert got["partitioned-review"]["demand"] == 2 and got["partitioned-review"]["usable"] == 1
    # o/r#4 drew the invoke arm and the judge ruled with its review; o/r#5's arm is not recorded.
    assert got["partitioned-review"]["invoked"] == ["o/r#4"]
    assert got["partitioned-review"]["acted"] == {"o/r#4": IN}
    assert monitor._closer_hook_populations(NOW, tmp_path / "missing.jsonl") is None


def test_a_stall_hook_row_reads_invocation_to_success_in_the_closer_stall_situation(tmp_path):
    """2026-12-10: live-keepalive-supervisor's row read invocation 79 (67 daily tick phases) and
    acted_on 4 / success 0 (November issue closures) beside a stall-scoped demand and usable. The
    whole chain is now read at closer:stall, from the closer's journal and its disposition log."""
    sup = "live-keepalive-supervisor"

    def stall(target, **arms):
        return {
            "action": "repair-dispatch",
            "verdict": "UNMERGED",
            "target": target,
            "stall_hook": {"hook": "closer:stall", **arms},
        }

    first, later = IN - 600, IN
    path = tmp_path / "rounds.jsonl"
    path.write_text(
        json.dumps({"ts": _iso(first), "items": [stall("o/r#1", invoke=[sup])], "summary": ""})
        + "\n"
        + json.dumps(
            {
                "ts": _iso(later),
                "items": [
                    stall("o/r#1", invoke=[sup]),  # its second continuation: one PR
                    stall("o/r#2", invoke=[sup]),
                    stall("o/r#3", invoke=[sup]),
                    stall("o/r#4", hold=[sup]),  # text withheld: usable, never acted on
                    stall("o/r#5", not_applicable=[sup]),  # consulted, nothing to say
                ],
                "summary": "",
            }
        )
        + "\n"
    )
    outcomes = tmp_path / "outcomes.jsonl"
    rows = [
        {"issue": "o/r#1", "disposition": "met", "ts": first + 1},  # after its FIRST dispatch
        {"issue": "o/r#2", "disposition": "parked", "ts": later + 1},
        {"issue": "o/r#3", "disposition": "met", "ts": later - 1},  # before it: not this stall
        {"issue": "o/r#4", "disposition": "met", "ts": later + 1},  # hold arm: not acted on
    ]
    outcomes.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    got = monitor._closer_hook_populations(NOW, path, outcomes)[sup]
    assert (got["demand"], got["usable"]) == (5, 4)
    chain = got["situation_chain"]
    assert chain["invocation_count"] == 5 and chain["acted_on"] == 3
    assert (chain["outcome"], chain["outcome_open"], chain["outcome_success"]) == (2, 1, 1)
    # The disposition log unread: outcome unmeasured, never zero; the journal's counts stand.
    unread = monitor._closer_hook_populations(NOW, path, tmp_path / "absent.jsonl")[sup]
    assert unread["situation_chain"]["acted_on"] == 3
    assert unread["situation_chain"]["outcome"] is None
    assert unread["situation_chain"]["outcome_success"] is None

    import capabilities

    ledger = tmp_path / "caps.json"
    capabilities.register(sup, {"status": "generated"}, path=ledger)
    inputs = {"edges": [], "populations": {sup: got}}
    report = monitor.report(now=NOW, path=ledger, inputs=inputs)
    row = next(r for r in report["rows"] if r["capability"] == sup)
    assert (row["invocation_count"], row["usable"], row["acted_on"]) == (5, 4, 3)
    assert row["outcome_success"] == 1 and row["first_break"] == "works"
    line = next(line for line in monitor.format_lines(report) if line.startswith(f"  {sup}:"))
    assert "success 1 (stalled PRs continued with its text that then merged" in line, line
    assert "not counted here" in line, line


def test_synthesis_population_reads_evaluated_experiments(tmp_path):
    def exp(name, launched, phase=None, evaluated=True):
        d = tmp_path / name
        d.mkdir()
        (d / "meta.json").write_text(json.dumps({"launched_ts": launched}))
        if evaluated:
            (d / "eval-maps.json").write_text("{}")
        if phase:
            (d / "synthesis-promotion.json").write_text(json.dumps({"delivery_phase": phase}))

    exp("a", IN, "durable")
    exp("b", IN, "discarded")
    exp("c", IN, evaluated=False, phase="merged")  # never evaluated: not a situation
    exp("d", OLD, "merged")
    got = monitor._synthesis_population(NOW, tmp_path)
    assert got["demand"] == 2 and got["usable"] == 1
    assert monitor._synthesis_population(NOW, tmp_path / "absent")["demand"] == 0


def test_report_takes_usable_from_the_population(tmp_path):
    import capabilities

    ledger = tmp_path / "caps.json"
    capabilities.register("testgen-lane", {"status": "generated"}, path=ledger)
    inputs = {
        "edges": [],
        "populations": {"testgen-lane": {"demand": 4, "usable": 2, "usable_scope": "scope"}},
    }
    row = next(
        r
        for r in monitor.report(now=NOW, path=ledger, inputs=inputs)["rows"]
        if r["capability"] == "testgen-lane"
    )
    assert row["situation_count"] == 4 and row["usable"] == 2 and "usable_reason" not in row
    assert any(
        "usable 2 (scope)" in line
        for line in monitor.format_lines(monitor.report(now=NOW, path=ledger, inputs=inputs))
    )


def test_issue_task_type_situations_use_the_routers_classifier():
    def issue(labels, in_window=True):
        return {"labels": {"nodes": [{"name": n} for n in labels]}, "in_window": in_window}

    issues = [
        issue(["runtime-ac"]),
        issue(["type:runtime-ac"]),
        issue(["runtime-ac"], in_window=False),  # open but filed before the window
        issue(["cross-repo"]),
        issue(["bug"]),
    ]
    assert monitor.situation_count("runtime-ac-checks", {"fleet_issues": issues}) == 2
    assert monitor.situation_count("runtime-ac-checks", {"fleet_issues": None}) is None
    assert monitor.situation_count("runtime-ac-checks", {"fleet_issues": []}) == 0


def test_an_unmeasured_row_prints_what_it_would_need():
    row = {
        "capability": "repo-playbook",
        "situation_count": None,
        "invocation_count": 1,
        "usable": None,
        "acted_on": 0,
        "outcome": 0,
        "outcome_success": 0,
        "first_break": None,
        "input_off": [],
    }
    line = next(x for x in monitor.format_lines({"rows": [row]}) if "repo-playbook" in x)
    assert "first_break unmeasured (usable would need a per-run record" in line
    row["first_break"] = "works"
    line = next(x for x in monitor.format_lines({"rows": [row]}) if "repo-playbook" in x)
    assert "would need" not in line


def test_merged_pr_populations_read_fleet_shape_facts(tmp_path):
    facts = {
        "o/r#1": {"merged_ts": IN, "paths": ["src/auth/login.py"], "additions": 3, "deletions": 1},
        "o/r#2": {"merged_ts": IN, "paths": ["web/App.tsx"], "additions": 3, "deletions": 1},
        "o/r#3": {"merged_ts": IN, "paths": ["web/App.test.tsx"], "additions": 3, "deletions": 1},
        "o/r#4": {"merged_ts": OLD, "paths": ["web/x.css", "src/auth/a.py"]},
        "o/r#5": {"merged_ts": None, "paths": ["web/y.css"]},  # open PR: not a merge
    }
    path = tmp_path / "fleet-shapes-facts.json"
    path.write_text(json.dumps({"facts": facts}))
    got = monitor._merged_pr_populations(NOW, path)
    assert got["adversarial-review"]["demand"] == 1  # the auth path; tests and old merges are not
    assert got["frontend-verifier"]["demand"] == 1  # App.tsx; a UI test file is not a served UI
    missing = monitor._merged_pr_populations(NOW, tmp_path / "absent.json")
    assert missing["adversarial-review"]["demand"] is None


def _exp(root, name, launched, phase=None, meta=None):
    d = root / name
    d.mkdir()
    (d / "meta.json").write_text(
        meta if meta is not None else json.dumps({"launched_ts": launched})
    )
    (d / "eval-maps.json").write_text("{}")
    if phase is not None:
        (d / "synthesis-promotion.json").write_text(
            phase
            if phase.startswith("{") or phase == "torn"
            else json.dumps({"delivery_phase": phase})
        )


def test_synthesis_usable_survives_hand_off_and_unread_state_is_unknown(tmp_path):
    _exp(tmp_path, "a", IN, "delegated_or_pr")  # candidate handed to delivery: still usable
    _exp(tmp_path, "b", IN, "candidate_ready")
    assert monitor._synthesis_population(NOW, tmp_path)["usable"] == 2
    _exp(tmp_path, "c", IN, "torn")  # existing but unreadable promotion state
    got = monitor._synthesis_population(NOW, tmp_path)
    assert got["demand"] == 3 and got["usable"] is None
    bad = tmp_path / "bad"
    bad.mkdir()
    _exp(bad, "x", IN, meta="{not json")  # an unread experiment may be a situation
    assert monitor._synthesis_population(NOW, bad) == {"demand": None, "usable": None}


def test_capacity_ledger_torn_lines_never_read_as_a_measured_zero(tmp_path):
    path = tmp_path / "ledger.ndjson"
    path.write_text('{"event": "start", "run_id": "r1", "ts": ' + str(IN) + "\n")  # torn only
    assert monitor._capacity_ledger_runs(NOW, path) is None
    path.write_text("")
    assert monitor._capacity_ledger_runs(NOW, path) == {
        "start": set(),
        "complete": set(),
        "torn": set(),
    }
    lines = [
        {"event": "start", "run_id": "r1", "ts": IN},
        {"event": "start", "run_id": "r2", "ts": IN},
        {"event": "complete", "run_id": "r1", "ts": IN},
        {"event": "complete", "run_id": "r2", "ts": IN},
        {"event": "start", "run_id": "r3", "ts": OLD},
    ]
    path.write_text("\n".join(json.dumps(x) for x in lines) + '\n{"run_id": "r9", "ev\n')
    runs = monitor._capacity_ledger_runs(NOW, path)
    assert runs["start"] == {"r1", "r2"} and runs["complete"] == {"r1", "r2"}
    assert len(runs["torn"]) == 1
    db = tmp_path / "brain.db"
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE runs (run_id TEXT, ts INTEGER);
        CREATE TABLE completion_events (run_id TEXT, created_ts INTEGER, validation_status TEXT);
        """)
    con.executemany("INSERT INTO runs VALUES (?, ?)", [("r1", IN)])
    con.executemany(
        "INSERT INTO completion_events VALUES (?, ?, ?)",
        [("r1", IN, "accepted"), ("r2", IN, "rejected")],  # a rejected event is no lineage
    )
    con.commit()
    con.close()
    got = monitor._store_populations(db, NOW, runs)
    store, lineage = got[monitor.FEEDBACK_STORE_CAPABILITY], got[monitor.LINEAGE_CAPABILITY]
    assert (store["demand"], store["usable"], store["demand_unknown"]) == (2, 1, 1)
    assert (lineage["demand"], lineage["usable"]) == (2, 1)
    unread = monitor._store_populations(tmp_path / "nope" / "x.db", NOW, runs)
    assert unread[monitor.FEEDBACK_STORE_CAPABILITY]["usable"] is None
    assert monitor._store_populations(db, NOW, None)[monitor.LINEAGE_CAPABILITY]["demand"] is None


def test_observer_usable_honours_the_artifacts_own_measurement(tmp_path):
    audit = {"generated_at": IN, "total": 40}
    firing = {"generated_at": IN, "fired_ever": 30, "never_fired": ["a", "b"]}
    (tmp_path / "capability-activation.json").write_text(json.dumps(audit))
    (tmp_path / "capability-firing-monitor.json").write_text(json.dumps(firing))
    got = monitor._observer_usable(NOW, tmp_path)
    assert got["capability-activation-audit"]["usable"] == 40
    assert got["capability-firing-monitor"]["usable"] == 32
    firing.update(ledger_measurement="unmeasured: ledger unreadable", fired_ever=0, never_fired=[])
    (tmp_path / "capability-firing-monitor.json").write_text(json.dumps(firing))
    assert monitor._observer_usable(NOW, tmp_path)["capability-firing-monitor"]["usable"] is None
    audit["generated_at"] = OLD  # judged nothing in the window: a measured zero
    (tmp_path / "capability-activation.json").write_text(json.dumps(audit))
    assert monitor._observer_usable(NOW, tmp_path)["capability-activation-audit"]["usable"] == 0
    assert (
        monitor._observer_usable(NOW, tmp_path / "absent")["capability-activation-audit"]["usable"]
        is None
    )


def test_unavailable_pr_facts_keep_demand_unknown(tmp_path):
    path = tmp_path / "facts.json"
    gone = {"unavailable": True, "attempted_ts": IN}
    path.write_text(json.dumps({"facts": {"o/r#9": gone}}))
    got = monitor._merged_pr_populations(NOW, path)
    assert got["adversarial-review"]["demand"] is None  # only unknowns: not "no situation"
    merged = {"merged_ts": IN, "paths": ["src/auth/login.py"], "additions": 1, "deletions": 1}
    path.write_text(json.dumps({"facts": {"o/r#9": gone, "o/r#1": merged}}))
    got = monitor._merged_pr_populations(NOW, path)
    assert got["adversarial-review"] == {"demand": 1, "demand_unknown": 1}  # a lower bound
    assert got["frontend-verifier"]["demand"] is None  # zero with unread PRs: unmeasured


def test_unread_brain_never_erases_heartbeat_usable():
    # research-scheduler and abcd-experiment keep heartbeat usable: their Brain spec has no usable.
    for cid in ("research-scheduler", "abcd-experiment"):
        assert "usable" not in monitor.BRAIN_POPULATIONS[cid]
    got = monitor._brain(Path("/nonexistent/brain.db"), IN, NOW)["populations"]
    assert "usable" not in got["research-scheduler"] and got["research-scheduler"]["demand"] is None
    assert got["testgen-lane"] == {"demand": None, "usable": None}


def _judge_journal(path, items, ts=IN):
    path.write_text(json.dumps({"ts": _iso(ts), "items": items, "summary": ""}) + "\n")
    return path


def _judged(target, *, arm="invoke", status="complete", findings=4, decision="close"):
    item = {
        "action": "judge",
        "target": target,
        "judge_hook": {"hook": "closer:judge", arm: ["partitioned-review"]},
    }
    if arm == "invoke":
        item["judge_hook"]["ran"] = {"partitioned-review": {"status": status, "findings": findings}}
    if decision:
        item["judge"] = {"decision": decision}
    return item


def test_judge_hook_acted_needs_a_complete_review_and_a_ruling(tmp_path):
    """Acted on = the judge ruled with a complete review in its prompt (2026-12-10). The hold arm, a
    failed run, a review without findings and a judge that returned nothing are not acted on."""
    path = _judge_journal(
        tmp_path / "rounds.jsonl",
        [
            _judged("o/r#1"),
            _judged("o/r#2", arm="hold"),
            _judged("o/r#3", status="failed", findings=0),
            _judged("o/r#4", findings=0),
            _judged("o/r#5", decision=None),
        ],
    )
    got = monitor._closer_hook_populations(NOW, path)["partitioned-review"]
    assert got["invoked"] == ["o/r#1", "o/r#3", "o/r#4", "o/r#5"]
    assert sorted(got["acted"]) == ["o/r#1"]
    assert monitor.judge_hook_acted(NOW, path=path) == 1
    assert monitor.judge_hook_acted(NOW, since=IN + 1, path=path) == 0  # acted before the window
    assert monitor.judge_hook_acted(NOW, path=tmp_path / "missing.jsonl") is None


def test_partitioned_review_row_reads_the_judge_hook(tmp_path, monkeypatch):
    """The row's invocation and acted_on come from the closer's journal, not from ledger events or
    Brain edges the lane hook never writes; its outcome from the reader lane_hooks.compare uses for
    closer:judge, so the row and the arm comparison score the hook one way."""
    import capabilities
    import lane_hooks

    ledger = tmp_path / "capabilities.json"
    capabilities.register("partitioned-review", {"status": "wired"}, ledger)
    path = _judge_journal(
        tmp_path / "rounds.jsonl",
        [_judged("o/r#1"), _judged("o/r#2"), _judged("o/r#3", arm="hold")],
    )
    outcomes = tmp_path / "outcomes.jsonl"
    outcomes.write_text("")
    asked = []

    def reader(log):
        asked.append(log)
        return lambda target, since: {"o/r#1": True}.get(target)

    monkeypatch.setitem(lane_hooks.HOOK_OUTCOME_READERS, lane_hooks.CLOSER_JUDGE_HOOK, reader)
    hooks = monitor._closer_hook_populations(NOW, path, outcomes)
    assert asked == [outcomes]
    row = monitor.report(now=NOW, path=ledger, env={}, inputs={"edges": [], "populations": hooks})[
        "rows"
    ][0]
    assert row["capability"] == "partitioned-review"
    assert (row["situation_count"], row["invocation_count"], row["usable"]) == (3, 2, 2)
    assert (row["acted_on"], row["outcome"], row["outcome_open"]) == (2, 1, 1)
    assert row["outcome_success"] == 1 and row["first_break"] == "works"

    # A judge reader that cannot open its inputs: this outcome unmeasured, the stall rows untouched.
    def broken(log):
        raise RuntimeError("no Brain")

    monkeypatch.setitem(lane_hooks.HOOK_OUTCOME_READERS, lane_hooks.CLOSER_JUDGE_HOOK, broken)
    chain = monitor._closer_hook_populations(NOW, path, outcomes)["partitioned-review"][
        "situation_chain"
    ]
    assert chain["acted_on"] == 2 and chain["outcome"] is None and chain["outcome_success"] is None
