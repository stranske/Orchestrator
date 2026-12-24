"""Rows corrected under the owner's F1 decision (2026-12-21): each column reads the capability's own record."""

import json
import sqlite3
import time

import pytest

import adapters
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
            "CREATE TABLE conversation_summaries (conversation_id TEXT, workspace_uris TEXT, "
            "last_modified_time TEXT)"
        )
        for cid, (workspace, ts, calls) in conversations.items():
            con.execute(
                "INSERT INTO conversation_summaries VALUES (?,?,?)",
                (cid, json.dumps([f"file://{workspace}"]), _stamp(ts)),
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
    got = monitor.agy_confinement(set(), NOW - 90 * 86400)
    assert (got["checked"], got["unread"], got["shared"]) == (5, 1, 0)
    assert sorted(p.rsplit("/", 1)[1] for _, p in got["outside"]) == ["b.py", "c.py"]


def test_only_a_dispatched_folder_in_the_shared_store_is_a_leak(stores):
    isolated, shared, work = stores
    _store(isolated, {"ok": (str(work), IN, [])})
    _store(shared, {"leak": (str(work), IN, None), "by-hand": ("/somewhere/else", IN, None)})
    got = monitor.agy_confinement({str(work.resolve())}, NOW - 90 * 86400)
    assert got["shared"] == 1


def test_an_unreadable_store_is_unmeasured_never_confined(stores):
    assert monitor.agy_confinement(set(), NOW - 90 * 86400) is None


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
            ("l1", "o/r#1", "gemini", "local", IN),
            ("role", "o/r#1", "gemini", "role", IN),  # the role's own record, not a dispatch
            ("far", "o/r#1", "gemini", "remote", IN),
            ("c1", "o/r#1", "codex", "local", IN),
        ],
    )
    con.execute("INSERT INTO influence_edges VALUES ('agy-runtime-isolation', 'o1', 1)")
    return con


def test_the_isolation_row_is_graded_on_confinement_not_on_merged_work(stores, tmp_path):
    isolated, shared, work = stores
    _store(
        isolated,
        {"ok": (str(work), IN, []), "bad": (str(work), IN, [_write(tmp_path / "x" / "b.py")])},
    )
    _store(shared, {"leak": (str(work), IN, None)})
    got = monitor._agy_population(_runs_db(work), NOW - 90 * 86400, NOW)
    chain = got["situation_chain"]
    assert (got["demand"], chain["invocation_count"]) == (2, 1)
    assert (got["usable"], chain["outcome"], chain["outcome_success"]) == (3, 3, 1)
    assert "1 wrote a file outside their folder" in chain["success_scope"]
    assert "b.py" in chain["success_scope"] and "1 used the shared store" in chain["success_scope"]


def test_the_isolation_row_is_unmeasured_without_the_stores(stores):
    got = monitor._agy_population(_runs_db(stores[2]), NOW - 90 * 86400, NOW)
    assert got["demand"] == 2 and got["usable"] is None
    assert got["situation_chain"]["outcome_success"] is None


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


def test_the_test_check_row_reads_its_own_store_and_the_lane(tmp_path, monkeypatch):
    items = [
        {"target": "o/r#1", "pr": n, "action": action}
        for n, action in [(11, "merge"), (12, "merge"), (13, "repair-dispatch"), (14, "merge")]
    ]
    items.append({"target": "o/r#1", "pr": 15, "action": "wait-unmerged"})  # no situation
    checks = [
        _check("o/r#11", "FAIL_HOLLOW", hollow_nodes=["t.py::a"]),
        _check("o/r#12", "UNRUNNABLE"),  # checked, no answer
        _check("o/r#14", "NOT_APPLICABLE"),  # outside the population
        _check("o/r#99", "PASS", trigger="manual"),  # run by hand, not by the lane
        _check("o/r#11", "PASS", ts=IN + 7200),  # the next check of the briefed issue
    ]
    _lane_state(tmp_path, monkeypatch, checks, items)
    arms = [("o/r#1", "invoke"), ("o/r#2", "invoke"), ("o/r#3", "hold")]
    ledger = {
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
    got = monitor._deliberate_break_population(NOW, ledger)
    chain = got["situation_chain"]
    assert (got["demand"], chain["invocation_count"], got["usable"]) == (3, 2, 1)
    assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (2, 1, 1)
    assert chain["outcome_open"] == 1
    assert "1 had a hollow test" in got["usable_scope"]


def test_the_test_check_row_is_unmeasured_without_its_records(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    got = monitor._deliberate_break_population(NOW, {})
    assert got["demand"] is None and got["situation_chain"]["acted_on"] is None
