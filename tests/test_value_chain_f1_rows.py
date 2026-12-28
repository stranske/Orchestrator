"""Rows corrected under the owner's F1 decision (2026-12-21): each column reads the capability's own record."""

import json
import os
import sqlite3
import time

import pytest

import adapters
import capabilities
import capability_improvement
import feedback
import provision
import value_chain_monitor as monitor

NOW = 1_798_000_000
IN = NOW - 3 * 86400
OLD = NOW - 200 * 86400


def _stamp(ts):
    return time.strftime("%Y-%m-%d %H:%M:%S+00:00", time.gmtime(ts))


def _store(root, conversations):
    """conversations: {id: (workspace, ts, [tool calls])}; None for the calls means no transcript."""
    root.mkdir(parents=True)
    with sqlite3.connect(root / "conversation_summaries.db") as con:
        con.execute(
            # the producer's own column types; both stores hold ISO text in every row (2026-12-24)
            "CREATE TABLE conversation_summaries (conversation_id text, workspace_uris text NOT NULL, "
            "last_modified_time datetime NOT NULL, last_user_input_time datetime NOT NULL)"
        )
        for cid, (workspace, ts, calls) in conversations.items():
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?,?)",
                (cid, json.dumps([f"file://{workspace}"]), _stamp(ts + 600), _stamp(ts)),
            )
            if calls is None:
                continue
            logs = root / "brain" / cid / ".system_generated" / "logs"
            logs.mkdir(parents=True)
            (logs / "transcript_full.jsonl").write_text(
                json.dumps({"tool_calls": calls}) + "\n", encoding="utf-8"
            )


def _write(path, tool="write_file"):
    return {"name": tool, "args": {"Path": str(path)}}


@pytest.fixture
def stores(tmp_path, monkeypatch):
    isolated, shared = tmp_path / "isolated", tmp_path / "home" / "antigravity-cli"
    monkeypatch.setenv("ORCH_GEMINI_DIR", str(isolated))
    monkeypatch.setattr(adapters, "AGY_HOME", shared)
    (tmp_path / "work dir").mkdir()
    return isolated / "antigravity-cli", shared, tmp_path / "work dir"


def test_confinement_names_a_file_written_outside_the_run_folder(stores, tmp_path):
    isolated, shared, work = stores
    encoded = str(work).replace(" ", "%20")
    _store(
        isolated,
        {
            "inside": (encoded, IN, [_write(work / "a.py"), _write("rel.py", "edit_file")]),
            "own-store": (encoded, IN, [_write(isolated / "brain" / "note.md")]),
            "outside": (encoded, IN, [_write(tmp_path / "other" / "b.py")]),
            "sibling": (encoded, IN, [_write(f"{work}-2/c.py")]),  # a prefix is not a parent
            "reader": (encoded, IN, [{"name": "read_file", "args": {"Path": "/etc/hosts"}}]),
            "unread": (encoded, IN, None),
            "old": (encoded, OLD, [_write(tmp_path / "other" / "c.py")]),
        },
    )
    runs = [(f"offload:{work}", IN + n) for n in range(6)]
    got = monitor.agy_confinement(runs, NOW - 90 * 86400)
    assert (len(got["read"]), len(got["unread"]), got["shared"], got["other"]) == (5, 1, set(), 0)
    assert sorted(p.rsplit("/", 1)[1] for p in got["outside"].values()) == ["b.py", "c.py"]


def test_a_conversation_counts_only_for_the_dispatch_that_started_it(stores, tmp_path):
    isolated, _, work = stores
    lane = provision.WORKTREES_DIR / "o__r__1__closer"
    _store(
        isolated,
        {
            "mine": (str(work), IN + 5, []),
            "by-hand": (str(work), IN + 7200, [_write(tmp_path / "other" / "b.py")]),
            "second": (str(work), IN + 30, []),  # one dispatch owns one conversation
            "lane": (str(lane), IN + 5, []),
            "other-issue": (str(provision.WORKTREES_DIR / "o__r__12__closer"), IN + 5, []),
        },
    )
    # The last run's nearest conversation began half an hour later: not its own.
    runs = [(f"offload:{work}", IN), ("o/r#1", IN), ("o/r#2", IN), (f"offload:{work}", IN + 5400)]
    got = monitor.agy_confinement(runs, NOW - 90 * 86400)
    assert (got["read"], got["outside"]) == ({0, 1}, {})
    assert (got["other"], got["other_outside"]) == (3, 1)  # named, never graded


