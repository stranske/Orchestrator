"""Demand and usable populations recorded by components other than the capability (2026-12-10).

Each population must count situations whether or not the capability fired, and an unread source must
print as unmeasured (None), never as a measured zero (CLAUDE.md §6, A1)."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import capabilities
import paths
import research_usage_guard
import value_chain_monitor as monitor

NOW = 1_800_000_000
IN = NOW - 3600
OLD = NOW - (monitor.WINDOW_DAYS + 5) * 86400


def _brain(path):
    con = sqlite3.connect(path)
    con.executescript("""
        CREATE TABLE runs (
            run_id TEXT, ts INTEGER, task_type TEXT, agent TEXT, mode TEXT, role_name TEXT
        );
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
        ("c1", IN, "implement", "codex", "local"),  # production run in a starved cell: routed
    ]
    con.executemany(
        "INSERT INTO runs (run_id, ts, task_type, agent, mode) VALUES (?,?,?,?,?)", runs
    )
    # A role run in a starved cell does not make it a routed production cell.
    con.execute(
        "INSERT INTO runs VALUES ('r1', ?, 'mechanical', 'claude', 'local', 'triage')", (IN,)
    )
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
            (2, IN, "polish", "codex", 0),  # starved, but no run in the window used it
            (2, IN, "mechanical", "claude", 3),  # starved; only a role run used it
        ],
    )
    con.executemany("INSERT INTO research_subjects VALUES (?,?)", [("s1", IN), ("s2", OLD)])
    con.commit()
    return con


def test_brain_populations_count_situations_independent_of_invocation(tmp_path):
    con = _brain(tmp_path / "b.db")
    got = monitor._brain_populations(con, NOW - monitor.WINDOW_DAYS * 86400, NOW)
    # No gate table on this Brain: testgen-lane is unmeasured, never zero (test_testgen_gate_record.py).
    assert got["testgen-lane"] == {"demand": None, "usable": None}
    assert got["offload"]["demand"] == 2 and got["offload"]["usable"] == 1
    # Latest version's cells below the prior strength that a production run used: implement|codex.
    assert got["research-scheduler"]["demand"] == 1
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
            # partitioned-review left closer:judge on 2026-12-12: a judge item is no population here.
            "action": "judge",
            "target": "o/r#4",
            "judge_hook": {
                "invoke": ["partitioned-review"],
                "ran": {"partitioned-review": {"status": "complete", "findings": 3}},
            },
            "judge": {"decision": "followup"},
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
    assert "partitioned-review" not in got  # read in its corpus situation instead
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
    assert got["situation_chain"]["invocation_count"] == 2
    assert got["situation_chain"]["acted_on"] == 1
    # Absent is unmeasured, never a measured zero (2026-12-13, EXPERIMENTS_ABSENT).
    assert monitor._synthesis_population(NOW, tmp_path / "absent") == {
        "demand": None,
        "usable": None,
        "situation_chain": monitor._chain_fields(None),
    }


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


def test_issue_situations_use_the_lane_preparers_own_rule():
    def issue(labels, in_window=True):
        return {"labels": {"nodes": [{"name": n} for n in labels]}, "in_window": in_window}

    issues = [
        issue(["cross-repo"]),
        issue(["cross-repo"]),
        issue(["cross-repo"], in_window=False),  # open but filed before the window
        issue(["runtime-ac"]),
        issue(["bug"]),
    ]
    assert monitor.situation_count("cross-repo-coordination", {"fleet_issues": issues}) == 2
    assert monitor.situation_count("cross-repo-coordination", {"fleet_issues": None}) is None
    assert monitor.situation_count("cross-repo-coordination", {"fleet_issues": []}) == 0
    # runtime-ac-checks' situation is the PR population (2026-12-12), never the label.
    assert "runtime-ac-checks" not in monitor.ISSUE_PREPARER_SITUATIONS

    # The preparers read the issue's TEXT (2026-12-13). Under the label rule both of these were
    # zero: epic-decomposition read `no_situation` with 4 epic-sized issues in the window.
    tasks = "\n".join(f"- [ ] step {n}" for n in range(12))
    epic = {
        "title": "Move pinned models to current catalog versions",
        "body": f"## Tasks\n{tasks}\n",
        "labels": {"nodes": []},
        "repository": "stranske/Workflows",
        "number": 5777,
    }
    short = {**epic, "body": "## Tasks\n- [ ] one\n- [ ] two\n", "number": 1}
    pinned = {
        "title": "Bump the schema",
        "body": "Manager-Database consumes this store schema; pin the new version there.",
        "labels": {"nodes": []},
        "repository": "stranske/Pension-Data",
        "number": 9,
    }
    sync = {**pinned, "body": "Surfaced by sync-core: Manager-Database consumes this schema."}
    population = {"fleet_issues": [epic, short, pinned, sync]}
    assert monitor.situation_count("epic-decomposition", population) == 1
    assert monitor.situation_count("cross-repo-coordination", population) == 1
    # One predicate, two callers: the demand is exactly where the opener:start preparer applies.
    import lane_hooks

    for cid, preparer in (
        ("epic-decomposition", lane_hooks.epic_block),
        ("cross-repo-coordination", lane_hooks.cross_repo_block),
    ):
        applies = [bool(preparer(monitor.issue_context(i))) for i in population["fleet_issues"]]
        assert sum(applies) == monitor.situation_count(cid, population), cid


def test_issue_preparer_demand_counts_only_issues_open_when_the_hook_went_live(
    tmp_path, monkeypatch
):
    """2026-12-19: epic-decomposition read `demand 24; invocation 1`, and the row was taken as a
    trigger that misses most epic-sized issues. 23 of the 24 had CLOSED before the opener:start hook
    existed (#1588, 2026-12-06), so no start could have offered them; the one still open was offered.
    The preparer runs at the start, so demand is what was still open when the surface went live; the
    rest print beside the row, as codemod-campaign's pre-surface campaigns do."""
    import capabilities

    cid = "epic-decomposition"
    # Retired 2026-12-23: its reader is kept for a restore, and read here as while it was live.
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, cid)
    live = monitor.ISSUE_PREPARER_SURFACE_LIVE[cid]
    tasks = "\n".join(f"- [ ] step {n}" for n in range(12))

    def epic(number, closed_at):
        return {
            "title": "Raise test coverage toward 90%",
            "body": f"## Tasks\n{tasks}\n",
            "labels": {"nodes": []},
            "repository": "stranske/Workflows",
            "number": number,
            "state": "OPEN" if closed_at is None else "CLOSED",
            "closedAt": closed_at,
            "in_window": True,
        }

    def iso(ts):
        return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    issues = [
        epic(1, iso(live - 86400)),  # closed the day before the hook existed: never offerable
        epic(2, iso(live - 1)),
        epic(3, iso(live + 3600)),  # closed after: a start under the hook could have offered it
        epic(4, None),  # still open
        {
            **epic(5, iso(live - 86400)),
            "closedAt": "not a time",
        },  # unreadable: counted, not dropped
        {**epic(6, None), "body": "## Tasks\n- [ ] one\n"},  # not epic-sized
    ]
    inputs = {"edges": [], "fleet_issues": issues}
    assert monitor._issue_preparer_split(cid, inputs) == (3, 2, 0)
    assert monitor.situation_count(cid, inputs) == 3
    assert monitor.situation_count(cid, {"fleet_issues": None}) is None

    ledger_path = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=ledger_path)
    rep = monitor.report(now=NOW, path=ledger_path, inputs=inputs)
    row = next(r for r in rep["rows"] if r["capability"] == cid)
    assert row["situation_count"] == 3
    assert (row["demand_before_surface"], row["surface_live"]) == (2, "2026-12-06")
    line = next(x for x in monitor.format_lines(rep) if f"{cid}:" in x)
    assert "demand 3 (+2 closed before its surface went live 2026-12-06, never offerable)" in line

    # DELIBERATE BREAK: with no surface date the row reads as it did on 2026-12-19, every closed
    # epic-sized issue in the 90-day window counted as a situation the trigger missed.
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(monitor.ISSUE_PREPARER_SURFACE_LIVE, cid, 0)
        assert monitor.situation_count(cid, inputs) == 5


@pytest.mark.usefixtures("runtime_ac_restored")
def test_runtime_ac_population_is_agent_prs_with_an_executable_spec(tmp_path, monkeypatch):
    """Demand: PRs whose authored spec holds a non-manual check, whether or not it ever ran.
    Usable: those PRs whose checks returned PASS or FAIL on a head or on the merge commit.
    Actionable: those usable PRs with at least one failed check."""
    # The steps past usable read the hollow route's record under the state dir: never the live one.
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))
    con = sqlite3.connect(tmp_path / "b.db")
    con.execute(
        "CREATE TABLE completion_events (producer TEXT, phase TEXT, payload_json TEXT, "
        "created_ts INTEGER)"
    )

    def spec(name, types, issue):
        path = tmp_path / f"{name}.json"
        checks = [{"id": f"C{i}", "type": t} for i, t in enumerate(types)]
        path.write_text(
            json.dumps(
                {
                    "acceptance_criteria": [{"id": "AC1", "checks": checks}],
                    "verification": {"source_issue": issue},
                }
            )
        )
        return str(path)

    def gate(target, path, *, status="materialized", evidence=(), ts=IN, shadow=True):
        payload = {
            "runtime_ac_gate": {
                "target": target,
                "spec_path": path,
                "gate_status": status,
                "observed_head_sha": "a" * 40 if status == "executed" else None,
                "shadow_only": shadow,
                "audit_evidence": list(evidence),
            }
        }
        con.execute(
            "INSERT INTO completion_events VALUES ('runtime_ac_gate', 'verification', ?, ?)",
            (json.dumps(payload), ts),
        )

    def recheck(result, issue, pr=None, evidence=()):
        row = {
            "result": result,
            "issue": issue,
            "pr": pr,
            "merge_sha": "b" * 40,
            "check_evidence": list(evidence),
        }
        con.execute(
            "INSERT INTO completion_events VALUES ('runtime_ac_gate', 'post_merge_recheck', ?, ?)",
            (json.dumps({"runtime_ac_post_merge": row}), IN),
        )

    ran = [{"command": "python -m unittest", "type": "command", "status": "PASS", "returncode": 0}]
    failed = {**ran[0], "status": "FAIL", "returncode": 1}
    gate(
        "o/r#1",
        spec("s1", ["command"], "o/r#11"),
        status="executed",
        evidence=[*ran, {**failed, "returncode": None}],
    )  # usable, with no executed failure
    gate("o/r#2", spec("s2", ["command", "manual"], "o/r#12"))  # demand, merged later: usable
    recheck("FAIL", "o/r#12", pr="o/r#2", evidence=[failed])
    gate(
        "o/r#3",
        spec("s3", ["command"], "o/r#13"),
        status="executed",
        evidence=[{**ran[0], "returncode": None}, {**ran[0], "type": "manual"}],
    )  # demand, never reached a verdict
    gate("o/r#4", spec("s4", ["manual"], "o/r#14"))  # no executable check: no situation
    gate("o/r#5", spec("s5", ["command"], "o/r#15"), ts=OLD)  # out of window
    gate("o/r#6", spec("s6", ["command"], "o/r#16"), shadow=False)  # an operator spec
    gate("o/r#7", spec("s7", ["command"], "o/r#17"))
    recheck("PASS", "o/r#17", pr="o/r#7")  # legacy overall verdict, no check return code
    gate("o/r#8", spec("s8", ["command"], "o/r#12"))  # second PR, same issue as o/r#2
    recheck("PASS", "o/r#12", evidence=ran)  # legacy row without PR identity
    gate(
        "o/r#9",
        spec("s9", ["command"], "o/r#19"),
        status="executed",
        evidence=[{"command": "python -m pytest", "status": "FAIL", "returncode": 1}],
    )  # legacy executable head evidence
    recheck("FAIL", "o/r#19", pr="o/r#9", evidence=[failed])
    recheck("PASS", "o/r#19", pr="o/r#9", evidence=ran)  # still one PR that asked for action
    gate(
        "o/r#10",
        spec("s10", ["command"], "o/r#20"),
        status="executed",
        evidence=[*ran, {**failed, "type": "non_regression"}],
    )  # passing named check, failed regression check
    legacy_no_tests = {"command": "python -m pytest", "status": "FAIL", "returncode": 5}
    gate(
        "o/r#11",
        spec("s11", ["command"], "o/r#21"),
        status="executed",
        evidence=[legacy_no_tests],
    )  # no tests collected, so no usable verdict
    gate("o/r#12", spec("s12", ["command"], "o/r#22"))
    recheck("FAIL", "o/r#22", pr="o/r#12", evidence=[*ran, legacy_no_tests])
    gate("o/r#13", spec("s13-manual", ["manual"], "o/r#23"), ts=IN - 1)
    revised = spec("s13-revised", ["command"], "o/r#23")
    gate("o/r#13", revised, status="executed", evidence=[failed])
    recheck("FAIL", "o/r#23", pr="o/r#13", evidence=[failed])
    got = monitor._runtime_ac_population(con, NOW - 90 * 86400, NOW)
    assert (got["demand"], got["usable"], got["actionable"]) == (10, 6, 4)
    # Nothing routed on this machine: a measured zero past usable, never the generic edges.
    assert got["situation_chain"]["acted_on"] == 0
    ledger = tmp_path / "capabilities.json"
    capabilities.register("runtime-ac-checks", {"status": "canary"}, path=ledger)
    (row,) = monitor.report(
        now=NOW,
        path=ledger,
        inputs={"edges": [], "populations": {"runtime-ac-checks": got}},
    )["rows"]
    assert (row["situation_count"], row["usable"], row["actionable"]) == (10, 6, 4)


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
    assert "first_break unmeasured (usable is recorded per dispatch" in line
    row["first_break"] = "works"
    line = next(x for x in monitor.format_lines({"rows": [row]}) if "repo-playbook" in x)
    assert "recorded per dispatch" not in line


def test_a_main_model_change_is_the_model_trials_situation(tmp_path):
    """Demand is changes in the window, usable a verdict, acted on a decision that cites it."""
    change = {"agent": "codex", "model": "m2", "since": IN, "state": "clear_drop"}
    rep = {
        "generated_at": NOW,
        "changes": [
            change,
            {**change, "model": "m3", "state": "no_clear_drop"},
            {**change, "model": "m4", "state": "waiting"},
            {**change, "model": "m5", "state": "no_control"},
            {**change, "model": "m1", "since": OLD},
        ],
        "citations": [{"agent": "codex", "model": "m2", "decision": "x", "ts": NOW}],
    }
    path = tmp_path / "model-change-review.json"
    path.write_text(json.dumps(rep))
    got = monitor._artifact_populations(NOW, state_dir=tmp_path)["local-model-profile-trial"]
    assert (got["demand"], got["invocation_count"], got["usable"]) == (4, 3, 2)
    chain = got["situation_chain"]
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (1, 1, 1)
    for damaged in ("{", json.dumps({"changes": [{}], "citations": []})):
        path.write_text(damaged)
        got = monitor._artifact_populations(NOW, state_dir=tmp_path)["local-model-profile-trial"]
        assert got["demand"] is None and got["situation_chain"]["acted_on"] is None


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
    assert got["situation_chain"]["invocation_count"] is None
    assert got["situation_chain"]["acted_on"] is None
    bad = tmp_path / "bad"
    bad.mkdir()
    _exp(bad, "x", IN, meta="{not json")  # an unread experiment may be a situation
    assert monitor._synthesis_population(NOW, bad) == {
        "demand": None,
        "usable": None,
        "situation_chain": monitor._chain_fields(None),
    }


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
    # 33 judged: 30 fired, 2 never, and 1 with no heartbeat whose own record shows a current run.
    firing = {"generated_at": IN, "total": 33, "fired_ever": 30, "never_fired": ["a", "b"]}
    (tmp_path / "capability-activation.json").write_text(json.dumps(audit))
    (tmp_path / "capability-firing-monitor.json").write_text(json.dumps(firing))
    got = monitor._observer_usable(NOW, tmp_path)
    assert got["capability-activation-audit"]["usable"] == 40
    assert got["capability-firing-monitor"]["usable"] == 33
    firing.update(ledger_measurement="unmeasured: ledger unreadable", total=0, never_fired=[])
    (tmp_path / "capability-firing-monitor.json").write_text(json.dumps(firing))
    assert monitor._observer_usable(NOW, tmp_path)["capability-firing-monitor"]["usable"] is None
    audit["generated_at"] = OLD  # judged nothing in the window: a measured zero
    (tmp_path / "capability-activation.json").write_text(json.dumps(audit))
    assert monitor._observer_usable(NOW, tmp_path)["capability-activation-audit"]["usable"] == 0
    assert (
        monitor._observer_usable(NOW, tmp_path / "absent")["capability-activation-audit"]["usable"]
        is None
    )


