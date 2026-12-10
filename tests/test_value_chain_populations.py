"""Demand and usable populations recorded by components other than the capability (2026-12-10).

Each population must count situations whether or not the capability fired, and an unread source must
print as unmeasured (None), never as a measured zero (CLAUDE.md §6, A1)."""

import json
import sqlite3
from datetime import datetime, timezone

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
            "judge_hook": {"ran": {"partitioned-review": {"status": "complete", "findings": 3}}},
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
    assert monitor._closer_hook_populations(NOW, tmp_path / "missing.jsonl") is None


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