def test_only_a_dispatched_run_in_the_shared_store_is_a_leak(stores):
    isolated, shared, work = stores
    _store(isolated, {"ok": (str(work), IN, [])})
    _store(
        shared,
        {
            "leak": (str(work), IN + 900, None),
            "by-hand": ("/somewhere/else", IN, None),
            "same-folder-by-hand": (str(work), IN + 7200, None),
        },
    )
    runs = [(f"offload:{work}", IN), (f"offload:{work}", IN + 900)]
    got = monitor.agy_confinement(runs, NOW - 90 * 86400)
    assert (got["read"], got["shared"]) == ({0}, {1})


def test_an_unreadable_store_is_unmeasured_never_confined(stores):
    assert monitor.agy_confinement([], NOW - 90 * 86400) is None


@pytest.mark.parametrize(
    "changed",
    # The last one starts like an ISO date from before the window.
    [IN * 1_000_000, "12/21/2026 12:00:00", "", "Dec 21 2026", "2026-01-01 12:00:00 PST"],
)
def test_a_store_that_changes_its_time_format_is_unmeasured_never_confined(stores, changed):
    isolated, _, work = stores
    _store(isolated, {"ok": (str(work), IN, [])})
    with sqlite3.connect(isolated / "conversation_summaries.db") as con:
        con.execute("UPDATE conversation_summaries SET last_modified_time = ?", (changed,))
    assert monitor.agy_confinement([(f"offload:{work}", IN)], NOW - 90 * 86400) is None


def _runs_db(work):
    con = sqlite3.connect(":memory:")
    con.executescript(
        "CREATE TABLE runs (run_id TEXT, target TEXT, agent TEXT, mode TEXT, ts INTEGER);"
        "CREATE TABLE influence_edges (capability_id TEXT, target_run_id TEXT, accepted INTEGER);"
    )
    con.executemany(
        "INSERT INTO runs VALUES (?,?,?,?,?)",
        [
            ("o1", f"offload:{work}", "gemini", "offload", IN),
            ("o2", f"offload:{work}", "gemini", "offload", IN + 600),
            ("o3", f"offload:{work}", "gemini", "offload", IN + 1200),
            ("l1", "o/r#1", "gemini", "local", IN),
            ("role", "o/r#1", "gemini", "role", IN),  # the role's own record, not a dispatch
            ("far", "o/r#1", "gemini", "remote", IN),
            ("c1", "o/r#1", "codex", "local", IN),
        ],
    )
    con.executemany(
        "INSERT INTO influence_edges VALUES ('agy-runtime-isolation', ?, 1)", [("o1",), ("o2",)]
    )
    return con


def test_the_isolation_row_is_graded_on_confinement_not_on_merged_work(stores, tmp_path):
    isolated, shared, work = stores
    _store(
        isolated,
        {
            "ok": (str(work), IN, []),
            "bad": (str(work), IN + 600, [_write(tmp_path / "x" / "b.py")]),
        },
    )
    _store(shared, {"leak": (str(work), IN + 1200, None)})
    got = monitor._agy_population(_runs_db(work), NOW - 90 * 86400, NOW)
    chain = got["situation_chain"]
    assert (got["demand"], chain["invocation_count"]) == (4, 2)
    assert (got["usable"], chain["outcome"], chain["outcome_success"]) == (2, 2, 1)
    assert "1 of these ran without isolation" in chain["success_scope"]  # the leak carries no tag
    assert "1 wrote a file outside their folder" in chain["success_scope"]
    assert "b.py" in chain["success_scope"] and "1 used the shared store" in chain["success_scope"]