def test_observer_first_finding_is_never_read_from_a_stale_zero_record(tmp_path):
    # #1954 repair: the audit's current artifact reports its first finding, but the findings record
    # still holds the previous run's zero. Demand is unmeasured until reconcile records this run.
    import instrument_findings

    cid = "capability-activation-audit"
    row = {"capability_id": "x", "audited": True, "reachable": False, "defects": ["no_caller"]}
    (tmp_path / "capability-activation.json").write_text(
        json.dumps({"generated_at": IN, "total": 40, "rows": [row]})
    )
    stale = {cid: {"ts": IN - 86400, "artifact_ts": IN - 86400, "findings": 0}}
    instrument_findings._write_record({"findings": {}, "runs": stale}, tmp_path)
    got = monitor._observer_usable(NOW, tmp_path)[cid]
    assert got["demand"] is None and got["usable"] is None, got  # never demand 0 / no_situation
    import capabilities

    ledger = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "shadow"}, path=ledger)
    inputs = {"edges": [], "populations": {cid: got}}
    rows = monitor.report(now=NOW, path=ledger, inputs=inputs)["rows"]
    assert next(r for r in rows if r["capability"] == cid)["situation_count"] is None
    # Once reconcile has recorded this run, its finding is the demand.
    key = instrument_findings.key(cid, "x", "no_caller")
    rec = {"instrument": cid, "first_seen": IN, "last_seen": IN, "cleared_ts": None}
    current = {cid: {"ts": NOW, "artifact_ts": IN, "findings": 1}}
    instrument_findings._write_record({"findings": {key: rec}, "runs": current}, tmp_path)
    assert monitor._observer_usable(NOW, tmp_path)[cid]["demand"] == 1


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


# --- second pass (2026-12-10) -------------------------------------------------------------------


def _research_usage_opportunities(con, rows):
    research_usage_guard.ensure_schema(con)
    for opp_id, ts, decision, terminal in rows:
        con.execute(
            "INSERT INTO research_usage_opportunities "
            "(opportunity_id,ts,exp_id,repo,subject,signature,decision,"
            "estimated_prompt_bytes,estimated_prompt_tokens,evaluator_count,"
            "is_manual,is_missing_spec,terminal_outcome) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                opp_id,
                ts,
                "exp",
                "owner/repo",
                "subj",
                opp_id,
                decision,
                0,
                0,
                0,
                0,
                int(ts == 0),
                terminal,
            ),
        )
    con.commit()


@pytest.mark.parametrize(
    ("decision", "terminal", "acted_on", "outcome", "success"),
    [
        ("duplicate", "duplicate", 1, 1, 1),
        ("deferred", "deferred", 1, 0, 0),
        ("blocked_by_anomaly", "blocked_by_anomaly", 1, 1, 1),
        ("blocked_by_limit", "blocked_by_limit", 1, 1, 1),
        ("missing-spec-objective-only", "missing-spec-objective-only", 1, 1, 1),
        # An ordinary admission met no limit: it is not the guard's situation (2026-12-25).
        ("admitted", "completed", 0, 0, 0),
        ("admitted", "failed", 0, 0, 0),
        ("admitted", "dispatching", 0, 0, 0),
        ("admitted", "unknown", 0, 0, 0),
    ],
)
def test_research_usage_guard_each_decision_kind(
    tmp_path, decision, terminal, acted_on, outcome, success
):
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "brain.db")
    _research_usage_opportunities(con, [(f"only-{decision}", IN, decision, terminal)])
    got = monitor._research_usage_guard_population(con, since, NOW)
    chain = got["situation_chain"]
    assert (got["demand"], got["usable"]) == (acted_on, acted_on)
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (
        acted_on,
        outcome,
        success,
    )


def test_research_usage_guard_excludes_stale_and_backfill_rows(tmp_path):
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "brain.db")
    _research_usage_opportunities(
        con,
        [
            ("out-window", OLD, "admitted", "completed"),
            ("backfill", 0, "admitted", "missing-spec-objective-only"),
        ],
    )
    got = monitor._research_usage_guard_population(con, since, NOW)
    chain = got["situation_chain"]
    assert (got["demand"], got["usable"]) == (0, 0)
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (0, 0, 0)


def test_research_usage_guard_population_counts_each_decision_kind(tmp_path):
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "brain.db")
    _research_usage_opportunities(
        con,
        [
            ("in-admitted-done", IN, "admitted", "completed"),
            ("in-admitted-fail", IN, "admitted", "failed"),
            ("in-admitted-open", IN, "admitted", "dispatching"),
            ("in-duplicate", IN, "duplicate", "duplicate"),
            ("in-deferred", IN, "deferred", "deferred"),
            ("in-anomaly", IN, "blocked_by_anomaly", "blocked_by_anomaly"),
            ("in-limit", IN, "blocked_by_limit", "blocked_by_limit"),
            ("in-admitted-unknown", IN, "admitted", "unknown"),
            ("in-missing-spec", IN, "missing-spec-objective-only", "missing-spec-objective-only"),
            ("out-window", OLD, "admitted", "completed"),
            ("backfill", 0, "admitted", "missing-spec-objective-only"),
        ],
    )
    got = monitor._research_usage_guard_population(con, since, NOW)
    chain = got["situation_chain"]
    assert (got["demand"], got["usable"]) == (5, 5)
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (5, 4, 4)
    populations = monitor._brain_populations(con, since, NOW)
    assert populations["research-usage-guard"] == got
    assert (
        monitor.situation_count(
            monitor.RESEARCH_USAGE_GUARD_CAPABILITY,
            {"populations": populations},
        )
        == 5
    )


def test_research_usage_guard_switch_review_line_shows_integer_usable_and_acted_on(tmp_path):
    """switch_review passes include_expired=True; the rendered row must not read unmeasured."""
    import capabilities

    cid = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "brain.db")
    _research_usage_opportunities(
        con,
        [
            ("in-limit", IN, "blocked_by_limit", "blocked_by_limit"),
            ("in-duplicate", IN, "duplicate", "duplicate"),
        ],
    )
    population = monitor._research_usage_guard_population(con, since, NOW)
    ledger = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "wired"}, path=ledger)
    inputs = {"edges": [], "populations": {cid: population}}
    rep = monitor.report(now=NOW, path=ledger, inputs=inputs, include_expired=True)
    row = next(r for r in rep["rows"] if r["capability"] == cid)
    assert row["situation_count"] == 2
    assert isinstance(row["usable"], int) and isinstance(row["acted_on"], int)
    assert (row["usable"], row["acted_on"]) == (2, 2)
    line = next(x for x in monitor.format_lines(rep) if x.startswith(f"  {cid}:"))
    assert "usable 2 (" in line and "acted_on 2;" in line
    assert "unmeasured" not in line


def test_research_usage_guard_weekly_switch_review_artifact(tmp_path, monkeypatch):
    """Real weekly consumer: ``switch_review.review`` + ``format_report`` (not monitor alone)."""
    import capabilities
    import switch_review

    cid = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "brain.db")
    _research_usage_opportunities(
        con,
        [
            ("in-limit", IN, "blocked_by_limit", "blocked_by_limit"),
            ("in-duplicate", IN, "duplicate", "duplicate"),
        ],
    )
    population = monitor._brain_populations(con, since, NOW)[cid]
    ledger = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "wired"}, path=ledger)
    for name, value in (
        ("switch_states", lambda **kw: {"held_off": [], "on_but_idle": []}),
        ("stale_runners", lambda: []),
        ("mirror_drift", lambda: {"status": "ok"}),
        ("fleet_gates", lambda **kw: {}),
        ("_exploration_gate", lambda: {}),
        ("gate_expiry", lambda **kw: {}),
    ):
        monkeypatch.setattr(switch_review, name, value)
    inputs = {"edges": [], "populations": {cid: population}}
    rep = switch_review.review(now=NOW, env={}, path=ledger, value_chain_inputs=inputs)
    row = next(r for r in rep["value_chain"]["rows"] if r["capability"] == cid)
    assert (row["usable"], row["acted_on"]) == (2, 2)
    text = switch_review.format_report(rep)
    line = next(x for x in text.splitlines() if x.startswith(f"  {cid}:"))
    assert "usable 2 (" in line and "acted_on 2;" in line
    assert "unmeasured" not in line


def test_research_usage_guard_expired_ledger_row_measured_in_weekly_switch_review(
    tmp_path, monkeypatch
):
    """Expiry-retired row is measured via include_expired, then auto-renew restores it for display."""
    import capabilities
    import switch_review

    cid = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "brain.db")
    _research_usage_opportunities(
        con,
        [
            ("in-limit", IN, "blocked_by_limit", "blocked_by_limit"),
            ("in-duplicate", IN, "duplicate", "duplicate"),
        ],
    )
    population = monitor._brain_populations(con, since, NOW)[cid]
    row = capabilities._blank_capability(cid)
    row.update(json.loads(json.dumps(capabilities.KNOWN_GATES[cid])))
    row.update({"next_transition": "retired", "expiry": NOW - 86400})
    ledger = tmp_path / "caps.json"
    capabilities.save({cid: row}, ledger)
    capabilities.sweep(ledger, now=NOW)
    assert capabilities.load_declared(ledger)[cid]["status"] == "retired"
    # weekly switch_review always passes include_expired=True
    for name, value in (
        ("switch_states", lambda **kw: {"held_off": [], "on_but_idle": []}),
        ("stale_runners", lambda: []),
        ("mirror_drift", lambda: {"status": "ok"}),
        ("fleet_gates", lambda **kw: {}),
        ("_exploration_gate", lambda: {}),
        ("gate_expiry", lambda **kw: {}),
    ):
        monkeypatch.setattr(switch_review, name, value)
    inputs = {"edges": [], "populations": {cid: population}}
    rep = switch_review.review(now=NOW, env={}, path=ledger, value_chain_inputs=inputs)
    row = next(r for r in rep["value_chain"]["rows"] if r["capability"] == cid)
    assert row.get("retired_by_expiry") is True
    assert (row["usable"], row["acted_on"]) == (2, 2)
    text = switch_review.format_report(rep)
    line = next(x for x in text.splitlines() if x.startswith(f"  {cid}:"))
    assert "usable 2 (" in line and "acted_on 2;" in line
    assert "unmeasured" not in line
    renewed = capabilities.load_declared(ledger)[cid]
    assert renewed["status"] not in capabilities.NOT_LIVE_STATES
    plain = monitor.report(now=NOW, path=ledger, env={}, inputs=inputs, include_expired=False)
    live_row = next(r for r in plain["rows"] if r["capability"] == cid)
    assert (live_row["usable"], live_row["acted_on"]) == (2, 2)


def test_research_usage_guard_switch_review_md_after_renewal(tmp_path, monkeypatch):
    """Acceptance (#1941): tick-readable switch-review.md cites integer usable/acted_on; probe passes."""
    import capabilities
    import renewal_conditions
    import switch_review

    cid = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "brain.db")
    _research_usage_opportunities(
        con,
        [
            ("in-limit", IN, "blocked_by_limit", "blocked_by_limit"),
            ("in-duplicate", IN, "duplicate", "duplicate"),
        ],
    )
    population = monitor._brain_populations(con, since, NOW)[cid]
    gate = capabilities._blank_capability(cid)
    gate.update(json.loads(json.dumps(capabilities.KNOWN_GATES[cid])))
    held_since = NOW - 7 * 86400
    gate.update({"next_transition": "retired", "expiry": held_since - 86400})
    ledger = tmp_path / "caps.json"
    capabilities.save({cid: gate}, ledger)
    for name, value in (
        ("switch_states", lambda **kw: {"held_off": [], "on_but_idle": []}),
        ("stale_runners", lambda: []),
        ("mirror_drift", lambda: {"status": "ok"}),
        ("fleet_gates", lambda **kw: {}),
        ("_exploration_gate", lambda: {}),
        ("gate_expiry", lambda **kw: {}),
    ):
        monkeypatch.setattr(switch_review, name, value)
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("ORCH_STATE_DIR", str(state))
    inputs = {"edges": [], "populations": {cid: population}}
    rep = switch_review.review(now=NOW, env={}, path=ledger, value_chain_inputs=inputs)
    md_path = state / "switch-review.md"
    switch_review.write_text_report(rep, md_path)
    text = md_path.read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if ln.startswith(f"  {cid}:"))
    assert "usable 2 (" in line and "acted_on 2;" in line
    assert "unmeasured" not in line
    chain = dict(rep["value_chain"])
    chain["generated_at"] = NOW
    (state / renewal_conditions.SWITCH_REVIEW_ARTIFACT).write_text(
        json.dumps({"value_chain": chain, "generated_at": NOW}),
        encoding="utf-8",
    )
    probe = renewal_conditions.value_chain_measured(
        {"capability": cid}, held_since=held_since, now=NOW
    )
    assert probe["state"] == "pass", probe
    assert "usable 2" in probe["line"] and "acted_on 2" in probe["line"]


def test_unreadable_research_usage_opportunities_is_unmeasured_not_zero(tmp_path):
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "no-table.db")
    unread = monitor._research_usage_guard_unreadable()
    assert monitor._research_usage_guard_population(con, since, NOW) == unread
    for field in ("demand", "usable"):
        assert unread[field] is None
    for field in ("acted_on", "outcome", "outcome_success"):
        assert unread["situation_chain"][field] is None
    broken = sqlite3.connect(tmp_path / "broken.db")
    broken.execute("CREATE TABLE research_usage_opportunities (ts INTEGER)")
    broken.execute("INSERT INTO research_usage_opportunities VALUES (1)")
    assert monitor._research_usage_guard_population(broken, since, NOW) == unread
    assert monitor._unread_brain_population(monitor.RESEARCH_USAGE_GUARD_CAPABILITY) == unread


def test_research_usage_guard_counts_require_brain_reader(tmp_path):
    """Deliberate-break demo: without the BRAIN_READERS entry the population is not measured.

    With the reader restored, demand is measured; with it popped, ``_brain_populations`` omits the
    capability (no SQL fallback). Record both outcomes in the PR body when verifying wiring.
    """
    cap = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    assert cap in monitor.BRAIN_READERS
    assert monitor.BRAIN_READERS[cap] is monitor._research_usage_guard_population
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "brain.db")
    _research_usage_opportunities(
        con, [("one", IN, "deferred", "deferred"), ("two", IN, "duplicate", "duplicate")]
    )
    assert monitor._research_usage_guard_population(con, since, NOW)["demand"] == 2
    saved = monitor.BRAIN_READERS.pop(cap)
    try:
        populations = monitor._brain_populations(con, since, NOW)
        assert cap not in populations
        with pytest.raises(KeyError):
            populations[cap]
    finally:
        monitor.BRAIN_READERS[cap] = saved
    assert cap in monitor.BRAIN_READERS
    assert monitor._brain_populations(con, since, NOW)[cap]["demand"] == 2