def test_an_unread_run_without_the_tag_is_not_taken_from_the_tagged_runs(stores):
    isolated, _, work = stores
    _store(
        isolated,
        {
            "ok": (str(work), IN, []),
            "tagged-unread": (str(work), IN + 600, None),
            "untagged-unread": (str(work), IN + 1200, None),
        },
    )
    got = monitor._agy_population(_runs_db(work), NOW - 90 * 86400, NOW)
    assert got["usable"] == 1
    assert got["usable_scope"].endswith("; 1 unreadable, 0 left none")


def test_the_isolation_row_is_unmeasured_without_the_stores(stores):
    got = monitor._agy_population(_runs_db(stores[2]), NOW - 90 * 86400, NOW)
    assert got["demand"] == 4 and got["usable"] is None
    assert got["situation_chain"]["outcome_success"] is None


def _full_brain_db(tmp_path, monkeypatch, work=None, *, include_gemini=False):
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    if include_gemini and work is not None:
        monkeypatch.setattr(feedback.time, "time", lambda: float(IN))
        feedback.record_run(
            "g1",
            f"offload:{work}",
            "implement",
            "gemini",
            mode="offload",
            capability_ids=[monitor.AGY_CAPABILITY],
            capability_version_ids=["capability-version:agy"],
        )
    else:
        feedback._conn().close()
    return db


def test_brain_does_not_scan_agy_stores(stores, tmp_path, monkeypatch):
    isolated, _, work = stores
    _store(isolated, {"ok": (str(work), IN, [])})
    db = _full_brain_db(tmp_path, monkeypatch, work, include_gemini=True)
    calls: list[tuple[int, int]] = []

    def fail_scan(dispatches, since):
        calls.append((len(dispatches), since))
        raise AssertionError("agy_confinement must not be called by _brain()")

    monkeypatch.setattr(monitor, "agy_confinement", fail_scan)
    got = monitor._brain(db, NOW - 90 * 86400, NOW)
    assert calls == []
    assert monitor.AGY_CAPABILITY not in got["populations"]
    assert monitor.acted_on_index(db, NOW, ["repo-playbook"])[0] == {"repo-playbook": 0}
    assert monitor.acted_on_window_index(db, {"repo-playbook": (NOW - 90 * 86400, NOW)})[0] == {
        "repo-playbook": 0
    }
    assert monitor.supervisor_closure_acceptance(IN, now=NOW, db=db)["status"] == "deadline_missed"
    assert calls == []


def test_agy_population_skips_store_scan_when_no_gemini_dispatches(stores, monkeypatch):
    isolated, _, work = stores
    _store(isolated, {"by-hand": (str(work), IN, [])})
    con = sqlite3.connect(":memory:")
    con.executescript(
        "CREATE TABLE runs (run_id TEXT, target TEXT, agent TEXT, mode TEXT, ts INTEGER);"
        "CREATE TABLE influence_edges (capability_id TEXT, target_run_id TEXT, accepted INTEGER);"
    )
    con.executemany(
        "INSERT INTO runs VALUES (?,?,?,?,?)",
        [
            ("c1", "o/r#1", "codex", "local", IN),
            ("g-remote", "o/r#2", "gemini", "remote", IN),
        ],
    )

    def fail_scan(dispatches, since):
        raise AssertionError("agy_confinement must not scan when there are no gemini dispatches")

    monkeypatch.setattr(monitor, "agy_confinement", fail_scan)
    got = monitor._agy_population(con, NOW - 90 * 86400, NOW)
    chain = got["situation_chain"]
    assert (got["demand"], got["invocation_count"], got["usable"]) == (0, 0, 0)
    assert (
        chain["invocation_count"],
        chain["acted_on"],
        chain["outcome"],
        chain["outcome_success"],
    ) == (
        0,
        0,
        0,
        0,
    )


def test_chain_row_scans_agy_stores_only_for_agy_capability(stores, tmp_path, monkeypatch):
    isolated, _, work = stores
    _store(isolated, {"ok": (str(work), IN, [])})
    db = _full_brain_db(tmp_path, monkeypatch, work, include_gemini=True)
    ledger = tmp_path / "caps.json"
    capabilities.register("repo-playbook", {"status": "generated"}, path=ledger)
    capabilities.register(monitor.AGY_CAPABILITY, {"status": "generated"}, path=ledger)

    real = monitor.agy_confinement
    calls = 0

    def spy(dispatches, since):
        nonlocal calls
        calls += 1
        return real(dispatches, since)

    monkeypatch.setattr(monitor, "agy_confinement", spy)
    other = monitor.chain_row("repo-playbook", now=NOW, path=ledger, db=db)
    assert other is not None and calls == 0
    agy = monitor.chain_row(monitor.AGY_CAPABILITY, now=NOW, path=ledger, db=db)
    assert calls == 1
    assert agy is not None
    assert (agy["situation_count"], agy["usable"], agy["outcome_success"]) == (1, 1, 1)


def test_chain_row_for_monitor_own_row_preserves_agy_usable_count(stores, tmp_path, monkeypatch):
    isolated, _, work = stores
    _store(isolated, {"ok": (str(work), IN, [])})
    ledger = tmp_path / "caps.json"
    capabilities.register(monitor.CAPABILITY_ID, {"status": "generated"}, path=ledger)
    capabilities.register(monitor.AGY_CAPABILITY, {"status": "generated"}, path=ledger)

    # Empty dispatch window: agy-runtime-isolation grades to no_situation without scanning disk.
    empty_db = _full_brain_db(tmp_path / "empty", monkeypatch, work, include_gemini=False)
    calls = 0

    def spy(dispatches, since):
        nonlocal calls
        calls += 1
        return real(dispatches, since)

    real = monitor.agy_confinement
    monkeypatch.setattr(monitor, "agy_confinement", spy)
    own_empty = monitor.chain_row(monitor.CAPABILITY_ID, now=NOW, path=ledger, db=empty_db)
    assert own_empty is not None
    assert (own_empty["situation_count"], own_empty["usable"]) == (1, 1)
    assert calls == 0

    # With a gemini dispatch: monitor's own row loads the Antigravity population and grades it.
    busy_db = _full_brain_db(tmp_path / "busy", monkeypatch, work, include_gemini=True)
    own_busy = monitor.chain_row(monitor.CAPABILITY_ID, now=NOW, path=ledger, db=busy_db)
    assert own_busy is not None
    assert (own_busy["situation_count"], own_busy["usable"]) == (1, 1)
    assert calls == 1


def test_collect_inputs_populates_agy_isolation_row(stores, tmp_path, monkeypatch):
    isolated, _, work = stores
    _store(isolated, {"ok": (str(work), IN, [])})
    db = _full_brain_db(tmp_path, monkeypatch, work, include_gemini=True)
    gh = lambda _args: (False, "", "offline")  # noqa: E731
    inputs = monitor.collect_inputs(now=NOW, gh_fn=gh, repos=[], db=db)
    agy = inputs["populations"][monitor.AGY_CAPABILITY]
    assert (agy["demand"], agy["usable"], agy["situation_chain"]["outcome_success"]) == (1, 1, 1)

    missing = monitor.collect_inputs(now=NOW, gh_fn=gh, repos=[], db=tmp_path / "missing.db")
    unread = missing["populations"][monitor.AGY_CAPABILITY]
    assert unread["demand"] is None and unread["situation_chain"]["invocation_count"] is None


def test_consumer_action_counts_read_the_isolation_row_from_its_own_population(
    stores, tmp_path, monkeypatch
):
    isolated, _, work = stores
    # An unreadable transcript: the dispatch edge is accepted, but no run was checked.
    _store(isolated, {"unread": (str(work), IN, None)})
    db = _full_brain_db(tmp_path, monkeypatch, work, include_gemini=True)
    ledger = tmp_path / "caps.json"
    capabilities.register(monitor.AGY_CAPABILITY, {"status": "generated"}, path=ledger)
    row = monitor.chain_row(monitor.AGY_CAPABILITY, now=NOW, path=ledger, db=db)
    counts = capabilities._consumer_action_counts(now=NOW, path=ledger)
    assert row is not None and row["acted_on"] == 0
    assert counts[monitor.AGY_CAPABILITY] == row["acted_on"]