def test_research_usage_guard_brain_reader_wiring_pin():
    """Source pin: removing the BRAIN_READERS entry makes the count test fail on registration."""
    cap = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    src = paths.MODULE_DIR / "value_chain_monitor.py"
    needle = "RESEARCH_USAGE_GUARD_CAPABILITY: _research_usage_guard_population"
    text = src.read_text(encoding="utf-8")
    assert text.count(needle) == 1, "BRAIN_READERS wiring must be unique (deliberate-break target)"
    assert monitor.BRAIN_READERS[cap] is monitor._research_usage_guard_population


def test_value_chain_monitor_selftest_includes_research_usage_guard():
    """Acceptance (#1941): module --selftest must exit 0 with research-usage-guard recurrence wired."""
    proc = subprocess.run(
        [sys.executable, str(paths.MODULE_DIR / "value_chain_monitor.py"), "--selftest"],
        cwd=paths.REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, (proc.stdout, proc.stderr)


def _selftest_without_research_usage_brain_reader(tmp_path):
    """Run --selftest on a module copy with the BRAIN_READERS wiring line removed."""
    src_dir = tmp_path / "src"
    # paths.MODULE_DIR is src/ in a checkout and the flat exec mirror itself in the mirror shape,
    # where it also holds the (large) docs/ and tests/ trees the selftest never reads.
    shutil.copytree(
        paths.MODULE_DIR,
        src_dir,
        ignore=shutil.ignore_patterns("__pycache__", "docs", "tests", ".github", ".git"),
    )
    vcm = src_dir / "value_chain_monitor.py"
    needle = "    RESEARCH_USAGE_GUARD_CAPABILITY: _research_usage_guard_population,\n"
    text = vcm.read_text(encoding="utf-8")
    assert text.count(needle) == 1, "expected single BRAIN_READERS wiring line to break"
    vcm.write_text(text.replace(needle, "", 1), encoding="utf-8")
    return subprocess.run(
        [sys.executable, str(vcm), "--selftest"],
        cwd=paths.REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(src_dir)},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_value_chain_monitor_selftest_fails_without_research_usage_brain_reader(tmp_path):
    """Deliberate break (#1941): recurrence selftest must fail when BRAIN_READERS wiring is removed."""
    proc = _selftest_without_research_usage_brain_reader(tmp_path)
    assert proc.returncode != 0, proc.stdout


def test_research_usage_guard_acceptance_deliberate_break_wiring(tmp_path):
    """Acceptance #1941: BRAIN_READERS wiring must gate measurement (record both outcomes in PR)."""
    vcm_path = paths.MODULE_DIR / "value_chain_monitor.py"

    with_wiring = subprocess.run(
        [sys.executable, str(vcm_path), "--selftest"],
        cwd=paths.REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert with_wiring.returncode == 0, (
        "with BRAIN_READERS wiring: selftest must pass; "
        f"exit={with_wiring.returncode} stdout={with_wiring.stdout!r} stderr={with_wiring.stderr!r}"
    )

    without_wiring = _selftest_without_research_usage_brain_reader(tmp_path)
    assert without_wiring.returncode != 0, (
        "without BRAIN_READERS wiring: selftest must fail; "
        f"exit={without_wiring.returncode} stdout={without_wiring.stdout!r}"
    )

    cap = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "brain.db")
    _research_usage_opportunities(
        con, [("one", IN, "deferred", "deferred"), ("two", IN, "duplicate", "duplicate")]
    )
    assert monitor._research_usage_guard_population(con, since, NOW)["demand"] == 2
    saved = monitor.BRAIN_READERS.pop(cap)
    try:
        assert cap not in monitor._brain_populations(con, since, NOW)
    finally:
        monitor.BRAIN_READERS[cap] = saved
    assert monitor._brain_populations(con, since, NOW)[cap]["demand"] == 2


def _init_brain_with_opportunities(
    monkeypatch, db_path: Path, rows: list[tuple[str, int, str, str]] | None
) -> None:
    import feedback

    monkeypatch.setattr(feedback, "DB_PATH", db_path)
    con = feedback._conn()
    try:
        if rows is None:
            con.execute("DROP TABLE IF EXISTS research_usage_opportunities")
            con.commit()
        else:
            _research_usage_opportunities(con, rows)
    finally:
        con.close()


def test_research_usage_guard_acted_on_index_and_window_index(tmp_path, monkeypatch):
    """#1964: acted_on_index and acted_on_window_index must read research_usage_opportunities."""
    cid = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    db_path = tmp_path / "brain.db"
    t1, t2, t3 = IN - 7200, IN - 3600, IN
    _init_brain_with_opportunities(
        monkeypatch,
        db_path,
        [
            ("opp-done", t1, "admitted", "completed"),
            ("opp-dup", t2, "duplicate", "duplicate"),
            ("opp-open", t2, "admitted", "dispatching"),
            ("opp-deferred", t3, "deferred", "deferred"),
            ("opp-missing-spec", t3, "missing-spec-objective-only", "missing-spec-objective-only"),
            ("opp-unknown", t3, "admitted", "unknown"),  # not acted on
            ("opp-old", OLD, "admitted", "completed"),  # outside rolling window
            ("opp-backfill", 0, "admitted", "missing-spec-objective-only"),  # ts=0 backfill
        ],
    )
    # Rolling window: the 3 requests a limit stopped (0 influence_edges in DB).
    index, _ = monitor.acted_on_index(db_path, NOW, [cid, "other-cap"])
    assert index == {cid: 3, "other-cap": 0}, index

    # Per-capability fixed window must bound research-usage-guard to its own (start, end),
    # even when another capability widens the shared _brain() fetch range.
    win_index, _ = monitor.acted_on_window_index(
        db_path,
        {cid: (t2, t2), "other-cap": (OLD - 10, NOW)},
    )
    assert win_index == {cid: 1, "other-cap": 0}, win_index

    # Even with start=0, ts=0 backfills remain excluded.
    zero_start, _ = monitor.acted_on_window_index(db_path, {cid: (0, t1 - 1)})
    assert zero_start == {cid: 0}, zero_start  # opp-old was admitted; opp-backfill has ts=0

    # Nothing met a limit: nothing to act on, so the renewal rule cannot read it as a failure to act.
    quiet = tmp_path / "quiet.db"
    _init_brain_with_opportunities(monkeypatch, quiet, [("a", IN, "admitted", "completed")])
    assert monitor.acted_on_index(quiet, NOW, [cid])[0] == {cid: None}

    # Missing research_usage_opportunities table in a readable Brain DB is unmeasured (None), not 0.
    partial_db = tmp_path / "partial.db"
    _init_brain_with_opportunities(monkeypatch, partial_db, None)
    partial_index, _ = monitor.acted_on_index(partial_db, NOW, [cid, "other-cap"])
    assert partial_index == {cid: None, "other-cap": 0}, partial_index
    partial_win, _ = monitor.acted_on_window_index(partial_db, {cid: (t1, t3)})
    assert partial_win == {cid: None}, partial_win


def test_research_usage_guard_renewal_settles_with_acting_none(tmp_path, monkeypatch):
    """#1964: renewal_conditions.settle(acting=None), gate_expiry, and capabilities renew read acted_on."""
    import capabilities
    import renewal_conditions
    import switch_review

    cid = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    db_path = tmp_path / "brain.db"
    _init_brain_with_opportunities(
        monkeypatch,
        db_path,
        [
            ("opp-done", IN - 600, "blocked_by_limit", "blocked_by_limit"),
            ("opp-dup", IN, "duplicate", "duplicate"),
        ],
    )

    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("ORCH_STATE_DIR", str(state))

    held_since = NOW - 7 * 86400
    expiry = NOW + 3 * 86400
    cap = capabilities._blank_capability(cid)
    cap.update(json.loads(json.dumps(capabilities.KNOWN_GATES[cid])))
    cap.update(
        {
            "status": "wired",
            "expiry": expiry,
            "next_transition": "retired",
            "last_invocation": IN,
            "event_history": [
                {"timestamp": IN, "type": "invocation", "ref": "r1"},
                {
                    "timestamp": held_since,
                    "type": capabilities.RENEWAL_EVENT,
                    "renewal_id": "ren-1964",
                    "reason": "revived while value chain was unmeasured",
                    "condition": {
                        "probe": "value_chain_measured",
                        "measure": "weekly monitor prints integer usable and acted_on",
                        "params": {"capability": cid},
                    },
                },
            ],
        }
    )
    ledger = tmp_path / "caps.json"
    capabilities.save({cid: cap}, ledger)

    (state / renewal_conditions.SWITCH_REVIEW_ARTIFACT).write_text(
        json.dumps(
            {
                "generated_at": NOW,
                "value_chain": {
                    "generated_at": NOW,
                    "rows": [{"capability": cid, "usable": 2, "acted_on": 2}],
                },
            }
        ),
        encoding="utf-8",
    )

    # Capabilities and switch_review renewal checks see acted_on == 2, not 0.
    assert capabilities.acting_in_trailing_window(cid, now=NOW) == 2
    assert switch_review._acting_index(NOW, [cid]) == {cid: 2}
    assert (
        capabilities.renewal_blocker(
            cap,
            now=NOW,
            acting=capabilities.acting_in_trailing_window(cid, now=NOW),
            evidence_refs=[
                "renewal-condition:research-usage-guard value_chain_measured: acted_on 2"
            ],
        )
        is None
    )

    # renewal_conditions.settle(acting=None) — the orchestrate.sh:904 path — must renew, not keep_to_expiry.
    settled = renewal_conditions.settle(now=NOW, path=ledger, env={})
    assert settled["settled"], settled
    entry = next(s for s in settled["settled"] if s["capability_id"] == cid)
    assert entry["verdict"] == "pass", entry
    assert entry["action"] == "renewed", entry


def test_research_usage_guard_deferred_outcome_classification(tmp_path):
    """#1964: deferred rows never resolve (outcome_no_merge)."""
    import capabilities

    cid = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    since = NOW - monitor.WINDOW_DAYS * 86400
    con = sqlite3.connect(tmp_path / "brain.db")
    _research_usage_opportunities(con, [("row-deferred", IN, "deferred", "deferred")])
    population = monitor._research_usage_guard_population(con, since, NOW)

    ledger = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "wired"}, path=ledger)
    capabilities.heartbeat(cid, "invocation", timestamp=IN, path=ledger)

    # Supply a stray generic edge (excluded) to verify CLASS_FIELDS never leak from outcome_counts.
    stray_edge = {
        "capability_id": cid,
        "accepted": 1,
        "counterfactual": 0,
        "target_run_id": "stray-run",
        "outcome_verdict": "FAIL",
        "durability": "failed",
        "merged": 0,
        "failure_class": "transient_infra",
        "target_role_name": None,
        "target_mode": "local",
        "target_pr_number": 1,
        "target_routing_metadata": None,
    }
    # Verify both empty generic edges (live Brain shape) and stray generic edges never leak
    # CLASS_FIELDS and classify open vs deferred rows accurately.
    for edges in ([], [stray_edge]):
        rep = monitor.report(
            now=NOW,
            path=ledger,
            inputs={"edges": edges, "populations": {cid: population}},
        )
        row = next(r for r in rep["rows"] if r["capability"] == cid)
        assert row["acted_on"] == 1
        assert row["outcome"] == 0
        assert row["outcome_no_merge"] == 1
        assert row["outcome_excluded"] == 0
        for field in monitor.CLASS_FIELDS.values():
            if field != "outcome_no_merge":
                assert row[field] == 0, (field, row)
        assert row["first_break"] == "outcome_unscoreable", row


def test_research_usage_guard_deferred_window_flags_capability_improvement(tmp_path):
    """Deferred rows never resolve, so a deferral-only window triggers capability_improvement's no_outcome rule."""
    import capabilities
    import capability_improvement

    cid = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    since = NOW - monitor.WINDOW_DAYS * 86400
    ledger = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "wired"}, path=ledger)
    capabilities.heartbeat(cid, "invocation", timestamp=IN, path=ledger)

    # 10 deferred rows: none can still resolve -> flagged by capability_improvement.
    deferred_con = sqlite3.connect(tmp_path / "deferred.db")
    _research_usage_opportunities(
        deferred_con, [(f"def-{i}", IN - i, "deferred", "deferred") for i in range(10)]
    )
    deferred_rep = monitor.report(
        now=NOW,
        path=ledger,
        inputs={
            "edges": [],
            "populations": {
                cid: monitor._research_usage_guard_population(deferred_con, since, NOW)
            },
        },
    )
    deferred_row = next(r for r in deferred_rep["rows"] if r["capability"] == cid)
    assert deferred_row["first_break"] == "outcome_unscoreable"
    candidates = capability_improvement.monitor_candidates([deferred_row])
    assert len(candidates) == 1 and candidates[0]["break"] == "no_outcome", candidates

    # 10 ordinary admissions: no limit was met -> no situation, not flagged.
    open_con = sqlite3.connect(tmp_path / "open.db")
    _research_usage_opportunities(
        open_con, [(f"open-{i}", IN - i, "admitted", "dispatching") for i in range(10)]
    )
    open_rep = monitor.report(
        now=NOW,
        path=ledger,
        inputs={
            "edges": [],
            "populations": {cid: monitor._research_usage_guard_population(open_con, since, NOW)},
        },
    )
    open_row = next(r for r in open_rep["rows"] if r["capability"] == cid)
    assert open_row["first_break"] == "no_situation"
    assert capability_improvement.monitor_candidates([open_row]) == []


def test_research_usage_guard_unreadable_does_not_leak_generic_class_fields(tmp_path):
    """#1964: unreadable research_usage_opportunities leaves every CLASS_FIELDS entry None."""
    import capabilities

    cid = monitor.RESEARCH_USAGE_GUARD_CAPABILITY
    unread = monitor._research_usage_guard_unreadable()
    for field in ("acted_on", *monitor.CLASS_FIELDS.values(), "outcome_success"):
        assert unread["situation_chain"][field] is None, (field, unread)

    ledger = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "wired"}, path=ledger)
    capabilities.heartbeat(cid, "invocation", timestamp=IN, path=ledger)
    stray_edge = {
        "capability_id": cid,
        "accepted": 1,
        "counterfactual": 0,
        "target_run_id": "stray-run",
        "outcome_verdict": "FAIL",
        "durability": "failed",
        "merged": 0,
        "failure_class": "transient_infra",
        "target_role_name": None,
        "target_mode": "local",
        "target_pr_number": 1,
        "target_routing_metadata": None,
    }
    rep = monitor.report(
        now=NOW,
        path=ledger,
        inputs={"edges": [stray_edge], "populations": {cid: unread}},
    )
    row = next(r for r in rep["rows"] if r["capability"] == cid)
    for field in ("acted_on", *monitor.CLASS_FIELDS.values(), "outcome_success"):
        assert row[field] is None, (field, row)