def test_conftest_isolates_agy_stores():
    assert adapters.AGY_HOME != adapters.HOME / ".gemini" / "antigravity-cli"
    assert adapters.AGY_HOME.name == "antigravity-cli"
    assert monitor._AGY_ISOLATED_ROOT is not None
    assert monitor._AGY_ISOLATED_ROOT != adapters.AGENT_RUNTIME / "gemini" / ".gemini"
    assert "ORCH_GEMINI_DIR" not in os.environ


def _lane_state(tmp_path, monkeypatch, checks, items):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    import break_premerge

    store = break_premerge.store_path()
    store.parent.mkdir(parents=True)
    store.write_text("".join(json.dumps(c) + "\n" for c in checks), encoding="utf-8")
    journal = tmp_path / "closer-core" / "rounds.jsonl"
    journal.parent.mkdir()
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(IN + 60))
    journal.write_text(json.dumps({"ts": ts, "items": items}) + "\n", encoding="utf-8")


def _check(pr, verdict, ts=IN, **extra):
    row = {"kind": "verdict", "ts": ts, "pr": pr, "issue": "o/r#1", "verdict": verdict}
    return {**row, "trigger": "merge", "head": "h", "hollow_nodes": [], **extra}


def _arms(arms):
    return {
        "deliberate-break-verifier": {
            "event_history": [
                {
                    "timestamp": IN + 3600,
                    "metadata": {"lane_hook": "closer:repair", "arm": arm, "target": target},
                }
                for target, arm in arms
            ]
        }
    }


@pytest.mark.parametrize(
    ("first", "second", "after"),  # each issue's next check; None: not checked again yet
    [
        ("PASS", "PASS", (1, 1, 1, 0)),
        ("PASS", "FAIL_HOLLOW", (1, 1, 0, 0)),
        (None, None, (1, 0, 0, 1)),
        ("PASS", None, (1, 0, 0, 1)),  # one issue still pending keeps the pull request pending
        (None, "FAIL_HOLLOW", (1, 1, 0, 0)),  # a failed issue settles it
    ],
)
def test_one_pull_request_answering_two_issues_is_acted_on_once(
    tmp_path, monkeypatch, first, second, after
):
    items = [{"target": "o/r#1", "pr": 11, "action": "merge"}]
    checks = [
        _check("o/r#11", "FAIL_HOLLOW", issue=issue, hollow_nodes=["t.py::a"])
        for issue in ("o/r#1", "o/r#2")
    ]
    for issue, verdict in (("o/r#1", first), ("o/r#2", second)):
        if verdict:
            nodes = ["t.py::a"] if verdict == "FAIL_HOLLOW" else []
            checks.append(_check("o/r#11", verdict, ts=IN + 7200, issue=issue, hollow_nodes=nodes))
    _lane_state(tmp_path, monkeypatch, checks, items)
    ledger = _arms([("o/r#1", "invoke"), ("o/r#2", "invoke")])
    got = monitor._deliberate_break_population(NOW, ledger)
    chain = got["situation_chain"]
    assert got["usable"] == 1
    assert got["actionable"] == 1
    keys = ("acted_on", "outcome", "outcome_success", "outcome_open")
    assert tuple(chain[k] for k in keys) == after


def test_the_test_check_row_reads_its_own_store_and_the_lane(tmp_path, monkeypatch):
    items = [
        {"target": "o/r#1", "pr": n, "action": action}
        for n, action in [(11, "merge"), (12, "merge"), (13, "repair-dispatch"), (14, "merge")]
    ]
    items.append({"target": "o/r#1", "pr": 15, "action": "wait-unmerged"})  # no situation
    checks = [
        _check("o/r#11", "FAIL_HOLLOW", hollow_nodes=["t.py::a"]),
        _check("o/r#12", "UNRUNNABLE"),  # checked, no answer
        _check("o/r#11", "UNRUNNABLE", issue="o/r#2"),  # the PR was relinked: no answer for #2
        _check("o/r#14", "NOT_APPLICABLE"),  # outside the population
        _check("o/r#99", "PASS", trigger="manual"),  # run by hand, not by the lane
        _check("o/r#11", "PASS", ts=IN + 7200),  # the next check of the briefed issue
    ]
    _lane_state(tmp_path, monkeypatch, checks, items)
    ledger = _arms([("o/r#1", "invoke"), ("o/r#2", "invoke"), ("o/r#3", "hold")])
    got = monitor._deliberate_break_population(NOW, ledger)
    chain = got["situation_chain"]
    assert (got["demand"], chain["invocation_count"], got["usable"]) == (3, 2, 1)
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (1, 1, 1)
    assert chain["outcome_open"] == 0
    assert "1 more briefs had no answered check" in chain["success_scope"]  # o/r#2
    assert "1 had a hollow test" in got["usable_scope"]