def test_repo_playbook_population_counts_every_repository_with_a_record(tmp_path):
    con = sqlite3.connect(tmp_path / "b.db")
    con.execute(
        "CREATE TABLE runs (target TEXT, routing_metadata TEXT, source TEXT, mode TEXT, ts INTEGER)"
    )

    def run(target, meta, mode="local", ts=IN, source="orchestrator_local"):
        raw = json.dumps(meta) if meta is not None else None
        con.execute("INSERT INTO runs VALUES (?, ?, ?, ?, ?)", (target, raw, source, mode, ts))

    since = NOW - 90 * 86400
    assert monitor._repo_playbook_population(con, since, NOW)["demand"] == 0  # a measured zero
    run("o/r#1", {"source": "router_assignment"})  # before the record existed
    run("o/r#2", None, mode="offload")  # not a dispatcher delegation
    got = monitor._repo_playbook_population(con, since, NOW)
    assert got["demand"] is None and got["usable"] is None  # no record yet: unmeasured, not zero
    run("o/r#3", {"repo_playbook": {"injected": True, "held": False}})
    run("x/y#1", {"repo_playbook": {"injected": True, "held": False}})  # not in the registry
    run("o/r#4", {"repo_playbook": {"injected": False, "held": True}})  # the hold arm
    got = monitor._repo_playbook_population(con, since, NOW)
    assert (got["demand"], got["invocation_count"], got["usable"]) == (3, 2, 2)
    assert got["demand_before_surface"] == 1  # beside demand, never in it
    assert "1 hold arms; 0 had no rule" in got["invocation_scope"]


def test_repo_playbook_row_counts_invocations_from_the_run_record(tmp_path):
    """Owner decision 2026-12-12: the row's invocation is the dispatcher's per-run injection record,
    with the ledger's heartbeat count beside it, not counted. Break demo: drop the
    `"invocation_count" in population` branch in report() and the row reads the ledger's 2."""
    import capabilities

    ledger = tmp_path / "caps.json"
    capabilities.register("repo-playbook", {"status": "generated"}, path=ledger)
    for _ in range(2):
        capabilities.heartbeat("repo-playbook", "invocation", timestamp=NOW, path=ledger)
    population = {
        "demand": 40,
        "usable": 14,
        "usable_scope": "carried",
        "invocation_count": 14,
        "invocation_scope": "injections recorded on the run",
    }
    report = monitor.report(
        now=NOW,
        path=ledger,
        env={},
        inputs={"edges": [], "populations": {"repo-playbook": population}},
    )
    row = next(r for r in report["rows"] if r["capability"] == "repo-playbook")
    assert (row["situation_count"], row["invocation_count"], row["usable"]) == (40, 14, 14)
    assert row["invocation_scope"].endswith("ledger invocation events 2, not counted")
    line = next(x for x in monitor.format_lines(report) if "repo-playbook" in x)
    assert "invocation 14 (injections recorded on the run; ledger invocation events 2" in line


@pytest.mark.parametrize("failure", ["sql", "brain"])
def test_unread_repo_playbook_run_records_keep_invocation_unknown(tmp_path, failure):
    import capabilities

    db = tmp_path / "b.db"
    if failure == "brain":
        inputs = monitor._brain(db, IN, NOW)
    else:
        with sqlite3.connect(db) as con:
            inputs = {"populations": monitor._brain_populations(con, IN, NOW)}

    ledger = tmp_path / "caps.json"
    for cid, count in [("repo-playbook", 2), ("testgen-lane", 1)]:
        capabilities.register(cid, {"status": "generated"}, path=ledger)
        for _ in range(count):
            capabilities.heartbeat(cid, "invocation", timestamp=NOW, path=ledger)

    report = monitor.report(now=NOW, path=ledger, env={}, inputs=inputs)
    rows = {row["capability"]: row for row in report["rows"]}
    assert rows["repo-playbook"]["invocation_count"] is None
    line = next(line for line in monitor.format_lines(report) if "repo-playbook:" in line)
    assert (
        "invocation None (run records unavailable; ledger invocation events 2, not counted)" in line
    )
    assert rows["testgen-lane"]["invocation_count"] == 1
    assert "invocation_scope" not in rows["testgen-lane"]


def test_dispatcher_records_the_playbook_only_on_instrumented_runs():
    import dispatcher

    assert dispatcher._with_repo_playbook(None, "x REPO PLAYBOOK (o/r)", False) is None
    meta = dispatcher._with_repo_playbook(
        {"source": "router_assignment"}, "a\nREPO PLAYBOOK (o/r)", False
    )
    assert meta == {
        "source": "router_assignment",
        "repo_playbook": {"injected": True, "held": False},
    }
    held = dispatcher._with_repo_playbook({"source": "x"}, "brief only", True)
    assert held["repo_playbook"] == {"injected": False, "held": True}


def test_a_dispatch_carrying_the_playbook_is_tagged_with_it(monkeypatch):
    """The run tag is what turns into the influence edge the row's acted_on counts; the hold arm's
    run (no playbook in the brief) must stay untagged, or the control would be credited too."""
    import dispatcher
    import repo_knowledge

    monkeypatch.setattr(
        repo_knowledge,
        "append_context",
        lambda brief, *a, **k: brief + "\nREPO PLAYBOOK (o/r):\n- x",
    )
    base = {
        "target": "stranske/Repo#1",
        "agent": "codex",
        "mode": "local",
        "task_type": "implement",
        "prompt": "do the thing",
    }
    carried = dispatcher.plan_dispatch(dict(base), dry_run=True)
    assert dispatcher.REPO_PLAYBOOK_CAPABILITY in carried["capability_ids"], carried
    import lane_hooks

    held = dispatcher.plan_dispatch(
        {**base, "prompt": "do the thing " + lane_hooks.PLAYBOOK_HOLD_MARKER}, dry_run=True
    )
    assert dispatcher.REPO_PLAYBOOK_CAPABILITY not in held["capability_ids"], held


def test_a_carried_playbook_reaches_the_brain_as_an_edge(tmp_path, monkeypatch):
    """The tag alone is not the measure: acted_on counts influence edges, and record_run writes
    one only for an instrumented capability. #1701 tagged the plan and the edge never appeared
    (7 carried dispatches, 0 edges, 2026-12-11), so assert through to the Brain row."""
    import sqlite3

    import dispatcher
    import feedback

    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    cap = dispatcher.REPO_PLAYBOOK_CAPABILITY
    feedback.record_run(
        "run-carried",
        "stranske/Repo#1",
        "implement",
        "codex",
        mode="local",
        capability_ids=[cap],
        capability_version_ids=["capability-version:x"],
    )
    feedback.record_run("run-held", "stranske/Repo#2", "implement", "codex", mode="local")
    with sqlite3.connect(tmp_path / "brain.db") as conn:
        edges = conn.execute(
            "SELECT target_run_id, accepted FROM influence_edges "
            "WHERE influence_type='capability' AND capability_id=?",
            (cap,),
        ).fetchall()
    assert edges == [("run-carried", 1)], edges


def _state(tmp_path, monkeypatch, *, review_ts=IN, plan_ts=IN, trial=None):
    import capability_recurrence_check

    monkeypatch.setattr(
        capability_recurrence_check, "SWITCH_ON_CRITERIA", {"ORCH_A": "x", "ORCH_B": "y"}
    )
    state = tmp_path / "state"
    (state / "capability-program").mkdir(parents=True)
    review = {
        "generated_at": review_ts,
        "held_off": [{"flag": "ORCH_A"}, {"flag": "ORCH_NOT_DECLARED"}],
        "on_but_idle": [],
        "capability_admission": {"generated_at": review_ts, "judged": ["new-row", "old-row"]},
    }
    (state / "switch-review.json").write_text(json.dumps(review))
    plan = {
        "generated_at": plan_ts,
        "assignments": [
            {"capability_id": "c", "items": ["o/r#1"]},
            # The live plan's shape on 2026-12-10: a feedable capability with no matching work.
            {"capability_id": "d", "items": [], "matching_candidates": 0},
        ],
    }
    (state / "evidence-acquisition-plan.json").write_text(json.dumps(plan))
    root = tmp_path / "mods"
    root.mkdir()
    for name in ("alpha_tool", "beta_tool", "gamma_tool"):
        (root / f"{name}.py").write_text(f'"""{name}."""\n\ndef _selftest():\n    pass\n')
    (root / "plain.py").write_text("x = 1\n")  # no docstring/_selftest: not a structure
    registry = tmp_path / "features.json"
    registry.write_text(
        json.dumps(
            {
                # logged this window, by the scan's own apply path
                "alpha-tool": {
                    "module": "alpha_tool.py",
                    "first_seen": IN,
                    "uses": ["feature_scan"],
                },
                # logged this window by another caller: a situation, not reflection's result
                "delta-tool": {"module": "delta_tool.py", "first_seen": IN, "uses": ["audit"]},
                "beta-tool": {"module": "beta_tool.py", "first_seen": OLD},
            }
        )
    )
    return monitor._artifact_populations(NOW, state, feature_root=root, feature_registry=registry)


def test_artifact_populations_count_situations_and_usable(tmp_path, monkeypatch):
    got = _state(tmp_path, monkeypatch)
    assert got["switch-review"] == {
        "demand": 2,
        "usable": 1,  # the undeclared flag is not one of the review's situations
        "usable_scope": "declared switches the in-window review raised for a decision",
        # what a later stage compares questions against (_switch_review_chain)
        "positions": {"ORCH_A": "held", "ORCH_NOT_DECLARED": "held"},
        "review_ts": IN,
    }
    # gamma is unlogged; alpha and delta were logged in the window; beta long ago (no situation)
    assert got["feature-reflection-cli"]["demand"] == 3
    assert got["feature-reflection-cli"]["usable"] == 1
    assert got["evidence-acquisition"]["usable"] == 1
    assert got["local-model-profile-trial"]["usable"] is None  # no comparison was ever written
    # an artifact written before the `enforced` list: those stay unmeasured, never empty
    assert got["capability-admission-gate"] == {
        "judged": ["new-row", "old-row"],
        "enforced": None,
        "enforced_failing": None,
        "catches": None,
    }


def test_artifact_populations_old_fixture_and_unread(tmp_path, monkeypatch):
    got = _state(tmp_path, monkeypatch, review_ts=OLD, plan_ts=OLD)
    assert got["switch-review"]["usable"] == 0  # an old review raised nothing in the window
    assert got["evidence-acquisition"]["usable"] == 0
    assert got["capability-admission-gate"] == {
        "judged": [],
        "enforced": [],
        "enforced_failing": [],
    }
    empty = tmp_path / "empty"
    empty.mkdir()
    none = monitor._artifact_populations(NOW, empty)
    assert none["switch-review"]["usable"] is None
    assert none["switch-review"]["positions"] is None
    assert none["evidence-acquisition"]["usable"] is None
    assert none["capability-admission-gate"] == {"judged": None}


def test_ledger_populations_feedable_and_registered(monkeypatch):
    import capabilities

    monkeypatch.setattr(
        capabilities, "unblock", lambda cap, now=None: {"feed": cap["capability_id"] == "starved"}
    )
    registered = {"type": "declaration_registered", "timestamp": IN}
    ledger = {
        "evidence-acquisition": {"capability_id": "evidence-acquisition", "status": "shadow"},
        "capability-admission-gate": {
            "capability_id": "capability-admission-gate",
            "status": "generated",
        },
        "starved": {"capability_id": "starved", "status": "wired", "event_history": [registered]},
        "gone": {"capability_id": "gone", "status": "retired"},
        "old": {
            "capability_id": "old",
            "status": "wired",
            "event_history": [{"type": "gate_registered", "timestamp": OLD}],
        },
    }
    inputs = {"populations": {"capability-admission-gate": {"judged": ["starved", "old"]}}}
    got = monitor._ledger_populations(ledger, inputs, NOW)
    assert got["evidence-acquisition"]["demand"] == 1
    admission = got["capability-admission-gate"]
    assert (admission["demand"], admission["usable"]) == (1, 1)
    assert "judged" in inputs["populations"]["capability-admission-gate"]  # caller's dict intact
    unread = monitor._ledger_populations(
        ledger, {"populations": {"capability-admission-gate": {"judged": None}}}, NOW
    )
    assert unread["capability-admission-gate"]["usable"] is None


def test_switch_review_admission_section(monkeypatch):
    import capability_admission
    import switch_review

    assert switch_review.capability_admission_section(now=NOW)["judged"] is None  # suite default
    monkeypatch.setenv("ORCH_SWITCH_REVIEW_ADMISSION", "1")
    rep = {
        "rows": [{"capability_id": "a"}],
        "total": 1,
        "enforced_total": 1,
        "enforced_failing": [],
    }
    monkeypatch.setattr(capability_admission, "report", lambda **kw: rep)
    got = switch_review.capability_admission_section(now=NOW)
    assert got["judged"] == ["a"] and got["generated_at"] == NOW

    def broken(**kw):
        raise RuntimeError("ledger unreadable")

    monkeypatch.setattr(capability_admission, "report", broken)
    assert switch_review.capability_admission_section(now=NOW)["judged"] is None


def _arm(target, arm, hook, ts):
    """An arm as lane_hooks._record_arm writes it: through capability_propensity, under an
    `advice:` ref (an invoke arm is an `invocation`, a hold arm a `match` with the decline)."""
    return {
        "timestamp": ts,
        "type": "invocation" if arm == "invoke" else "match",
        "ref": f"advice:{abs(hash((target, hook))) % 10**12:012d}",
        "metadata": {"lane_hook": hook, "arm": arm, "target": target},
    }


def test_cross_repo_acted_on_is_the_plan_in_the_delivered_pr(tmp_path):
    """F1 (2026-12-21): the brief asks for a 'Cross-repo order' section, so acted_on is a linked PR
    that carries it. "The brief carried the text" only repeats the invocation."""
    import capabilities

    cid = "cross-repo-coordination"
    ledger_path = tmp_path / "caps.json"
    for c in monitor.LANE_ARM_CAPABILITIES:
        capabilities.register(c, {"status": "generated"}, path=ledger_path)
    ledger = capabilities.load(ledger_path, create=False)
    ledger[cid]["event_history"] = [
        _arm("o/r#1", "invoke", "opener:start", IN),
        _arm("o/r#2", "invoke", "opener:start", IN),  # its PR has no plan
        _arm("o/r#3", "invoke", "opener:start", IN),  # no PR yet
        _arm("o/r#4", "hold", "opener:start", IN),
    ]
    capabilities.save(ledger, ledger_path)
    asked = []

    def chain(pr_bodies):
        return monitor._lane_arm_populations(
            NOW,
            capabilities.load(ledger_path),
            lambda hook, c: lambda target, since: True,
            runs=[],
            pr_bodies=pr_bodies,
        )[cid]["situation_chain"]

    def bodies(targets):
        asked.append(sorted(targets))
        return {
            "o/r#1": ["draft", "### Cross-repo Order\n1. Workflows"],
            "o/r#2": [
                "No cross-repo order was prepared.",
                "write a short 'Cross-repo order' section",
            ],
            "o/r#3": [],
        }

    read = chain(bodies)
    assert asked == [["o/r#1", "o/r#2", "o/r#3"]]  # the withheld target is never asked about
    assert (read["invocation_count"], read["acted_on"]) == (4, 1)
    assert (read["outcome"], read["outcome_success"]) == (1, 1)
    # A failed read, or no GitHub at all, is unmeasured and never zero.
    for absent in (lambda targets: None, None):
        unread = chain(absent)
        assert (unread["acted_on"], unread["outcome"], unread["invocation_count"]) == (
            None,
            None,
            4,
        )
    # A read that finds no plan anywhere is a measured zero.
    assert chain(lambda targets: {t: ["no plan"] for t in targets})["acted_on"] == 0


@pytest.mark.parametrize(
    ("body", "is_plan"),
    [
        ("intro\r\n## Cross-repo order\r\n1. Workflows", True),
        ("### 3. Cross-repo order and versions", True),
        ("**Cross-repo order:** Workflows first", True),
        ("**Cross-repo order** Workflows first", True),
        ("Cross-repo order: Workflows first", True),
        ("Cross-repo order\nWorkflows first", True),
        ("No cross-repo order was prepared.", False),
        ("Cross-repo order was not prepared.", False),
        ("> Before you change code, write a short 'Cross-repo order' section", False),
        ("'Cross-repo order' section in the PR body: which repo lands first", False),
    ],
)
def test_the_plan_is_a_labelled_section_never_a_mention(body, is_plan):
    assert bool(monitor.PLAN_SECTION.search(body)) is is_plan