def test_the_test_check_row_is_unmeasured_without_its_records(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    got = monitor._deliberate_break_population(NOW, {})
    assert got["demand"] is None and got["situation_chain"]["acted_on"] is None
    assert got["actionable"] is None


def test_deliberate_break_actionable_counts_distinct_prs_with_findings_in_window(
    tmp_path, monkeypatch
):
    passing = range(15, 25)
    items = [{"target": "o/r#1", "pr": n, "action": "merge"} for n in range(11, 25)]
    checks = [
        _check("o/r#11", "FAIL_HOLLOW"),
        _check("o/r#11", "FAIL_BROKEN", ts=IN + 120),
        _check("o/r#12", "FAIL_BROKEN"),
        _check("o/r#13", "PASS", node_verdict="FAIL_HOLLOW_NODES"),
        _check("o/r#14", "FAIL_HOLLOW", ts=IN - 120),
        _check("o/r#14", "PASS"),
        _check("o/r#99", "FAIL_BROKEN"),  # no matching lane PR
        *(_check(f"o/r#{n}", "PASS") for n in passing),
    ]
    _lane_state(tmp_path, monkeypatch, checks, items)
    got = monitor._deliberate_break_population(NOW, {}, since=IN)
    assert (got["usable"], got["actionable"]) == (14, 3)

    cap = monitor.DELIBERATE_BREAK_CAPABILITY
    ledger = tmp_path / "capabilities.json"
    capabilities.register(cap, {"status": "canary"}, path=ledger)
    report = monitor.report(now=NOW, path=ledger, inputs={"edges": [], "populations": {cap: got}})
    (row,) = report["rows"]
    assert (row["usable"], row["actionable"], row["acted_on"]) == (14, 3, 0)
    assert capability_improvement.monitor_candidates(report["rows"]) == []


def test_agy_acted_on_index_matches_chain_row_not_influence_edges(stores, tmp_path, monkeypatch):
    isolated, _, work = stores
    _store(isolated, {"unread": (str(work), IN, None)})
    db = _full_brain_db(tmp_path, monkeypatch, work, include_gemini=True)
    ledger = tmp_path / "caps.json"
    capabilities.register(monitor.AGY_CAPABILITY, {"status": "generated"}, path=ledger)
    row = monitor.chain_row(monitor.AGY_CAPABILITY, now=NOW, path=ledger, db=db)
    index, _ = monitor.acted_on_index(db, NOW, [monitor.AGY_CAPABILITY, "other-cap"])
    assert row is not None and row["acted_on"] == 0
    assert index == {monitor.AGY_CAPABILITY: 0, "other-cap": 0}


def test_agy_acted_on_index_is_unmeasured_without_stores(stores, tmp_path, monkeypatch):
    _, _, work = stores
    db = _full_brain_db(tmp_path, monkeypatch, work, include_gemini=True)
    index, _ = monitor.acted_on_index(db, NOW, [monitor.AGY_CAPABILITY])
    assert index == {monitor.AGY_CAPABILITY: None}


def test_agy_acted_on_index_leaves_other_capabilities_scan_free(stores, tmp_path, monkeypatch):
    isolated, _, work = stores
    _store(isolated, {"ok": (str(work), IN, [])})
    db = _full_brain_db(tmp_path, monkeypatch, work, include_gemini=True)
    calls: list[tuple[int, int]] = []

    def fail_scan(dispatches, since):
        calls.append((len(dispatches), since))
        raise AssertionError("agy_confinement must not run for unrelated capabilities")

    monkeypatch.setattr(monitor, "agy_confinement", fail_scan)
    assert monitor.acted_on_index(db, NOW, ["repo-playbook"])[0] == {"repo-playbook": 0}
    assert calls == []


def test_agy_acted_on_window_index_bounds_the_store_scan(stores, tmp_path, monkeypatch):
    isolated, _, work = stores
    _store(isolated, {"ok": (str(work), IN, [])})
    db = _full_brain_db(tmp_path, monkeypatch, work, include_gemini=True)
    inside, _ = monitor.acted_on_window_index(db, {monitor.AGY_CAPABILITY: (IN - 1, NOW)})
    after_run, _ = monitor.acted_on_window_index(db, {monitor.AGY_CAPABILITY: (IN + 1, NOW)})
    assert inside == {monitor.AGY_CAPABILITY: 1}
    assert after_run == {monitor.AGY_CAPABILITY: 0}


def _minimal_brain_db(tmp_path, monkeypatch):
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    feedback.record_run("r1", "o/r#1", "implement", "codex", mode="local", ts=IN)
    return db


def test_deliberate_break_acted_on_index_reads_population_not_edges(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    db = _minimal_brain_db(tmp_path, monkeypatch)
    index, _ = monitor.acted_on_index(db, NOW, [monitor.DELIBERATE_BREAK_CAPABILITY])
    assert index == {monitor.DELIBERATE_BREAK_CAPABILITY: None}


def _register_deliberate_break_ledger(tmp_path, monkeypatch, arms):
    ledger_path = tmp_path / "caps.json"
    capabilities.register(
        monitor.DELIBERATE_BREAK_CAPABILITY,
        _arms(arms)[monitor.DELIBERATE_BREAK_CAPABILITY],
        path=ledger_path,
    )
    monkeypatch.setattr(capabilities, "REG", ledger_path)


def test_deliberate_break_acted_on_window_index_respects_start_end(tmp_path, monkeypatch):
    items = [{"target": "o/r#1", "pr": 11, "action": "merge"}]
    checks = [
        _check("o/r#11", "FAIL_HOLLOW", hollow_nodes=["t.py::a"]),
        _check("o/r#11", "PASS", ts=IN + 7200),
    ]
    _lane_state(tmp_path, monkeypatch, checks, items)
    _register_deliberate_break_ledger(tmp_path, monkeypatch, [("o/r#1", "invoke")])
    db = _minimal_brain_db(tmp_path, monkeypatch)
    full, _ = monitor.acted_on_window_index(
        db, {monitor.DELIBERATE_BREAK_CAPABILITY: (NOW - 90 * 86400, NOW)}
    )
    before_brief, _ = monitor.acted_on_window_index(
        db, {monitor.DELIBERATE_BREAK_CAPABILITY: (NOW - 90 * 86400, IN + 100)}
    )
    assert full == {monitor.DELIBERATE_BREAK_CAPABILITY: 1}
    assert before_brief == {monitor.DELIBERATE_BREAK_CAPABILITY: 0}


def test_deliberate_break_acted_on_index_matches_population(tmp_path, monkeypatch):
    items = [{"target": "o/r#1", "pr": 11, "action": "merge"}]
    checks = [
        _check("o/r#11", "FAIL_HOLLOW", hollow_nodes=["t.py::a"]),
        _check("o/r#11", "PASS", ts=IN + 7200),
    ]
    _lane_state(tmp_path, monkeypatch, checks, items)
    _register_deliberate_break_ledger(tmp_path, monkeypatch, [("o/r#1", "invoke")])
    db = _minimal_brain_db(tmp_path, monkeypatch)
    chain = monitor._deliberate_break_population(NOW)["situation_chain"]
    index, _ = monitor.acted_on_index(db, NOW, [monitor.DELIBERATE_BREAK_CAPABILITY])
    assert index == {monitor.DELIBERATE_BREAK_CAPABILITY: chain["acted_on"]}