def test_linked_pr_bodies_reads_every_target_or_nothing():
    targets = [f"o/r#{n}" for n in range(1, 28)]
    queries = []

    def gh(args, bad=None, more=False):
        queries.append(args[-1])
        aliases = [int(a) for a in re.findall(r"\bt(\d+):repository", args[-1])]
        linked = {"pageInfo": {"hasNextPage": more}, "nodes": [{"body": "b"}, {"body": None}]}
        nodes = {"closedByPullRequestsReferences": linked}
        data = {f"t{a}": {"issue": None if bad == a else nodes} for a in aliases}
        return True, json.dumps({"data": data}), ""

    got = monitor.linked_pr_bodies(gh, targets)
    assert len(queries) == 2 and set(got) == set(targets) and got["o/r#27"] == ["b", ""]
    assert monitor.linked_pr_bodies(lambda args: gh(args, bad=1), targets) is None
    assert monitor.linked_pr_bodies(lambda args: gh(args, more=True), targets) is None
    assert monitor.linked_pr_bodies(lambda args: (False, "", "down"), targets) is None
    assert monitor.linked_pr_bodies(lambda args: (True, '{"errors":[1]}', ""), targets) is None
    assert monitor.linked_pr_bodies(gh, ["not-a-target"]) is None
    assert monitor.linked_pr_bodies(gh, []) == {}


def test_issues_no_agent_is_started_on_print_beside_demand_never_inside_it(tmp_path):
    import capabilities

    def issue(number, *labels):
        return {
            "title": "Bump the schema",
            "body": "Manager-Database consumes this store schema; pin the new version there.",
            "labels": {"nodes": [{"name": n} for n in labels]},
            "repository": "stranske/Pension-Data",
            "number": number,
        }

    cid = "cross-repo-coordination"
    issues = [
        issue(1),
        issue(2, "agents:paused"),
        issue(3, "automated", "sync"),
        issue(4, "agents:paused"),  # started (it drew an arm), parked later
        issue(5, "automated", "agent:codex"),  # a hosted start draws no arm
    ]
    inputs = {
        "edges": [],
        "fleet_issues": issues,
        "populations": {cid: {"armed_targets": ["stranske/Pension-Data#4"]}},
    }
    assert monitor._issue_preparer_split(cid, inputs) == (3, 0, 2)
    assert monitor.situation_count(cid, {**inputs, "fleet_issues": issues[1:3]}) == 0
    # Arms unread: nobody can say an issue was never started, so none is taken out of demand.
    assert monitor._issue_preparer_split(cid, {"fleet_issues": issues}) == (5, 0, 0)

    ledger_path = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=ledger_path)
    rep = monitor.report(now=NOW, path=ledger_path, inputs=inputs)
    row = next(r for r in rep["rows"] if r["capability"] == cid)
    assert (row["situation_count"], row["demand_never_started"]) == (3, 2)
    line = next(x for x in monitor.format_lines(rep) if f"{cid}:" in x)
    assert "demand 3 (+2 paused or machine-written issues, never started)" in line


def test_an_older_issue_first_armed_in_the_window_counts_as_demand(tmp_path):
    """#2086: an open issue created before the window (`in_window=False`) that draws an arm inside
    the window counts as demand as well as invocation, so the row never reports `no_situation`."""
    import capabilities

    cid = "cross-repo-coordination"
    target = "stranske/Pension-Data#42"
    ledger_path = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=ledger_path)
    ledger = capabilities.load(ledger_path, create=False)
    ledger[cid]["event_history"] = [_arm(target, "invoke", "opener:start", IN)]
    capabilities.save(ledger, ledger_path)

    arms = monitor._lane_arm_populations(
        NOW,
        capabilities.load(ledger_path),
        lambda hook, c: lambda t, since: True,
        runs=[],
        pr_bodies=lambda targets: {t: ["## Cross-repo order\n1. Pension-Data"] for t in targets},
    )
    older_open = {
        "title": "Bump the schema",
        "body": "Manager-Database consumes this store schema; pin the new version there.",
        "labels": {"nodes": []},
        "repository": "stranske/Pension-Data",
        "number": 42,
        "state": "OPEN",
        "createdAt": _iso(OLD),
        "closedAt": None,
        "in_window": False,
    }
    inputs = {"edges": [], "fleet_issues": [older_open], "populations": arms}
    assert monitor._issue_preparer_split(cid, inputs) == (1, 0, 0)

    rep = monitor.report(now=NOW, path=ledger_path, inputs=inputs)
    row = next(r for r in rep["rows"] if r["capability"] == cid)
    assert row["situation_count"] == 1
    assert row["invocation_count"] == 1
    assert row["outcome_success"] == 1
    assert row["first_break"] != "no_situation"
    assert row["first_break"] == "works"


def test_an_older_issue_with_no_arm_is_still_not_demand(tmp_path):
    """#2086: an open issue created before the window with no arm inside it still does not count as
    demand."""
    import capabilities

    cid = "cross-repo-coordination"
    ledger_path = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=ledger_path)

    arms = monitor._lane_arm_populations(
        NOW,
        capabilities.load(ledger_path),
        lambda hook, c: lambda t, since: True,
        runs=[],
        pr_bodies=lambda targets: {},
    )
    older_open = {
        "title": "Bump the schema",
        "body": "Manager-Database consumes this store schema; pin the new version there.",
        "labels": {"nodes": []},
        "repository": "stranske/Pension-Data",
        "number": 42,
        "state": "OPEN",
        "createdAt": _iso(OLD),
        "closedAt": None,
        "in_window": False,
    }
    inputs = {"edges": [], "fleet_issues": [older_open], "populations": arms}
    assert monitor.situation_count(cid, inputs) == 0
    assert (
        monitor.situation_count(
            cid,
            {
                "fleet_issues": [older_open],
                "populations": {cid: {"armed_targets": ["stranske/Pension-Data#99"]}},
            },
        )
        == 0
    )
    assert monitor.situation_count(cid, {"fleet_issues": [older_open]}) == 0

    rep = monitor.report(now=NOW, path=ledger_path, inputs=inputs)
    row = next(r for r in rep["rows"] if r["capability"] == cid)
    assert row["situation_count"] == 0
    assert row["invocation_count"] == 0
    assert row["first_break"] == "no_situation"


def test_lane_arm_rows_read_the_hooks_own_record(tmp_path):
    """cross-repo-coordination read `invocation 0; first_break not_invoked` on 2026-12-13 with 18
    invoke arms at opener:start in the window: the generic row drops every `advice:` ref, and every
    lane-hook arm carries one. Its row (and epic-decomposition's, frontend-verifier's) now reads the
    hooks' arm record, the population lane_hooks.compare judges."""
    import capabilities

    cid = "cross-repo-coordination"
    ledger_path = tmp_path / "caps.json"
    for c in monitor.LANE_ARM_CAPABILITIES:
        capabilities.register(c, {"status": "generated"}, path=ledger_path)
    ledger = capabilities.load(ledger_path, create=False)
    ledger[cid]["event_history"] = [
        _arm("o/r#1", "invoke", "opener:start", IN),
        _arm("o/r#1", "invoke", "opener:start", IN + 60),  # offered again: one target
        _arm("o/r#2", "invoke", "opener:start", IN),
        _arm("o/r#3", "invoke", "opener:start", IN),
        _arm("o/r#4", "hold", "opener:start", IN),  # built and withheld: usable, not acted on
        _arm("o/r#5", "invoke", "opener:start", OLD),  # outside the window
        # the advisor's offer at the hook (every local start is consulted)
        {
            "timestamp": IN,
            "type": "match",
            "ref": "advice:000000000001",
            "metadata": {"source": "capability_advisor", "surface": "opener:start"},
        },
    ]
    capabilities.save(ledger, ledger_path)
    verdicts = {"o/r#1": True, "o/r#2": False, "o/r#3": None}
    seen = []

    def reader(hook, capability):
        seen.append((hook, capability))
        return lambda target, since: verdicts[target]

    def bodies(targets):
        return {t: ["## Cross-repo order\nlands first"] for t in targets}

    arms = monitor._lane_arm_populations(
        NOW, capabilities.load(ledger_path), reader, runs=[], pr_bodies=bodies
    )
    chain = arms[cid]["situation_chain"]
    assert arms[cid]["usable"] == 4
    assert (chain["invocation_count"], chain["acted_on"]) == (4, 3)
    assert (chain["outcome"], chain["outcome_open"], chain["outcome_success"]) == (2, 1, 1)
    assert seen == [("opener:start", cid)]  # the reader of the hook its arms were drawn at
    assert arms["epic-decomposition"]["situation_chain"]["invocation_count"] == 0  # measured zero

    # An outcome source that cannot be read is unmeasured, never zero; the arm counts stand.
    def broken(hook, capability):
        raise OSError("closer outcome log unread")

    unread = monitor._lane_arm_populations(
        NOW, capabilities.load(ledger_path), broken, runs=[], pr_bodies=bodies
    )[cid]
    assert unread["situation_chain"]["acted_on"] == 3
    assert unread["situation_chain"]["outcome"] is None

    issues = [
        {
            "title": "Bump the schema",
            "body": "Manager-Database consumes this store schema; pin the new version there.",
            "labels": {"nodes": []},
            "repository": "stranske/Pension-Data",
            "number": n,
            "state": "CLOSED",
        }
        for n in range(6)
    ]
    inputs = {"edges": [], "fleet_issues": issues, "populations": arms}
    row = next(
        r
        for r in monitor.report(now=NOW, path=ledger_path, inputs=inputs)["rows"]
        if r["capability"] == cid
    )
    assert (row["situation_count"], row["invocation_count"], row["usable"]) == (6, 4, 4)
    assert row["acted_on"] == 3 and row["outcome_success"] == 1
    assert row["first_break"] == "works"
    # DELIBERATE BREAK: the generic row as it read before 2026-12-13 (every `advice:` ref dropped,
    # no arm population) prints the false `not_invoked` this reader replaced.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(monitor, "lane_arm_invocation", lambda event: False)
        generic = next(
            r
            for r in monitor.report(
                now=NOW, path=ledger_path, inputs={"edges": [], "fleet_issues": issues}
            )["rows"]
            if r["capability"] == cid
        )
    assert (generic["invocation_count"], generic["first_break"]) == (0, "not_invoked")


def test_frontend_row_never_counts_the_tick_doctors_heartbeat(tmp_path):
    """ORCH_FRONTEND_VERIFY_START_BROWSER on (#1798) makes the tick's doctor record a
    frontend-verifier invocation every tick: a CDP endpoint kept up, not a verification at a
    UI-changing PR. The row's invocation is its lane arms only; the heartbeats print beside it.
    And an arm only proves the brief ASKED for the check: usable needs frontend_verify.py's own run
    record on the target's branch, so "instructed but never ran" breaks at usable."""
    import capabilities

    cid = "frontend-verifier"
    ledger_path = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=ledger_path)
    ledger = capabilities.load(ledger_path, create=False)
    doctor = [
        {"timestamp": IN + n, "type": "invocation", "ref": f"tick:{n}", "metadata": {}}
        for n in range(40)
    ]
    ledger[cid]["event_history"] = [
        *doctor,
        _arm("o/r#1", "invoke", "closer:repair", IN),
        _arm("o/r#2", "invoke", "closer:repair", IN),
    ]
    capabilities.save(ledger, ledger_path)

    def row_for(runs):
        arms = monitor._lane_arm_populations(
            NOW,
            capabilities.load(ledger_path),
            lambda hook, c: lambda target, since: target == "o/r#1",
            runs=runs,
        )
        populations = {cid: {"demand": 3, **arms[cid]}}
        report = monitor.report(
            now=NOW, path=ledger_path, inputs={"edges": [], "populations": populations}
        )
        return next(r for r in report["rows"] if r["capability"] == cid)

    never_ran = row_for([])
    assert never_ran["invocation_count"] == 2  # the arms, never the 40 heartbeats
    # the 40 heartbeats and the 2 invoke arms, printed beside the row, never counted in it
    assert "ledger invocations on all surfaces 42" in never_ran["scope_note"]
    assert (never_ran["usable"], never_ran["first_break"]) == (0, "unusable")

    runs = [
        {"repo": "o/r", "branch": "closer-r1/issue-1", "ts": IN + 5, "ok": False},
        {"repo": "o/r", "branch": "codex/issue-2", "ts": IN - 5, "ok": True},  # before its arm
        {"repo": "o/other", "branch": "codex/issue-2", "ts": IN + 5, "ok": True},  # other repo
        {"repo": None, "branch": None, "ts": IN + 5, "ok": True},  # the doctor names no checkout
    ]
    ran = row_for(runs)
    assert (ran["usable"], ran["acted_on"], ran["outcome_success"]) == (1, 1, 1)
    assert ran["first_break"] == "works"
    # An unreadable run record is unmeasured from usable on, never zero.
    unread = row_for(None)
    assert unread["usable"] is None and unread["acted_on"] is None


def test_frontend_arms_before_the_run_record_are_unmeasured_never_unusable(tmp_path):
    """The run record went live 2026-12-13T09:13:54Z. All three invoke arms the live row held were
    drawn before it, and the agents' dispatch logs show two of them ran frontend_verify.py; the row
    still printed `usable 0; first_break unusable` for a week (2026-12-20). An arm no record could
    hold is unmeasured: alone it leaves usable unmeasured, beside a later arm it prints aside."""
    import capabilities

    cid = "frontend-verifier"
    live = monitor.FRONTEND_RUNS_LIVE
    now = live + 10 * 86400
    ledger_path = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=ledger_path)

    def row_for(events, runs):
        ledger = capabilities.load(ledger_path, create=False)
        ledger[cid]["event_history"] = events
        capabilities.save(ledger, ledger_path)
        arms = monitor._lane_arm_populations(
            now, capabilities.load(ledger_path), lambda hook, c: lambda t, since: True, runs=runs
        )
        populations = {cid: {"demand": 5, **arms[cid]}}
        report = monitor.report(
            now=now, path=ledger_path, inputs={"edges": [], "populations": populations}
        )
        return next(r for r in report["rows"] if r["capability"] == cid)

    early = [
        _arm("o/r#1", "invoke", "closer:repair", live - 3600),
        _arm("o/r#2", "invoke", "closer:salvage", live - 60),
        _arm("o/r#3", "hold", "opener:start", live - 60),
    ]
    only_early = row_for(early, [])
    assert only_early["invocation_count"] == 3
    assert only_early["usable"] is None and only_early["first_break"] is None
    assert only_early["usable_reason"] == monitor.FRONTEND_BEFORE_RECORD_REASON.format(n=2)
    line = "\n".join(monitor.format_lines({"rows": [only_early]}))
    assert "usable unmeasured (every invoked target (2) was invoked only before" in line
    assert "first_break unusable" not in line

    later = [*early, _arm("o/r#4", "invoke", "closer:repair", live + 60)]
    never_ran = row_for(later, [])
    assert (never_ran["usable"], never_ran["first_break"]) == (0, "unusable")
    aside = "+2 targets invoked only before the record, unmeasured"
    assert never_ran["usable_scope"].endswith("; " + aside)
    ran = row_for(later, [{"repo": "o/r", "branch": "codex/issue-4", "ts": live + 120}])
    assert (ran["usable"], ran["acted_on"], ran["first_break"]) == (1, 1, "works")
    # An unreadable run record still names the pre-record targets, in the reason it prints.
    unread = row_for(later, None)
    assert unread["usable"] is None and unread["first_break"] is None
    assert unread["usable_reason"].endswith(aside)

    # The cutoff applies per record: o/r#1 invoked at repair before the record and at salvage after
    # it keeps the later invoke, so its run counts and it is not among the pre-record targets.
    crossed = [*early, _arm("o/r#1", "invoke", "closer:salvage", live + 60)]
    rerun = row_for(crossed, [{"repo": "o/r", "branch": "closer-r2/issue-1", "ts": live + 120}])
    assert (rerun["usable"], rerun["first_break"]) == (1, "works")
    assert rerun["usable_scope"].endswith("; +1 targets invoked only before the record, unmeasured")

    # The same at ONE hook: arm_records keeps the first assignment per target, so the cutoff must
    # reach it before that choice, or o/r#1's later repair invoke vanishes behind its early one.
    same_hook = [*early, _arm("o/r#1", "invoke", "closer:repair", live + 60)]
    again = row_for(same_hook, [{"repo": "o/r", "branch": "closer-r2/issue-1", "ts": live + 120}])
    assert (again["usable"], again["first_break"]) == (1, "works")
    assert again["usable_scope"].endswith("; +1 targets invoked only before the record, unmeasured")


def test_frontend_runs_reader_tells_none_written_from_unreadable(tmp_path):
    assert monitor._frontend_runs(tmp_path / "absent.jsonl") == []
    path = tmp_path / "runs.jsonl"
    path.write_text('{"repo": "o/r", "branch": "a/issue-1", "ts": 1}\nnot json\n')
    assert monitor._frontend_runs(path) == [{"repo": "o/r", "branch": "a/issue-1", "ts": 1}]
    assert monitor._frontend_runs(tmp_path) is None  # a directory: unreadable
    with path.open("ab") as log:
        log.write(b"\xff\n")
    assert monitor._frontend_runs(path) is None


@pytest.mark.parametrize(
    ("branch", "expected"),
    [
        ("codex/issue-7", True),
        ("orch/issue-7", True),
        ("closer-r2/issue-7", True),
        ("codex/issue-7-retry", True),
        ("agy/issue-7", True),  # routed by router.agent_names(); the hand list missed it
        ("issue-7", False),
        ("archive/topic/issue-7", False),
        ("archive/issue-7", False),
        ("codex/issue-7-retry/notes", False),
    ],
)
def test_frontend_checkout_evidence_requires_a_lane_branch(branch, expected):
    runs = [{"repo": "o/r", "branch": branch, "ts": IN}]
    assert monitor._verified("o/r#7", IN, runs) is expected


def test_frontend_checkout_evidence_follows_the_routers_agents(monkeypatch):
    import router

    runs = [{"repo": "o/r", "branch": "newagent/issue-7", "ts": IN}]
    monitor._issue_branch.cache_clear()
    assert monitor._verified("o/r#7", IN, runs) is False
    monkeypatch.setattr(router, "agent_names", lambda: {"codex", "newagent"})
    monitor._issue_branch.cache_clear()
    try:
        assert monitor._verified("o/r#7", IN, runs) is True
        # the lane prefixes and closer repair branches stay recognised beside the router's agents
        for branch in ("orch/issue-7", "closer-r3/issue-7"):
            assert monitor._verified("o/r#7", IN, [{**runs[0], "branch": branch}]) is True
    finally:
        monitor._issue_branch.cache_clear()


def test_frontend_verify_records_each_run_with_its_checkout(tmp_path, monkeypatch, capsys):
    import subprocess

    import frontend_verify

    def init(repo, branch, remote):
        repo.mkdir()
        for args in (
            ["init", "-q", "-b", branch],
            ["remote", "add", "origin", remote],
            [
                "-c",
                "user.email=t@t",
                "-c",
                "user.name=t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                "x",
            ],
        ):
            # the fixture scrubs inherited GIT_DIR & co. too, or it would set up the wrong repo
            subprocess.run(
                ["git", "-C", str(repo), *args], check=True, env=frontend_verify.git_env()
            )

    repo = tmp_path / "checkout"
    init(repo, "codex/issue-7", "https://github.com/o/r.git")
    other = tmp_path / "other"
    init(other, "codex/issue-9", "https://github.com/o/elsewhere.git")
    # An inherited GIT_DIR pointing at another checkout must not take over the record.
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    path = tmp_path / "state" / "runs.jsonl"
    rec = frontend_verify.record_run({"ok": True, "url": "http://x/"}, cwd=str(repo), path=path)
    assert rec is not None
    assert (rec["repo"], rec["branch"], rec["ok"]) == ("o/r", "codex/issue-7", True)
    assert len(rec["head"]) == 40
    assert monitor._verified("o/r#7", rec["ts"], monitor._frontend_runs(path))
    # An early failure (no helper) has no url in its verdict: the requested URL is recorded.
    early = frontend_verify.record_run(
        {"ok": False, "error": "no helper"}, cwd=str(repo), path=path, url="http://asked/"
    )
    assert early is not None and early["url"] == "http://asked/"
    # Recording never raises: an unwritable target returns None and says so on stderr.
    capsys.readouterr()
    assert frontend_verify.record_run({}, cwd=str(repo), path=tmp_path) is None
    assert "run not recorded" in capsys.readouterr().err


def test_generic_row_counts_lane_hook_invoke_arms(tmp_path):
    """Every lane-hook arm is recorded under an `advice:` ref, which the generic row drops as an
    advisor self-report (#471). An INVOKE arm is a code-drawn invocation at a lane decision point, so
    a row read by the generic path counts it (2026-12-13: testgen-lane, role-triage,
    deliberate-break-verifier and runtime-ac-checks missed 162 between them). A hold arm, and an
    advisor's own advice-ref trigger, still never count."""
    import capabilities

    cid = "testgen-lane"
    ledger_path = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=ledger_path)
    ledger = capabilities.load(ledger_path, create=False)
    ledger[cid]["event_history"] = [
        {"timestamp": IN, "type": "invocation", "ref": "dispatcher.delegate"},
        _arm("o/r#1", "invoke", "opener:start", IN),
        _arm("o/r#2", "hold", "opener:start", IN),
        {"timestamp": IN, "type": "invocation", "ref": "advice:abc"},  # a self-reported trigger
    ]
    capabilities.save(ledger, ledger_path)

    def invocations():
        report = monitor.report(now=NOW, path=ledger_path, inputs={"edges": []})
        return next(r for r in report["rows"] if r["capability"] == cid)["invocation_count"]

    assert invocations() == 2
    # DELIBERATE BREAK: without the lane-arm clause the generic row reads the old 1.
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(monitor, "lane_arm_invocation", lambda event: False)
        assert invocations() == 1


def test_acted_on_index_matches_the_row_for_lane_and_stall_capabilities(tmp_path, monkeypatch):
    """Orchestrator#2099: acted_on_index reads the same stall-hook and lane-arm populations as the row."""
    import capabilities
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    ledger_path = tmp_path / "caps.json"
    for c in monitor.LANE_ARM_CAPABILITIES:
        capabilities.register(c, {"status": "generated"}, path=ledger_path)
    monkeypatch.setattr(capabilities, "REG", ledger_path)
    ledger = capabilities.load(ledger_path, create=False)
    ledger["epic-decomposition"]["event_history"] = [
        _arm("o/r#10", "invoke", "closer:repair", IN),
    ]
    capabilities.save(ledger, ledger_path)

    sup = "live-keepalive-supervisor"
    rounds_path = tmp_path / "closer-core" / "rounds.jsonl"
    rounds_path.parent.mkdir(parents=True)
    rounds_path.write_text(
        json.dumps(
            {
                "ts": _iso(IN),
                "items": [
                    {
                        "action": "repair-dispatch",
                        "verdict": "UNMERGED",
                        "target": "o/r#1",
                        "stall_hook": {
                            "hook": "closer:stall",
                            "invoke": [sup, "redirect-plan"],
                        },
                    }
                ],
                "summary": "",
            }
        )
        + "\n"
    )

    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    feedback.record_run("r1", "o/r#1", "implement", "codex", mode="local", ts=IN)
    miscount = [
        {"capability_id": cid, "accepted": 1, "created_ts": IN}
        for cid in (*monitor.STALL_HOOK_CAPABILITIES, *monitor.LANE_ARM_CAPABILITIES)
        for _ in range(5)
    ]
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda _db, _since, _now: {"edges": miscount, "errors": [], "populations": {}},
    )

    arms = monitor._lane_arm_populations(NOW, capabilities.load(ledger_path), runs=[])
    hooks = monitor._closer_hook_populations(NOW, rounds_path)
    asked = list(monitor.STALL_HOOK_CAPABILITIES) + list(monitor.LANE_ARM_CAPABILITIES)
    index, _ = monitor.acted_on_index(db, NOW, asked)
    for cid in monitor.STALL_HOOK_CAPABILITIES:
        want = hooks[cid]["situation_chain"]["acted_on"]
        assert index[cid] == want, (cid, index[cid], want)
    for cid in monitor.LANE_ARM_CAPABILITIES:
        want = arms[cid]["situation_chain"]["acted_on"]
        assert index[cid] == want, (cid, index[cid], want)


def test_acted_on_index_is_unmeasured_when_lane_records_are_unread(tmp_path, monkeypatch):
    """Orchestrator#2099: an unread closer journal or arm record is None in acted_on_index, never 0."""
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda *_args: {
            "edges": [
                {
                    "capability_id": "stall-watcher",
                    "accepted": 1,
                    "created_ts": IN,
                }
            ],
            "errors": [],
        },
    )
    stall_cap = monitor.STALL_HOOK_CAPABILITIES[0]
    lane_cap = "epic-decomposition"
    rounds_path = tmp_path / "closer-core" / "rounds.jsonl"
    rounds_path.parent.mkdir(parents=True)
    rounds_path.write_text(
        json.dumps(
            {
                "ts": _iso(IN),
                "items": [
                    {
                        "action": "repair-dispatch",
                        "verdict": "UNMERGED",
                        "target": "o/r#1",
                        "stall_hook": {"hook": "closer:stall", "invoke": [stall_cap]},
                    }
                ],
                "summary": "",
            }
        )
        + "\n"
    )

    def unread_stall_hooks(*_args, **_kwargs):
        return None

    def unread_lane_arms(*_args, **_kwargs):
        raise OSError("lane-hook arm records unread")

    monkeypatch.setattr(monitor, "_closer_hook_populations", unread_stall_hooks)
    monkeypatch.setattr(monitor, "_lane_arm_populations", unread_lane_arms)
    index, _ = monitor.acted_on_index(db, NOW, [stall_cap, lane_cap, "other-cap"])
    assert index[stall_cap] is None
    assert index[lane_cap] is None
    assert index["other-cap"] == 0


def test_acted_on_window_index_is_unmeasured_when_lane_records_are_unread(tmp_path, monkeypatch):
    """Orchestrator#2099: fixed-window index is None when stall or lane populations are unread."""
    import feedback

    window = (IN - 100, NOW)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda *_args: {
            "edges": [{"capability_id": "stall-watcher", "accepted": 1, "created_ts": IN}],
            "errors": [],
        },
    )
    stall_cap = monitor.STALL_HOOK_CAPABILITIES[0]
    lane_cap = "epic-decomposition"

    def unread_lane_arms(*_args, **_kwargs):
        raise OSError("lane arms unread")

    monkeypatch.setattr(monitor, "_closer_hook_populations", lambda *_a, **_k: None)
    monkeypatch.setattr(monitor, "_lane_arm_populations", unread_lane_arms)
    windows = {stall_cap: window, lane_cap: window, "other-cap": window}
    index, _ = monitor.acted_on_window_index(db, windows)
    assert index[stall_cap] is None
    assert index[lane_cap] is None
    assert index["other-cap"] == 0


def test_acted_on_window_index_matches_the_row_for_lane_and_stall_capabilities(
    tmp_path, monkeypatch
):
    """Orchestrator#2099: fixed-window acted_on reads bounded stall-hook and lane-arm populations."""
    import capabilities
    import feedback

    window = (IN - 100, NOW)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    ledger_path = tmp_path / "caps.json"
    for c in monitor.LANE_ARM_CAPABILITIES:
        capabilities.register(c, {"status": "generated"}, path=ledger_path)
    monkeypatch.setattr(capabilities, "REG", ledger_path)
    ledger = capabilities.load(ledger_path, create=False)
    ledger["epic-decomposition"]["event_history"] = [
        _arm("o/r#10", "invoke", "closer:repair", IN),
    ]
    capabilities.save(ledger, ledger_path)

    rounds_path = tmp_path / "closer-core" / "rounds.jsonl"
    rounds_path.parent.mkdir(parents=True)
    rounds_path.write_text(
        json.dumps(
            {
                "ts": _iso(IN),
                "items": [
                    {
                        "action": "repair-dispatch",
                        "verdict": "UNMERGED",
                        "target": "o/r#1",
                        "stall_hook": {
                            "hook": "closer:stall",
                            "invoke": ["live-keepalive-supervisor"],
                        },
                    }
                ],
                "summary": "",
            }
        )
        + "\n"
    )

    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    miscount = [
        {"capability_id": cid, "accepted": 1, "created_ts": IN}
        for cid in (*monitor.STALL_HOOK_CAPABILITIES, *monitor.LANE_ARM_CAPABILITIES)
        for _ in range(5)
    ]
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda _db, _since, _now: {"edges": miscount, "errors": [], "populations": {}},
    )

    arms = monitor._lane_arm_populations(NOW, capabilities.load(ledger_path), since=window[0])
    hooks = monitor._closer_hook_populations(NOW, rounds_path, since=window[0])
    windows = {cid: window for cid in monitor.STALL_HOOK_CAPABILITIES}
    windows.update({cid: window for cid in monitor.LANE_ARM_CAPABILITIES})
    index, _ = monitor.acted_on_window_index(db, windows)
    for cid in monitor.STALL_HOOK_CAPABILITIES:
        want = hooks[cid]["situation_chain"]["acted_on"]
        assert index[cid] == want, (cid, index[cid], want)
    for cid in monitor.LANE_ARM_CAPABILITIES:
        want = arms[cid]["situation_chain"]["acted_on"]
        assert index[cid] == want, (cid, index[cid], want)


def test_acted_on_window_index_counts_a_targets_first_invoke_inside_the_window(
    tmp_path, monkeypatch
):
    """CodeRabbit on #2117: a target invoked once before the window and once inside it is acted on
    in the window. arm_records keeps the first invoke per target, so the window start must reach it
    before that choice; filtering afterwards drops the target and reads 0."""
    import capabilities
    import feedback

    cid = "epic-decomposition"
    window = (IN - 100, NOW)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    ledger_path = tmp_path / "caps.json"
    for c in monitor.LANE_ARM_CAPABILITIES:
        capabilities.register(c, {"status": "generated"}, path=ledger_path)
    monkeypatch.setattr(capabilities, "REG", ledger_path)
    ledger = capabilities.load(ledger_path, create=False)
    ledger[cid]["event_history"] = [
        _arm("o/r#10", "invoke", "closer:repair", window[0] - 500),  # before the window
        _arm("o/r#10", "invoke", "closer:repair", IN),  # inside it
    ]
    capabilities.save(ledger, ledger_path)
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda _db, _since, _now: {"edges": [], "errors": [], "populations": {}},
    )

    arms = monitor._lane_arm_populations(NOW, capabilities.load(ledger_path), since=window[0])
    index, _ = monitor.acted_on_window_index(db, {cid: window})
    assert arms[cid]["situation_chain"]["acted_on"] == 1
    assert index[cid] == arms[cid]["situation_chain"]["acted_on"]


def test_acted_on_index_cross_repo_unmeasured_without_pr_bodies(tmp_path, monkeypatch):
    """Orchestrator#2099: cross-repo acted_on is None without linked PR bodies, never a Brain edge count."""
    import capabilities
    import feedback

    cid = "cross-repo-coordination"
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    ledger_path = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=ledger_path)
    monkeypatch.setattr(capabilities, "REG", ledger_path)
    ledger = capabilities.load(ledger_path, create=False)
    ledger[cid]["event_history"] = [_arm("stranske/Orchestrator#1", "invoke", "opener:start", IN)]
    capabilities.save(ledger, ledger_path)

    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda *_args: {
            "edges": [{"capability_id": cid, "accepted": 1, "created_ts": IN} for _ in range(7)],
            "errors": [],
            "populations": {},
        },
    )
    index, _ = monitor.acted_on_index(db, NOW, [cid])
    assert index[cid] is None


def test_acted_on_window_index_cross_repo_unmeasured_without_pr_bodies(tmp_path, monkeypatch):
    """Orchestrator#2099: window cross-repo acted_on is None without PR bodies, not an edge count."""
    import capabilities
    import feedback

    cid = "cross-repo-coordination"
    window = (IN - 100, NOW)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    ledger_path = tmp_path / "caps.json"
    capabilities.register(cid, {"status": "generated"}, path=ledger_path)
    monkeypatch.setattr(capabilities, "REG", ledger_path)
    ledger = capabilities.load(ledger_path, create=False)
    ledger[cid]["event_history"] = [_arm("stranske/Orchestrator#1", "invoke", "opener:start", IN)]
    capabilities.save(ledger, ledger_path)

    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda *_args: {
            "edges": [{"capability_id": cid, "accepted": 1, "created_ts": IN} for _ in range(7)],
            "errors": [],
            "populations": {},
        },
    )
    index, _ = monitor.acted_on_window_index(db, {cid: window})
    assert index[cid] is None


def test_acted_on_index_stall_hook_deliberate_break_miscounts_without_branch(tmp_path, monkeypatch):
    """Orchestrator#2099 acceptance: without the STALL_HOOK branch, Brain edges miscount acted_on."""
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    sup = monitor.STALL_HOOK_CAPABILITIES[0]
    rounds_path = tmp_path / "closer-core" / "rounds.jsonl"
    rounds_path.parent.mkdir(parents=True)
    rounds_path.write_text(
        json.dumps(
            {
                "ts": _iso(IN),
                "items": [
                    {
                        "action": "repair-dispatch",
                        "verdict": "UNMERGED",
                        "target": "o/r#1",
                        "stall_hook": {"hook": "closer:stall", "invoke": [sup]},
                    }
                ],
                "summary": "",
            }
        )
        + "\n"
    )
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    miscount_edges = [{"capability_id": sup, "accepted": 1, "created_ts": IN} for _ in range(5)]
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda _db, _since, _now: {"edges": miscount_edges, "errors": [], "populations": {}},
    )
    hooks = monitor._closer_hook_populations(NOW, rounds_path)
    want = hooks[sup]["situation_chain"]["acted_on"]
    index, _ = monitor.acted_on_index(db, NOW, [sup])
    assert index[sup] == want
    assert index[sup] != len(miscount_edges)

    own = monitor.own_edges_of(miscount_edges, sup)
    edge_only = int(monitor.outcome_counts(sup, own)["acted_on"] or 0)
    assert edge_only == len(miscount_edges)


def test_acted_on_index_matches_the_row_for_testgen(tmp_path, monkeypatch):
    """Orchestrator#2126: testgen-lane acted_on must read from its own population, not Brain edges.

    The weekly row for testgen-lane carries its acted_on in its situation_chain (its own
    gate-run records).  acted_on_index must not fall through to Brain edge counts.
    """
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)

    # Build a minimal Brain that _brain_populations can read for testgen-lane
    con = sqlite3.connect(str(db))
    con.execute("CREATE TABLE runs (run_id TEXT, ts INTEGER, task_type TEXT, mode TEXT)")
    con.execute("CREATE TABLE testgen_gate_runs (run_id TEXT, status TEXT, results_json TEXT)")
    con.execute("CREATE TABLE run_pushes (run_id TEXT, status TEXT, branches_json TEXT)")
    con.execute(
        "CREATE TABLE outcomes (run_id TEXT, adjudicated_verdict TEXT, verifier_verdict TEXT, durability TEXT, merged INTEGER, failure_class TEXT, durability_checked_ts INTEGER)"
    )
    con.execute(
        "CREATE TABLE completion_events (run_id TEXT, payload_json TEXT, created_ts INTEGER, validation_status TEXT, producer TEXT, phase TEXT)"
    )
    con.execute(
        "CREATE TABLE influence_edges (target_run_id TEXT, capability_id TEXT, accepted INTEGER, created_ts INTEGER, target_event_id TEXT, source_event_id TEXT)"
    )

    # Two testgen runs in the window, one acted_on (saved gate result ok and pushed)
    acted_run, unused_run = "t1", "t2"
    con.execute(
        "INSERT INTO runs VALUES (?, ?, 'testgen', 'local'), (?, ?, 'testgen', 'local')",
        (acted_run, IN, unused_run, IN),
    )
    con.execute(
        "INSERT INTO testgen_gate_runs VALUES (?, 'saved', '[{\"ok\": true, \"measured\": true}]'), (?, 'saved', '[{\"ok\": false, \"measured\": true}]')",
        (acted_run, unused_run),
    )
    # Both runs have push records, but only acted_run has non-empty branches (pushed)
    con.execute(
        "INSERT INTO run_pushes VALUES (?, 'read', '[\"x\"]'), (?, 'read', '[]')",
        (acted_run, unused_run),
    )
    con.execute(
        "INSERT INTO outcomes VALUES (?, 'PASS', 'PASS', 'durable', 1, '', 0), (?, 'FAIL', 'FAIL', 'durable', 0, '', 0)",
        (acted_run, unused_run),
    )
    con.commit()
    con.close()

    # Read the population directly to know what acted_on should be
    pop = monitor._testgen_population_from_db(db, NOW - monitor.WINDOW_DAYS * 86400, NOW)
    want = pop.get("situation_chain", {}).get("acted_on")

    # Mock _brain to return a minimal result with the population but empty edges
    # This simulates a scenario where Brain edges might be miscounted but the population is correct
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda _db, _since, _now: {
            "edges": [],  # Empty edges so fallthrough would give 0
            "errors": [],
            "populations": {monitor.TESTGEN_CAPABILITY: pop},
        },
    )

    # Call acted_on_index: it should read from the population, not from Brain edges
    index, _ = monitor.acted_on_index(db, NOW, [monitor.TESTGEN_CAPABILITY])

    # The index value must match the population's situation_chain.acted_on
    assert index[monitor.TESTGEN_CAPABILITY] == want
    # Sanity: with our data, only the ok=1 run should be acted_on, so want should be 1
    assert want == 1
    # If we fell through to Brain edges, we'd get 0 (empty edges) instead of 1
    assert index[monitor.TESTGEN_CAPABILITY] != 0


def test_synthesis_promotion_row_counts_own_records_not_old_ledger_or_edge_units(tmp_path):
    """Orchestrator#2141: synthesis-promotion must count evaluated experiments across every step.

    With the old reader, `usable` counted 17 promoted experiments from `synthesis-promotion.json`
    while `invocation_count` fell through to 14 ledger invocation heartbeats and `acted_on` read
    Brain influence edges — producing `usable 17 > invocation 14` (`inconsistent_chain`).
    """
    import capabilities
    import feedback

    exp_dir = tmp_path / "experiments"
    exp_dir.mkdir()
    db = tmp_path / "brain.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, mode TEXT, pr_number INTEGER)")
    con.execute(
        "CREATE TABLE outcomes ("
        "run_id TEXT PRIMARY KEY, adjudicated_verdict TEXT, verifier_verdict TEXT, "
        "durability TEXT, merged INTEGER, failure_class TEXT)"
    )

    def write_exp(name, *, launched=IN, evaluated=True, state=None, delivery=None):
        d = exp_dir / name
        d.mkdir()
        (d / "meta.json").write_text(json.dumps({"launched_ts": launched}))
        if evaluated:
            (d / "eval-maps.json").write_text("{}")
        if state is not None:
            (d / "synthesis-promotion.json").write_text(json.dumps(state))
        if delivery is not None:
            (d / "producer-delivery.json").write_text(json.dumps(delivery))

    # 17 active-phase usable evaluated experiments in the window (matching the 2026-12-27 03:44Z
    # artifact's `usable 17 > invocation 14` on the old reader):
    # - 6 durable PASS deliveries
    for i in range(6):
        run_id = f"keepalive:o/r#{100 + i}:codex"
        write_exp(
            f"durable-{i}",
            state={"delivery_phase": "durable", "delivery": {"run_id": run_id}},
        )
        con.execute("INSERT INTO runs VALUES (?, 'remote', ?)", (run_id, 100 + i))
        con.execute(
            "INSERT INTO outcomes VALUES (?, 'PASS', 'PASS', 'durable', 1, NULL)", (run_id,)
        )
    # - 2 merged deliveries awaiting the durability sweep
    for i in range(2):
        run_id = f"keepalive:o/r#{200 + i}:codex"
        write_exp(
            f"merged-{i}",
            state={"delivery_phase": "merged", "delivery": {"run_id": run_id}},
        )
        con.execute("INSERT INTO runs VALUES (?, 'remote', ?)", (run_id, 200 + i))
        con.execute(
            "INSERT INTO outcomes VALUES (?, 'PASS', 'PASS', 'pending', 1, NULL)", (run_id,)
        )
    # - 1 delivered experiment whose Brain outcome was learning-excluded
    excl_run = "keepalive:o/r#301:codex"
    write_exp(
        "excluded-delivery",
        state={"delivery_phase": "delegated_or_pr", "delivery": {"run_id": excl_run}},
    )
    con.execute("INSERT INTO runs VALUES (?, 'remote', 301)", (excl_run,))
    con.execute(
        "INSERT INTO outcomes VALUES (?, 'PASS', 'PASS', 'durable', 1, ?)",
        (excl_run, feedback.UNATTRIBUTED_DELEGATION),
    )
    # - 1 delivered experiment with no Brain outcome row yet -> outcome_open
    write_exp(
        "open-delivery",
        state={
            "delivery_phase": "delegated_or_pr",
            "delivery": {"run_id": "keepalive:o/r#302:codex"},
        },
    )
    # - 7 candidate_ready experiments awaiting external delivery link (usable, not acted_on)
    for i in range(7):
        write_exp(f"ready-{i}", state={"delivery_phase": "candidate_ready"})
    # Plus 2 experiments discarded AFTER reaching usable/acted_on (tracked via phase_history):
    # - 1 delivered experiment that broke later and transitioned to discarded (usable + acted_on)
    broke_run = "keepalive:o/r#300:codex"
    write_exp(
        "broke-after-merge",
        state={
            "delivery_phase": "discarded",
            "phase_history": [
                {"to": "evaluated"},
                {"to": "candidate_ready"},
                {"to": "delegated_or_pr"},
                {"to": "merged"},
                {"to": "discarded"},
            ],
            "delivery": {"run_id": broke_run},
        },
    )
    con.execute("INSERT INTO runs VALUES (?, 'remote', 300)", (broke_run,))
    con.execute(
        "INSERT INTO outcomes VALUES (?, 'PASS', 'PASS', 'broke_later', 1, NULL)", (broke_run,)
    )
    # - 1 stale candidate retired after candidate_ready (usable via phase_history, not acted_on)
    write_exp(
        "stale-candidate",
        state={
            "delivery_phase": "discarded",
            "phase_history": [
                {"to": "evaluated"},
                {"to": "candidate_ready"},
                {"to": "discarded"},
            ],
        },
    )
    # 2 evaluated producer experiments invoked by deliver_producer_winner with no passing winner
    for i in range(2):
        write_exp(
            f"no-winner-{i}",
            delivery={
                "candidate_id": f"experiment:no-winner-{i}",
                "status": "no_winner",
                "local_verify": {},
            },
        )
    # 1 evaluated experiment never touched by synthesis-promotion (error written before delivery)
    write_exp("untouched", delivery={"error": "eval timeout", "ts": IN})
    # 1 out-of-window promoted experiment (must not be counted)
    write_exp("old-exp", launched=OLD, state={"delivery_phase": "durable"})
    con.commit()
    con.close()

    # Old ledger unit: only 14 invocation heartbeats (< 17 active usable experiments!).
    ledger = tmp_path / "caps.json"
    capabilities.register(monitor.SYNTHESIS_CAPABILITY, {"status": "wired"}, path=ledger)
    data = json.loads(ledger.read_text())
    data["capabilities"][monitor.SYNTHESIS_CAPABILITY]["event_history"] = [
        {"type": "invocation", "ref": "synthesis_promotion.main", "timestamp": IN - i}
        for i in range(14)
    ]
    ledger.write_text(json.dumps(data))

    # Old Brain edge unit: 25 accepted edges (> usable experiments!).
    old_edges = [
        {
            "capability_id": monitor.SYNTHESIS_CAPABILITY,
            "accepted": 1,
            "created_ts": IN,
            "target_run_id": f"edge-run-{i}",
        }
        for i in range(25)
    ]

    # Positional call works against the old reader too, so restoring the defect fails directly on
    # `usable 17 > invocation 14` and `acted_on 25 > usable 17` instead of a signature mismatch.
    pop_no_db = monitor._synthesis_population(NOW, exp_dir)
    section_no_db = monitor.report(
        now=NOW,
        path=ledger,
        env={},
        inputs={"edges": old_edges, "populations": {monitor.SYNTHESIS_CAPABILITY: pop_no_db}},
    )
    row_no_db = next(
        r for r in section_no_db["rows"] if r["capability"] == monitor.SYNTHESIS_CAPABILITY
    )
    assert monitor.chain_violations(row_no_db) == []
    assert row_no_db["integrity"] == "consistent"
    assert row_no_db["invocation_source"] == "own_record"
    assert (
        row_no_db["situation_count"],
        row_no_db["invocation_count"],
        row_no_db["usable"],
        row_no_db["acted_on"],
    ) == (22, 21, 19, 11)
    assert row_no_db["outcome"] is None and row_no_db["outcome_success"] is None
    assert not any(
        "inconsistent: synthesis-promotion" in line for line in monitor.format_lines(section_no_db)
    )

    # With Brain DB attached, outcomes classify live from `outcomes` for the same 11 acted-on runs.
    pop = monitor._synthesis_population(NOW, exp_dir, db=db)
    section = monitor.report(
        now=NOW,
        path=ledger,
        env={},
        inputs={"edges": old_edges, "populations": {monitor.SYNTHESIS_CAPABILITY: pop}},
    )
    row = next(r for r in section["rows"] if r["capability"] == monitor.SYNTHESIS_CAPABILITY)
    assert row["situation_count"] == 22
    assert row["invocation_count"] == 21
    assert row["usable"] == 19
    assert row["acted_on"] == 11
    assert row["outcome"] == 7  # 6 durable PASS + 1 broke_later
    assert row["outcome_success"] == 6
    assert row["outcome_awaiting_sweep"] == 2
    assert row["outcome_excluded"] == 1
    assert row["outcome_open"] == 1
    assert row["invocation_source"] == "own_record"
    assert row["integrity"] == "consistent"
    assert monitor.chain_violations(row) == []
    assert "ledger invocations on all surfaces 14" in row["scope_note"]
    assert "Brain acted_on 25" in row["scope_note"]
    lines = monitor.format_lines(section)
    assert not any("inconsistent: synthesis-promotion" in line for line in lines)

    # Unreadable Brain leaves outcome steps None while exp_dir counts stay measured.
    unread_db_pop = monitor._synthesis_population(NOW, exp_dir, db=tmp_path / "missing.db")
    assert unread_db_pop["demand"] == 22
    assert unread_db_pop["usable"] == 19
    assert unread_db_pop["situation_chain"]["invocation_count"] == 21
    assert unread_db_pop["situation_chain"]["acted_on"] == 11
    assert unread_db_pop["situation_chain"]["outcome"] is None
    assert unread_db_pop["situation_chain"]["outcome_success"] is None


def test_synthesis_promotion_does_not_count_an_unread_evaluation_as_absent(tmp_path, monkeypatch):
    experiment = tmp_path / "experiment"
    experiment.mkdir()
    (experiment / "meta.json").write_text(json.dumps({"launched_ts": IN}))
    evaluation = experiment / "eval-maps.json"
    evaluation.write_text("{}")
    state = experiment / "synthesis-promotion.json"
    state.write_text(json.dumps({"delivery_phase": "candidate_ready"}))
    stat = os.stat

    def stat_with_unread_evaluation(path, *args, **kwargs):
        if path in (evaluation, str(evaluation)):
            raise PermissionError("evaluation metadata is unreadable")
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as unread:
        unread.setattr(os, "stat", stat_with_unread_evaluation)
        population = monitor._synthesis_population(NOW, tmp_path)
        assert population["demand"] is None
        assert population["usable"] is None
        assert population["situation_chain"]["invocation_count"] is None

    population = monitor._synthesis_population(NOW, tmp_path)
    assert population["demand"] == 1
    assert population["usable"] == 1
    assert population["situation_chain"]["invocation_count"] == 1

    evaluation.unlink()
    population = monitor._synthesis_population(NOW, tmp_path)
    assert population["demand"] == 0
    assert population["usable"] == 0
    assert population["situation_chain"]["invocation_count"] == 0


def test_acted_on_index_matches_the_row_for_synthesis_promotion(tmp_path, monkeypatch):
    """Orchestrator#2141: acted_on_index and acted_on_window_index read synthesis-promotion records."""
    import exp_abcd

    exp_dir = tmp_path / "experiments"
    exp_dir.mkdir()
    t1 = NOW - 10 * 86400
    t2 = NOW - 2 * 86400
    for name, launched, phase in (
        ("e1", t1, "delegated_or_pr"),
        ("e2", t2, "durable"),
        ("e3", t2, "candidate_ready"),
    ):
        d = exp_dir / name
        d.mkdir()
        (d / "meta.json").write_text(json.dumps({"launched_ts": launched}))
        (d / "eval-maps.json").write_text("{}")
        (d / "synthesis-promotion.json").write_text(json.dumps({"delivery_phase": phase}))

    monkeypatch.setattr(exp_abcd, "EXP_DIR", exp_dir)
    miscounted_edges = [
        {"capability_id": monitor.SYNTHESIS_CAPABILITY, "accepted": 1, "created_ts": t2}
        for _ in range(9)
    ]
    monkeypatch.setattr(
        monitor,
        "_brain",
        lambda *_args: {"edges": miscounted_edges, "errors": [], "populations": {}},
    )

    db = tmp_path / "brain.db"
    index, _ = monitor.acted_on_index(db, NOW, [monitor.SYNTHESIS_CAPABILITY])
    assert index == {monitor.SYNTHESIS_CAPABILITY: 2}

    win, _ = monitor.acted_on_window_index(db, {monitor.SYNTHESIS_CAPABILITY: (t2 - 60, NOW)})
    assert win == {monitor.SYNTHESIS_CAPABILITY: 1}

    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path / "absent")
    assert monitor.acted_on_index(db, NOW, [monitor.SYNTHESIS_CAPABILITY])[0] == {
        monitor.SYNTHESIS_CAPABILITY: None
    }
    assert monitor.acted_on_window_index(db, {monitor.SYNTHESIS_CAPABILITY: (t2 - 60, NOW)})[0] == {
        monitor.SYNTHESIS_CAPABILITY: None
    }


def test_synthesis_outcomes_reads_outcomes_row_without_runs_row(tmp_path):
    """Orchestrator#2141: legacy synthesis outcomes mirrored without a `runs` row must still score."""
    exp_dir = tmp_path / "experiments"
    exp_dir.mkdir()
    db = tmp_path / "brain.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, mode TEXT, pr_number INTEGER)")
    con.execute(
        "CREATE TABLE outcomes ("
        "run_id TEXT PRIMARY KEY, adjudicated_verdict TEXT, verifier_verdict TEXT, "
        "durability TEXT, merged INTEGER, failure_class TEXT)"
    )

    def write_exp(name, state):
        d = exp_dir / name
        d.mkdir()
        (d / "meta.json").write_text(json.dumps({"launched_ts": IN}))
        (d / "eval-maps.json").write_text("{}")
        (d / "synthesis-promotion.json").write_text(json.dumps(state))

    # 1. Producer delivery present in both `runs` and `outcomes`.
    write_exp(
        "producer-win",
        {"delivery_phase": "durable", "delivery": {"run_id": "keepalive:o/r#10:codex"}},
    )
    con.execute("INSERT INTO runs VALUES ('keepalive:o/r#10:codex', 'remote', 10)")
    con.execute(
        "INSERT INTO outcomes VALUES ('keepalive:o/r#10:codex', 'PASS', 'PASS', 'durable', 1, NULL)"
    )
    # 2. Legacy synthesis outcome mirrored directly to `outcomes` (no `runs` row).
    write_exp(
        "legacy-synth",
        {"delivery_phase": "durable", "synthesis": {"root_run_id": "exp-legacy:synth"}},
    )
    con.execute(
        "INSERT INTO outcomes VALUES ('exp-legacy:synth', 'PASS', 'PASS', 'durable', 1, NULL)"
    )
    # 3. Acted-on delivery with no outcome recorded yet -> outcome_open.
    write_exp(
        "pending-delivery",
        {"delivery_phase": "delegated_or_pr", "delivery": {"run_id": "keepalive:o/r#11:codex"}},
    )
    con.execute("INSERT INTO runs VALUES ('keepalive:o/r#11:codex', 'remote', 11)")
    con.commit()
    con.close()

    pop = monitor._synthesis_population(NOW, exp_dir, db=db)
    chain = pop["situation_chain"]
    assert (pop["demand"], chain["invocation_count"], pop["usable"], chain["acted_on"]) == (
        3,
        3,
        3,
        3,
    )
    assert (chain["outcome"], chain["outcome_success"], chain["outcome_open"]) == (2, 2, 1)


@pytest.mark.parametrize("legacy_clear", [False, True])
def test_synthesis_promotion_consistent_report_clears_inconsistent_chain_finding(
    tmp_path, monkeypatch, capsys, legacy_clear
):
    """Orchestrator#2141: the weekly CLI output drives closure and retries a failed GitHub update."""
    import adversarial
    import exp_abcd
    import feedback
    import instrument_findings as findings_mod
    import switch_review

    exp_dir = tmp_path / "experiments"
    exp_dir.mkdir()
    d = exp_dir / "exp-1"
    d.mkdir()
    (d / "meta.json").write_text(json.dumps({"launched_ts": IN}))
    (d / "eval-maps.json").write_text("{}")
    promotion_path = d / "synthesis-promotion.json"
    promotion_path.write_text(
        json.dumps({"delivery_phase": "durable", "delivery": {"run_id": "keepalive:o/r#9:codex"}})
    )
    db = tmp_path / "brain.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, mode TEXT, pr_number INTEGER)")
    con.execute(
        "CREATE TABLE outcomes ("
        "run_id TEXT PRIMARY KEY, adjudicated_verdict TEXT, verifier_verdict TEXT, "
        "durability TEXT, merged INTEGER, failure_class TEXT)"
    )
    con.execute("INSERT INTO runs VALUES ('keepalive:o/r#9:codex', 'remote', 9)")
    con.execute(
        "INSERT INTO outcomes VALUES ('keepalive:o/r#9:codex', 'PASS', 'PASS', 'durable', 1, NULL)"
    )
    con.commit()
    con.close()

    ledger = tmp_path / "caps.json"
    capabilities.register(monitor.SYNTHESIS_CAPABILITY, {"status": "wired"}, path=ledger)

    # Seed an open inconsistent_chain finding (as opened by the 2026-12-27 03:44Z artifact).
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setenv("ORCH_STATE_DIR", str(state_dir))
    monkeypatch.setenv("ORCH_LOCAL_RUNTIME", str(state_dir))
    monkeypatch.setenv("ORCH_VALUE_CHAIN_MONITOR", "1")
    monkeypatch.setenv("ORCH_CAPABILITY_HEARTBEATS", "0")
    monkeypatch.setenv("ORCH_CAPABILITY_AUTO_RENEW", "0")
    monkeypatch.setenv(findings_mod.KILL_SWITCH, "1")
    monkeypatch.setattr(capabilities, "REG", ledger)
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(adversarial, "record_shape_measurement", lambda *a, **kw: False)
    now = NOW
    clock = SimpleNamespace(time=lambda: now)
    monkeypatch.setattr(switch_review, "time", clock)
    monkeypatch.setattr(findings_mod, "time", clock)
    for name, reader in (
        ("_gh_call", lambda *a, **kw: (False, "", "offline fixture")),
        ("credential_exposure", lambda: None),
        ("fleet_delivery_measures", lambda **kw: {}),
        ("_unowned_section", lambda stamp: {"status": "disabled"}),
        ("lane_hooks_section", lambda: {}),
        ("switch_states", lambda **kw: {"held_off": [], "on_but_idle": []}),
        ("stale_runners", lambda: []),
        ("mirror_drift", lambda: {"status": "ok"}),
        ("fleet_gates", lambda **kw: {}),
        ("_exploration_gate", lambda: {}),
        ("gate_expiry", lambda **kw: {}),
    ):
        monkeypatch.setattr(switch_review, name, reader)

    artifact = state_dir / findings_mod.ARTIFACTS[findings_mod.VALUE_CHAIN]
    text_report = state_dir / "switch-review.md"

    def publish_weekly_review(at, experiments):
        nonlocal now
        now = at
        monkeypatch.setattr(exp_abcd, "EXP_DIR", experiments)
        assert (
            switch_review.main(["--json", "--env", "process", "--text-out", str(text_report)]) == 0
        )
        # Preserve the stdout payload exactly as the tick's redirection does.
        payload = capsys.readouterr().out
        artifact.write_text(payload, encoding="utf-8")
        return json.loads(payload)

    mark = findings_mod.marker(
        findings_mod.VALUE_CHAIN, monitor.SYNTHESIS_CAPABILITY, "inconsistent_chain"
    )
    issues = {
        2141: {
            "number": 2141,
            "state": "open",
            "state_reason": None,
            "body": f"{mark}\n",
            "title": "inconsistent_chain",
            "labels": [{"name": findings_mod.LABEL}],
            "created_at": _iso(NOW - 3600),
        }
    }
    fail_close = True

    def fake_gh(args):
        endpoint = next(a for a in args[1:] if a.startswith("repos/"))
        method = args[args.index("-X") + 1] if "-X" in args else "GET"
        if endpoint.startswith(f"repos/{findings_mod.REPO}/issues?"):
            return True, json.dumps([list(issues.values())]), ""
        if "/timeline" in endpoint:
            return True, json.dumps([[]]), ""
        if method == "PATCH":
            n = int(endpoint.rsplit("/", 1)[1])
            fields = dict(
                a.split("=", 1) for i, a in enumerate(args) if i > 0 and args[i - 1] == "-f"
            )
            if fields.get("state") == "closed" and fail_close:
                return False, "", "GitHub temporarily unavailable"
            issues[n]["state"] = fields["state"]
            issues[n]["state_reason"] = fields.get("state_reason")
        return True, "{}", ""

    monkeypatch.setattr(findings_mod, "_default_gh", fake_gh)

    def reconcile_weekly_review():
        assert findings_mod.main(["reconcile", "--instrument", findings_mod.VALUE_CHAIN]) == 0
        return json.loads(capsys.readouterr().out)

    fkey = findings_mod.key(
        findings_mod.VALUE_CHAIN, monitor.SYNTHESIS_CAPABILITY, "inconsistent_chain"
    )
    (state_dir / findings_mod.RECORD_NAME).write_text(
        json.dumps(
            {
                "findings": {
                    fkey: {
                        "instrument": findings_mod.VALUE_CHAIN,
                        "capability_id": monitor.SYNTHESIS_CAPABILITY,
                        "kind": "inconsistent_chain",
                        "columns": ["invocation_count", "usable"],
                        "first_seen": NOW - 3600,
                        "last_seen": NOW - 3600,
                        "issue": 2141,
                        "opened_ts": NOW - 3600,
                        "cleared_ts": None,
                        "recurrences": 0,
                        "merged_prs": [],
                    }
                },
                "runs": {},
            }
        )
    )

    # An unread experiment directory holds the finding open.
    publish_weekly_review(NOW, tmp_path / "absent")
    held = reconcile_weekly_review()
    assert held["held_unread"] == 1 and held["closed"] == 0 and issues[2141]["state"] == "open"

    # A symlink loop makes both stat and read fail without relying on filesystem permissions.
    saved_promotion = promotion_path.rename(d / "promotion-backup.json")
    for unread_path in (promotion_path, d / "producer-delivery.json"):
        unread_path.symlink_to(unread_path.name)
        unread_report = publish_weekly_review(NOW + 30, exp_dir)
        unread = findings_mod.unread_columns(unread_report)
        assert "invocation_count" in unread[monitor.SYNTHESIS_CAPABILITY]
        held = reconcile_weekly_review()
        assert held["held_unread"] == 1 and held["closed"] == 0
        assert issues[2141]["state"] == "open"
        unread_path.unlink()

    # A malformed phase must hold this finding without invalidating the whole weekly review.
    promotion_path.write_text(json.dumps({"delivery_phase": ["candidate_ready"]}))
    malformed_report = publish_weekly_review(NOW + 45, exp_dir)
    assert not malformed_report["value_chain"]["inputs_unread"]
    assert "usable" in findings_mod.unread_columns(malformed_report)[monitor.SYNTHESIS_CAPABILITY]
    held = reconcile_weekly_review()
    assert held["held_unread"] == 1 and held["closed"] == 0
    assert issues[2141]["state"] == "open"
    saved_promotion.rename(promotion_path)

    report = publish_weekly_review(NOW + 60, exp_dir)
    row = next(
        row
        for row in report["value_chain"]["rows"]
        if row["capability"] == monitor.SYNTHESIS_CAPABILITY
    )
    assert row["integrity"] == "consistent"
    assert (row["invocation_count"], row["usable"], row["acted_on"], row["outcome_success"]) == (
        1,
        1,
        1,
        1,
    )
    assert findings_mod.value_chain_findings(report) == []
    text = text_report.read_text(encoding="utf-8")
    assert "synthesis-promotion: demand 1;" in text
    assert "inconsistent: synthesis-promotion" not in text
    if legacy_clear:
        record = findings_mod.load_record(state_dir)
        record["findings"][fkey]["cleared_ts"] = NOW + 60
        findings_mod.record_path(state_dir).write_text(json.dumps(record))
    failed = reconcile_weekly_review()
    assert (failed["findings"], failed["closed"], failed["open"], failed["errors"]) == (0, 0, 1, 1)
    assert issues[2141]["state"] == "open"
    assert findings_mod.load_record(state_dir)["findings"][fkey]["cleared_ts"] is None

    fail_close = False
    publish_weekly_review(NOW + 120, exp_dir)
    cleared = reconcile_weekly_review()
    assert (cleared["findings"], cleared["closed"], cleared["open"], cleared["errors"]) == (
        0,
        1,
        0,
        0,
    )
    assert (issues[2141]["state"], issues[2141]["state_reason"]) == ("closed", "completed")
    assert findings_mod.load_record(state_dir)["findings"][fkey]["cleared_ts"] == NOW + 120


@pytest.fixture
def runtime_ac_restored(monkeypatch):
    """The check as it runs when restored; see test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)
