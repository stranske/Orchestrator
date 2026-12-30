"""Tests for fleet_doctor.py and MCP fleet_diagnose."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

import pytest

import claims
import fleet_doctor
import paths

NOW = 1_700_000_000
TARGET = "stranske/Orchestrator#42"
AGENT = "codex"
# More distinct questions than the old 20-row cap, so a LIMIT 20 query cannot pass.
EXTRA_QUESTIONS = {f"extra-{n:02d}": f"Distinct question {n}?" for n in range(22)}


def _bootstrap_fixture(tmp: Path, *, now: int = NOW) -> tuple[Path, Path]:
    hung_ts = now - 3 * 3600
    db = tmp / "brain.db"
    handoff = tmp / "handoff"
    (handoff / "dispatch-logs").mkdir(parents=True)
    with closing(sqlite3.connect(db)) as w:
        w.executescript("""
            CREATE TABLE owner_questions (
              question_id TEXT PRIMARY KEY, ts INTEGER, run_id TEXT, target TEXT, repo TEXT,
              question TEXT, default_action TEXT, options TEXT,
              expires_ts INTEGER, status TEXT, answer TEXT, answered_ts INTEGER
            );
            CREATE TABLE route_weights (
              version INTEGER, ts INTEGER, task_type TEXT, agent TEXT,
              prior REAL, posterior REAL, n_obs INTEGER, success_rate REAL,
              cost_per_success REAL, score REAL, rationale TEXT, win_start INTEGER, win_end INTEGER,
              PRIMARY KEY (version, task_type, agent)
            );
            CREATE TABLE runs (
              run_id TEXT PRIMARY KEY, ts INTEGER, target TEXT, task_type TEXT,
              agent TEXT, mode TEXT
            );
            CREATE TABLE outcomes (
              run_id TEXT PRIMARY KEY, failure_class TEXT
            );
            """)
        question = "Same question?"
        default = "proceed"
        for repo in ("offload:/tmp/x", "stranske/Workflows"):
            qid = "q-" + hashlib.sha1(f"{repo}::{question}".encode()).hexdigest()[:16]
            w.execute(
                "INSERT INTO owner_questions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    qid,
                    now - 100,
                    None,
                    None,
                    repo,
                    question,
                    default,
                    "[]",
                    now + 86400,
                    "open",
                    None,
                    None,
                ),
            )
        w.execute(
            "INSERT INTO owner_questions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "q-test",
                now,
                None,
                None,
                "fleet",
                "fixture?",
                fleet_doctor.FILTERED_DEFAULT_ACTION,
                "[]",
                now + 86400,
                "open",
                None,
                None,
            ),
        )
        w.executemany(
            "INSERT INTO owner_questions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    qid,
                    now - 50,
                    None,
                    None,
                    "stranske/Workflows",
                    text,
                    "proceed",
                    "[]",
                    now + 86400,
                    "open",
                    None,
                    None,
                )
                for qid, text in EXTRA_QUESTIONS.items()
            ],
        )
        w.execute(
            "INSERT INTO route_weights VALUES (1, ?, 'implement', 'codex', "
            "1, 0.5, 1, 0.5, 0, 0.5, '', 0, 0)",
            (now - 10_000,),
        )
        w.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?)",
            ("r-excl", now - 100, TARGET, "implement", AGENT, "local"),
        )
        w.execute(
            "INSERT INTO outcomes VALUES (?,?)",
            ("r-excl", "transient_infra"),
        )
        w.commit()

    slug_dir = handoff / "claims" / claims._slug(TARGET)  # noqa: SLF001
    slug_dir.mkdir(parents=True)
    log = handoff / "dispatch-logs" / f"{TARGET.replace('/', '__').replace('#', '_')}.{AGENT}.log"
    log.write_text("short dispatch log\n")
    os.utime(log, (hung_ts, hung_ts))
    meta = {
        "target": TARGET,
        "agent": AGENT,
        "lane": "closer",
        "mode": "mid",
        "ts": hung_ts,
        "pid": os.getpid(),
        "log": str(log),
    }
    (slug_dir / "meta").write_text(json.dumps(meta))
    return db, handoff


def test_diagnose_is_readonly_and_detects_hung_claims_and_dupes(tmp_path):
    db, handoff = _bootstrap_fixture(tmp_path)
    before = db.stat()
    before_bytes = db.read_bytes()
    report = fleet_doctor.diagnose(
        db_path=db, handoff_dir=handoff, state_dir=tmp_path / "local-loop", now=NOW
    )
    after = db.stat()
    assert before.st_mtime_ns == after.st_mtime_ns
    assert before.st_size == after.st_size
    assert db.read_bytes() == before_bytes

    hung = [s for s in report["local_slots"] if s.get("hung")]
    assert len(hung) == 1
    assert hung[0]["target"] == TARGET
    assert hung[0]["age_s"] >= 2 * 3600
    assert hung[0]["silent_log"] is True

    assert report["owner_questions_meta"]["filtered_test_value"] >= 1
    returned_ids = {q["question_id"] for q in report["owner_questions"]}
    assert "q-test" not in returned_ids
    assert len(report["owner_questions"]) == 1 + len(EXTRA_QUESTIONS)
    by_text = {q["question"]: q for q in report["owner_questions"]}
    for qid, text in EXTRA_QUESTIONS.items():
        assert by_text[text]["question_id"] == qid
    dup = by_text["Same question?"]
    same_question_rows = [q for q in report["owner_questions"] if q["question"] == "Same question?"]
    assert len(same_question_rows) == 1
    assert set(dup["scopes"]) == {
        "offload:/tmp/x",
        "stranske/Workflows",
    }
    assert len(dup["duplicate_ids"]) == 2
    assert not any(
        q.get("default_action") == fleet_doctor.FILTERED_DEFAULT_ACTION
        for q in report["owner_questions"]
    )
    assert report["owner_questions_meta"]["truncated"] is False
    assert report["owner_questions_meta"]["unique_after_dedupe"] == len(report["owner_questions"])
    assert report["learning_state"]["route_weights_version"] == 1
    assert report["learning_state"]["stale_vs_excluded_outcomes"] is True
    assert report["learning_state"]["newer_excluded_outcomes"] >= 1


def test_learning_state_counts_exclusions_recorded_after_weight_export(tmp_path):
    db, handoff = _bootstrap_fixture(tmp_path)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("ALTER TABLE outcomes ADD COLUMN durability_checked_ts INTEGER")
        conn.execute("UPDATE runs SET ts = ? WHERE run_id = 'r-excl'", (NOW - 20_000,))

    before = fleet_doctor.diagnose(db_path=db, handoff_dir=handoff, now=NOW)["learning_state"]
    assert before["newer_excluded_outcomes"] == 0
    assert before["stale_vs_excluded_outcomes"] is False

    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE outcomes SET durability_checked_ts = ? WHERE run_id = 'r-excl'", (NOW - 100,)
        )

    after = fleet_doctor.diagnose(db_path=db, handoff_dir=handoff, now=NOW)["learning_state"]
    assert after["newer_excluded_outcomes"] == 1
    assert after["stale_vs_excluded_outcomes"] is True


def test_diagnose_reads_dispatch_log_from_the_selected_handoff(tmp_path):
    db, handoff = _bootstrap_fixture(tmp_path)
    snapshot = tmp_path / "handoff-copy"
    shutil.copytree(handoff, snapshot)
    live_log = next((handoff / "dispatch-logs").iterdir())
    os.utime(live_log, (NOW, NOW))

    report = fleet_doctor.diagnose(db_path=db, handoff_dir=snapshot, now=NOW)

    (slot,) = report["local_slots"]
    assert slot["log"] == str(snapshot / "dispatch-logs" / live_log.name)
    assert slot["silent_log"] is True
    assert slot["hung"] is True


def test_mcp_fleet_diagnose_round_trip(tmp_path):
    # MCP subprocess calls diagnose() with wall-clock ``now``; fixture expiry must track that.
    fixture_now = int(time.time())
    db, handoff = _bootstrap_fixture(tmp_path, now=fixture_now)
    env = dict(
        os.environ,
        ORCH_FEEDBACK_DB=str(db),
        HANDOFF_DIR=str(handoff),
        ORCH_STATE_DIR=str(tmp_path),
        ORCH_LOCAL_LOOP_STATE=str(tmp_path / "local-loop"),
    )
    server = paths.MODULE_DIR / "mcp_server.py"
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "fleet_diagnose", "arguments": {}},
        },
    ]
    payload = "".join(json.dumps(r) + "\n" for r in requests)
    proc = subprocess.run(
        [sys.executable, str(server)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    by_id = {m.get("id"): m for m in lines}
    tool_names = {t["name"] for t in by_id[2]["result"]["tools"]}
    assert "fleet_diagnose" in tool_names
    body = json.loads(by_id[3]["result"]["content"][0]["text"])
    assert "local_slots" in body
    assert "owner_questions" in body
    assert "learning_state" in body
    assert isinstance(body["local_slots"], list)
    assert isinstance(body["owner_questions"], list)

    hung = [s for s in body["local_slots"] if s.get("hung")]
    assert len(hung) == 1
    assert hung[0]["target"] == TARGET
    assert hung[0]["silent_log"] is True

    assert body["owner_questions_meta"]["truncated"] is False
    assert len(body["owner_questions"]) == 1 + len(EXTRA_QUESTIONS)
    assert {q["question_id"] for q in body["owner_questions"]} >= set(EXTRA_QUESTIONS)
    assert "Same question?" in {q["question"] for q in body["owner_questions"]}
    assert "local_loop" in body
    assert body["owner_questions_meta"]["filtered_test_value"] >= 1

    assert body["learning_state"]["route_weights_version"] == 1
    assert body["learning_state"]["stale_vs_excluded_outcomes"] is True


def test_mcp_fleet_diagnose_call_tool_delegates(monkeypatch, tmp_path):
    """TOOLS lists fleet_diagnose; _call_tool forwards optional target to fleet_doctor.diagnose."""
    import mcp_server

    tool = next(t for t in mcp_server.TOOLS if t["name"] == "fleet_diagnose")
    props = tool["inputSchema"]["properties"]
    assert "target" in props
    assert "target" not in tool["inputSchema"].get("required", [])

    captured: dict = {}

    def fake_diagnose(**kwargs):
        captured.update(kwargs)
        return {"local_slots": [], "owner_questions": [], "learning_state": {}}

    db = tmp_path / "brain.db"
    handoff = tmp_path / "handoff"
    handoff.mkdir()
    monkeypatch.setattr("fleet_doctor.diagnose", fake_diagnose)
    monkeypatch.setattr(mcp_server.feedback, "resolve_db_path", lambda: db)
    monkeypatch.setattr(mcp_server, "HANDOFF", handoff)

    mcp_server._call_tool("fleet_diagnose", {})
    assert captured["db_path"] == db
    assert captured["handoff_dir"] == handoff
    assert captured["target"] is None

    captured.clear()
    mcp_server._call_tool("fleet_diagnose", {"target": f"  {TARGET}  "})
    assert captured["target"] == TARGET


def test_mcp_fleet_diagnose_forwards_target(tmp_path):
    fixture_now = int(time.time())
    db, handoff = _bootstrap_fixture(tmp_path, now=fixture_now)
    other_target = "stranske/Workflows#99"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?)",
            ("r-other", fixture_now - 200, other_target, "implement", AGENT, "local"),
        )
    other_claim = handoff / "claims" / claims._slug(other_target)  # noqa: SLF001
    other_claim.mkdir()
    (other_claim / "meta").write_text(
        json.dumps(
            {
                "target": other_target,
                "agent": AGENT,
                "lane": "closer",
                "mode": "mid",
                "ts": fixture_now - 3 * 3600,
                "pid": os.getpid(),
            }
        )
    )
    loop_dir = tmp_path / "local-loop"
    loop_dir.mkdir()
    (loop_dir / "stranske__Orchestrator__42.json").write_text(
        json.dumps({"target": TARGET, "status": "done"})
    )
    (loop_dir / "stranske__Workflows__99.json").write_text(
        json.dumps({"target": other_target, "status": "active"})
    )
    env = dict(
        os.environ,
        ORCH_FEEDBACK_DB=str(db),
        HANDOFF_DIR=str(handoff),
        ORCH_LOCAL_LOOP_STATE=str(loop_dir),
    )
    server = paths.MODULE_DIR / "mcp_server.py"
    requests = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "fleet_diagnose", "arguments": {"target": TARGET}},
        },
    ]
    payload = "".join(json.dumps(r) + "\n" for r in requests)
    proc = subprocess.run(
        [sys.executable, str(server)],
        input=payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
    by_id = {m.get("id"): m for m in lines}
    assert not by_id[2]["result"].get("isError"), by_id[2]
    body = json.loads(by_id[2]["result"]["content"][0]["text"])
    assert body["target_filter"] == TARGET
    assert [run["run_id"] for run in body["target_runs"]] == ["r-excl"]
    assert {slot["target"] for slot in body["local_slots"]} == {TARGET, other_target}
    assert body["local_loop"]["by_status"] == {"active": 1, "done": 1}
    assert len(body["owner_questions"]) == 1 + len(EXTRA_QUESTIONS)
    assert "Same question?" in {q["question"] for q in body["owner_questions"]}


def test_target_lookup(tmp_path):
    db, handoff = _bootstrap_fixture(tmp_path)
    completed_target = "stranske/Orchestrator#99"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?)",
            ("r-done", NOW - 500, completed_target, "implement", AGENT, "local"),
        )
        conn.execute(
            "INSERT INTO outcomes VALUES (?,?)",
            ("r-done", "durable"),
        )
    remote_target = "stranske/Orchestrator#43"
    remote_claim = handoff / "claims" / claims._slug(remote_target)  # noqa: SLF001
    remote_claim.mkdir()
    (remote_claim / "meta").write_text(
        json.dumps(
            {
                "target": remote_target,
                "agent": AGENT,
                "lane": "closer",
                "mode": "mid",
                "feedback_mode": "remote",
                "ts": NOW - 3 * 3600,
                "pid": os.getpid(),
            }
        )
    )
    loop_dir = tmp_path / "local-loop"
    loop_dir.mkdir()
    (loop_dir / "stranske__Orchestrator__42.json").write_text(
        json.dumps({"target": TARGET, "status": "active"})
    )
    (loop_dir / "stranske__Workflows__9.json").write_text(
        json.dumps(
            {
                "target": "stranske/Workflows#9",
                "status": "handed-off",
                "handoff_reason": "no runnable agent",
            }
        )
    )
    report = fleet_doctor.diagnose(
        db_path=db, handoff_dir=handoff, state_dir=loop_dir, target=TARGET, now=NOW
    )
    assert report["target_filter"] == TARGET
    assert [run["run_id"] for run in report["target_runs"]] == ["r-excl"]
    assert [slot["target"] for slot in report["local_slots"]] == [TARGET]
    assert report["local_loop"]["by_status"] == {"active": 1, "handed-off": 1}
    assert len(report["owner_questions"]) == 1 + len(EXTRA_QUESTIONS)
    remote_report = fleet_doctor.diagnose(
        db_path=db, handoff_dir=handoff, state_dir=loop_dir, target=remote_target, now=NOW
    )
    assert remote_report["target_runs"] == []
    assert [slot["target"] for slot in remote_report["local_slots"]] == [TARGET]
    assert remote_report["local_loop"]["by_status"] == {"active": 1, "handed-off": 1}
    assert len(remote_report["owner_questions"]) == 1 + len(EXTRA_QUESTIONS)
    completed_report = fleet_doctor.diagnose(
        db_path=db, handoff_dir=handoff, state_dir=loop_dir, target=completed_target, now=NOW
    )
    assert [slot["target"] for slot in completed_report["local_slots"]] == [TARGET]
    assert completed_report["local_loop"]["by_status"] == {"active": 1, "handed-off": 1}
    assert len(completed_report["owner_questions"]) == 1 + len(EXTRA_QUESTIONS)
    assert completed_report["target_runs"] == [
        {
            "run_id": "r-done",
            "ts": NOW - 500,
            "target": completed_target,
            "task_type": "implement",
            "agent": AGENT,
            "mode": "local",
            "failure_class": "durable",
            "durability": None,
        }
    ]


def test_diagnose_checks_claim_leases_at_report_time(tmp_path):
    db, handoff = _bootstrap_fixture(tmp_path)
    target = "stranske/Orchestrator#44"
    claim = handoff / "claims" / claims._slug(target)  # noqa: SLF001
    claim.mkdir()
    (claim / "meta").write_text(
        json.dumps({"target": target, "agent": AGENT, "mode": "local", "ts": NOW - 10})
    )

    report = fleet_doctor.diagnose(db_path=db, handoff_dir=handoff, target=target, now=NOW)
    by_target = {slot["target"]: (slot["age_s"], slot["hung"]) for slot in report["local_slots"]}
    assert by_target[target] == (10, False)
    assert TARGET in by_target
    expired = fleet_doctor.diagnose(
        db_path=db, handoff_dir=handoff, target=target, now=NOW + claims.CLAIM_TTL_DEFAULT
    )
    expired_targets = {slot["target"] for slot in expired["local_slots"]}
    assert target not in expired_targets
    assert TARGET in expired_targets


def test_cli_repo_target_includes_claims_and_all_issue_questions(tmp_path):
    now = int(time.time())
    db, handoff = _bootstrap_fixture(tmp_path, now=now)
    repo = TARGET.split("#", 1)[0]
    other_target = "stranske/Workflows#77"
    other_claim = handoff / "claims" / claims._slug(other_target)  # noqa: SLF001
    other_claim.mkdir()
    (other_claim / "meta").write_text(
        json.dumps(
            {
                "target": other_target,
                "agent": AGENT,
                "lane": "closer",
                "mode": "mid",
                "ts": now - 3 * 3600,
                "pid": os.getpid(),
            }
        )
    )
    loop_dir = tmp_path / "local-loop"
    loop_dir.mkdir()
    (loop_dir / "stranske__Orchestrator__50.json").write_text(
        json.dumps({"target": "stranske/Orchestrator#50", "status": "active"})
    )
    (loop_dir / "stranske__Workflows__77.json").write_text(
        json.dumps(
            {
                "target": other_target,
                "status": "handed-off",
                "handoff_reason": "round cap reached",
            }
        )
    )
    questions = {f"Question {number}?" for number in range(21)}
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?)",
            ("r-other-repo", now - 200, other_target, "implement", AGENT, "local"),
        )
        conn.executemany(
            "INSERT INTO owner_questions "
            "(question_id, ts, target, question, default_action, expires_ts, status) "
            "VALUES (?, ?, ?, ?, 'proceed', ?, 'open')",
            [
                (f"issue-{number}", now, f"{repo}#{number}", question, now + 3600)
                for number, question in enumerate(sorted(questions), start=1)
            ],
        )
        conn.execute(
            "INSERT INTO owner_questions "
            "(question_id, ts, repo, question, default_action, expires_ts, status) "
            "VALUES ('repo', ?, ?, 'Repository question?', 'proceed', ?, 'open')",
            (now, repo, now + 3600),
        )

    proc = subprocess.run(
        [
            sys.executable,
            str(paths.MODULE_DIR / "fleet_doctor.py"),
            "--db",
            str(db),
            "--handoff-dir",
            str(handoff),
            "--state-dir",
            str(loop_dir),
            "--target",
            repo,
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["target_filter"] == repo
    assert [run["run_id"] for run in report["target_runs"]] == ["r-excl"]
    assert {slot["target"] for slot in report["local_slots"]} == {TARGET, other_target}
    assert report["local_loop"]["by_status"] == {"active": 1, "handed-off": 1}
    assert {question["question"] for question in report["owner_questions"]} == (
        questions | {"Repository question?", "Same question?"} | set(EXTRA_QUESTIONS.values())
    )
    assert report["owner_questions_meta"]["truncated"] is False


def test_diagnose_uses_readonly_sqlite_uri_without_changing_process_state(tmp_path, monkeypatch):
    db, handoff = _bootstrap_fixture(tmp_path)
    connects: list[tuple[str, bool]] = []
    real_connect = sqlite3.connect

    def _track_connect(dsn, *args, **kwargs):
        connects.append((str(dsn), kwargs.get("uri", False)))
        return real_connect(dsn, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", _track_connect)

    def _forbidden_subprocess(*_args, **_kwargs):
        raise AssertionError("fleet_doctor.diagnose must not spawn subprocesses")

    monkeypatch.setattr(subprocess, "run", _forbidden_subprocess)
    monkeypatch.setattr(subprocess, "Popen", _forbidden_subprocess)

    def _forbidden_handoff_write(key, value):
        raise AssertionError("fleet_doctor.diagnose must not modify the process environment")

    with monkeypatch.context() as patch:
        patch.setattr(os, "putenv", _forbidden_handoff_write)
        fleet_doctor.diagnose(db_path=db, handoff_dir=handoff, now=NOW)

    assert connects == [(f"{db.as_uri()}?mode=ro", True)]


def test_cli_selftest_exits_zero():
    """Acceptance: ``python3 src/fleet_doctor.py --selftest`` must pass in CI."""
    module = paths.MODULE_DIR / "fleet_doctor.py"
    proc = subprocess.run(
        [sys.executable, str(module), "--selftest"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "selftest: OK" in proc.stdout


def test_unreadable_dispatch_log_is_reported_not_called_hung(tmp_path, monkeypatch):
    db, handoff = _bootstrap_fixture(tmp_path)
    log = next((handoff / "dispatch-logs").iterdir()).resolve()
    real_stat = Path.stat

    def _stat(self, *args, **kwargs):
        if self == log:
            raise PermissionError(13, "Permission denied", str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _stat)
    report = fleet_doctor.diagnose(
        db_path=db, handoff_dir=handoff, state_dir=tmp_path / "local-loop", now=NOW
    )

    (slot,) = report["local_slots"]
    assert slot["age_s"] >= fleet_doctor.HUNG_AGE_S
    assert slot["log_error"] and "Permission denied" in slot["log_error"]
    assert slot["log_age_s"] is None
    assert slot["silent_log"] is False
    assert slot["hung"] is False
    assert report["local_slots_summary"]["hung"] == 0
    assert "LOG-UNREADABLE" in fleet_doctor._format_human(report)  # noqa: SLF001


def test_learning_state_reports_cumulative_broke_later(tmp_path):
    db, handoff = _bootstrap_fixture(tmp_path)
    loop_dir = tmp_path / "local-loop"

    def _learning() -> dict:
        return fleet_doctor.diagnose(db_path=db, handoff_dir=handoff, state_dir=loop_dir, now=NOW)[
            "learning_state"
        ]

    # Minimal schema with no durability column: reported as zero, not omitted.
    assert _learning()["broke_later_outcomes"] == 0
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("ALTER TABLE outcomes ADD COLUMN durability TEXT DEFAULT 'pending'")
    assert _learning()["broke_later_outcomes"] == 0
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.executemany(
            "INSERT INTO outcomes (run_id, failure_class, durability) VALUES (?, NULL, ?)",
            [("r-b1", "broke_later"), ("r-b2", "broke_later"), ("r-d", "durable")],
        )
    assert _learning()["broke_later_outcomes"] == 2
    # No route_weights version yet: the early-return branch still carries the count.
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute("DELETE FROM route_weights")
    state = _learning()
    assert state["route_weights_version"] == 0
    assert state["broke_later_outcomes"] == 2


def test_local_loop_status_and_handoff_reasons(tmp_path, monkeypatch):
    db, handoff = _bootstrap_fixture(tmp_path)
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?)",
            ("r-wf-9", NOW - 200, "stranske/Workflows#9", "implement", AGENT, "local"),
        )
    loop_dir = tmp_path / "local-loop"
    loop_dir.mkdir()
    unchecked_cause = "task/criterion box(es) are unchecked"
    negative_control_rounds = [
        # (a) not closed
        {
            "cause": f"CI is green but 2 {unchecked_cause}",
            "closed": False,
            "pushed": False,
        },
        # (b) never_ran set
        {
            "cause": f"CI is green but 2 {unchecked_cause}",
            "closed": True,
            "never_ran": "rate_limited",
            "pushed": False,
        },
        # (c) pushed=True
        {
            "cause": f"CI is green but 2 {unchecked_cause}",
            "closed": True,
            "pushed": True,
        },
    ]
    for neg_round in negative_control_rounds:
        assert fleet_doctor._unchecked_no_push_rounds([neg_round]) == 0  # noqa: SLF001

    states = {
        "stranske__Orchestrator__50.json": {
            "target": "stranske/Orchestrator#50",
            "status": "active",
            "rounds": [{"ticked": True, "started": NOW}],
        },
        "stranske__Orchestrator__51.json": {
            "target": "stranske/Orchestrator#51",
            "status": "done",
            "rounds": [
                {"ticked": False},
                *negative_control_rounds,
                {
                    "cause": f"CI is green but 2 {unchecked_cause}",
                    "closed": True,
                    "pushed": False,
                },
            ],
        },
        "stranske__Orchestrator__52.json": {
            "target": "stranske/Orchestrator#52",
            "status": "handed-off",
            "handoff_reason": "round cap reached",
            "updated": NOW - 60,
        },
        "stranske__Workflows__9.json": {
            "target": "stranske/Workflows#9",
            "status": "handed-off",
            "handoff_reason": "no runnable agent",
        },
    }
    for name, st in states.items():
        (loop_dir / name).write_text(json.dumps(st))
    (loop_dir / "broken.json").write_text("{not json")
    before = {p.name: p.read_bytes() for p in loop_dir.iterdir()}

    report = fleet_doctor.diagnose(db_path=db, handoff_dir=handoff, state_dir=loop_dir, now=NOW)
    loop = report["local_loop"]
    assert loop["by_status"] == {"active": 1, "done": 1, "handed-off": 2}
    assert loop["first_round_credited"] == 1
    assert loop["unchecked_no_push_rounds"] == 1
    assert {(h["target"], h["handoff_reason"]) for h in loop["handed_off"]} == {
        ("stranske/Orchestrator#52", "round cap reached"),
        ("stranske/Workflows#9", "no runnable agent"),
    }
    assert len(loop["errors"]) == 1 and loop["errors"][0].startswith("broken.json")
    assert {p.name: p.read_bytes() for p in loop_dir.iterdir()} == before

    scoped_report = fleet_doctor.diagnose(
        db_path=db, handoff_dir=handoff, state_dir=loop_dir, target="stranske/Workflows", now=NOW
    )
    assert scoped_report["target_filter"] == "stranske/Workflows"
    assert [run["run_id"] for run in scoped_report["target_runs"]] == ["r-wf-9"]
    assert scoped_report["local_loop"]["by_status"] == {"active": 1, "done": 1, "handed-off": 2}
    assert [slot["target"] for slot in scoped_report["local_slots"]] == [TARGET]
    assert len(scoped_report["owner_questions"]) == 1 + len(EXTRA_QUESTIONS)

    # Default resolution reads ORCH_LOCAL_LOOP_STATE, as local_loop.py does.
    monkeypatch.setenv("ORCH_LOCAL_LOOP_STATE", str(loop_dir))
    env_report = fleet_doctor.diagnose(db_path=db, handoff_dir=handoff, now=NOW)
    assert env_report["local_loop"]["state_dir"] == str(loop_dir.resolve())

    proc = subprocess.run(
        [
            sys.executable,
            str(paths.MODULE_DIR / "fleet_doctor.py"),
            "--db",
            str(db),
            "--handoff-dir",
            str(handoff),
            "--state-dir",
            str(loop_dir),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    assert "HANDED-OFF stranske/Orchestrator#52 reason=round cap reached" in proc.stdout
    assert "first_round_credited=1" in proc.stdout
    assert "unchecked_no_push_rounds=1" in proc.stdout


def test_local_loop_dir_matches_local_loop_without_orch_state_dir(tmp_path, monkeypatch):
    """ORCH_STATE_DIR alone must not steer the doctor away from local_loop's default dir."""
    monkeypatch.delenv("ORCH_LOCAL_LOOP_STATE", raising=False)
    monkeypatch.delenv("ORCH_LOCAL_RUNTIME", raising=False)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "wrong-state-root"))
    local_runtime = Path(
        os.environ.get("ORCH_LOCAL_RUNTIME", Path.home() / ".codex" / "orchestrator")
    )
    expected = str(
        Path(os.environ.get("ORCH_LOCAL_LOOP_STATE", local_runtime / "local-loop")).resolve()
    )
    db, handoff = _bootstrap_fixture(tmp_path)
    report = fleet_doctor.diagnose(db_path=db, handoff_dir=handoff, now=NOW)
    assert report["local_loop"]["state_dir"] == expected


def test_human_cli_lists_all_unique_owner_questions(tmp_path):
    now = int(time.time())
    db, handoff = _bootstrap_fixture(tmp_path, now=now)
    proc = subprocess.run(
        [
            sys.executable,
            str(paths.MODULE_DIR / "fleet_doctor.py"),
            "--db",
            str(db),
            "--handoff-dir",
            str(handoff),
        ],
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert "Same question?" in out
    assert "proceed" in out
    assert "offload:/tmp/x" in out
    assert "stranske/Workflows" in out
    assert out.count("  Q ") == 1 + len(EXTRA_QUESTIONS)


def test_value(tmp_path):
    """Named acceptance: ``test_value`` default_action rows are excluded from owner_questions."""
    db, handoff = _bootstrap_fixture(tmp_path)
    report = fleet_doctor.diagnose(db_path=db, handoff_dir=handoff, now=NOW)
    assert report["owner_questions_meta"]["filtered_test_value"] >= 1
    assert not any(
        q.get("default_action") == fleet_doctor.FILTERED_DEFAULT_ACTION
        for q in report["owner_questions"]
    )
    assert "q-test" not in {q["question_id"] for q in report["owner_questions"]}


def test_test_value_filter_deliberate_break(monkeypatch, tmp_path):
    """Deliberate-break: disabling the filter surfaces the fixture ``q-test`` row."""
    db, handoff = _bootstrap_fixture(tmp_path)
    monkeypatch.setattr(fleet_doctor, "FILTERED_DEFAULT_ACTION", "__no_match__")
    report = fleet_doctor.diagnose(db_path=db, handoff_dir=handoff, now=NOW)
    assert report["owner_questions_meta"]["filtered_test_value"] == 0
    assert "q-test" in {q["question_id"] for q in report["owner_questions"]}


def _write_claim(handoff: Path, target: str, meta: dict) -> None:
    slug_dir = handoff / "claims" / claims._slug(target)  # noqa: SLF001
    slug_dir.mkdir(parents=True, exist_ok=True)
    (slug_dir / "meta").write_text(json.dumps({"target": target, **meta}))


def test_local_slots_include_non_allowlisted_lanes_and_exclude_non_local_claims(tmp_path):
    """All local lanes counted by router.local_capacity appear; non-local and leases do not."""
    db, handoff = _bootstrap_fixture(tmp_path)
    # Remove default bootstrap claim so counts reflect only this test's claims.
    shutil.rmtree(handoff / "claims")
    (handoff / "claims").mkdir()

    repair_target = "stranske/Workflows#6442"
    repair_log = handoff / "dispatch-logs" / "stranske__Workflows_6442.codex.log"
    repair_log.write_text("actively repairing PR\n" * 40)
    os.utime(repair_log, (NOW - 30, NOW - 30))
    _write_claim(
        handoff,
        repair_target,
        {
            "agent": "codex",
            "lane": "closer-repair-1",
            "mode": "full",
            "ts": NOW - 600,
            "pid": os.getpid(),
            "log": str(repair_log),
        },
    )

    repair_base_target = "stranske/Workflows#6443"
    repair_base_log = handoff / "dispatch-logs" / "stranske__Workflows_6443.codex.log"
    repair_base_log.write_text("short\n")
    os.utime(repair_base_log, (NOW - 3 * 3600, NOW - 3 * 3600))
    _write_claim(
        handoff,
        repair_base_target,
        {
            "agent": "codex",
            "lane": "closer-repair",
            "mode": "mid",
            "ts": NOW - 3 * 3600,
            "pid": os.getpid(),
            "log": str(repair_base_log),
        },
    )

    exp_dir = tmp_path / "experiments" / "exp-2256"
    exp_dir.mkdir(parents=True)
    research_log = exp_dir / "codex-arm1.log"
    research_log.write_bytes(b"x" * 288)
    hung_research_ts = NOW - int(15.46 * 3600)
    os.utime(research_log, (hung_research_ts, hung_research_ts))
    research_target = "stranske/Orchestrator#2256"
    _write_claim(
        handoff,
        research_target,
        {
            "agent": "research",
            "lane": "research",
            "pids": [os.getpid()],
            "ts": NOW - int(15.45 * 3600),
            "logs": [str(research_log)],
        },
    )

    experiment_target = "stranske/Orchestrator#2257"
    experiment_log = exp_dir / "experiment.log"
    experiment_log.write_text("running experiment\n" * 40)
    os.utime(experiment_log, (NOW - 20, NOW - 20))
    _write_claim(
        handoff,
        experiment_target,
        {
            "agent": "claude",
            "lane": "experiment",
            "mode": "mid",
            "ts": NOW - 120,
            "pid": os.getpid(),
            "log": str(experiment_log),
        },
    )

    # Non-local claims and campaign-trial reservation leases must stay excluded.
    _write_claim(
        handoff,
        "stranske/Orchestrator#9001",
        {
            "agent": claims.CAMPAIGN_TRIAL_AGENT,
            "pid": 0,
            "ts": NOW - 60,
        },
    )
    _write_claim(
        handoff,
        "stranske/Orchestrator#9002",
        {
            "agent": "codex",
            "lane": "closer",
            "mode": "mid",
            "feedback_mode": "remote",
            "pid": os.getpid(),
            "ts": NOW - 60,
        },
    )
    _write_claim(
        handoff,
        "stranske/Orchestrator#9003",
        {
            "agent": "codex",
            "mode": "offload",
            "pid": os.getpid(),
            "ts": NOW - 60,
        },
    )
    _write_claim(
        handoff,
        "stranske/Orchestrator#9004",
        {
            "agent": "codex",
            "lane": "remote",
            "mode": "full",
            "pid": os.getpid(),
            "ts": NOW - 60,
        },
    )

    report = fleet_doctor.diagnose(
        db_path=db, handoff_dir=handoff, state_dir=tmp_path / "local-loop", now=NOW
    )
    by_target = {slot["target"]: slot for slot in report["local_slots"]}
    assert set(by_target) == {
        repair_target,
        repair_base_target,
        research_target,
        experiment_target,
    }
    assert report["local_slots_summary"] == {"active_local": 4, "hung": 2}

    assert by_target[repair_target]["hung"] is False
    assert by_target[repair_target]["lane"] == "closer-repair-1"

    assert by_target[repair_base_target]["hung"] is True
    assert by_target[repair_base_target]["silent_log"] is True

    research_slot = by_target[research_target]
    assert research_slot["hung"] is True
    assert research_slot["silent_log"] is True
    assert research_slot["log"] == str(research_log)
    assert research_slot["log_bytes"] == 288
    assert research_slot["log_age_s"] == int(15.46 * 3600)

    assert by_target[experiment_target]["hung"] is False


def test_multi_log_research_claims_track_freshest_log_and_errors(tmp_path, monkeypatch):
    """Multi-log meta['logs'] entries are all inspected: active arm prevents false hung."""
    db, handoff = _bootstrap_fixture(tmp_path)
    shutil.rmtree(handoff / "claims")
    (handoff / "claims").mkdir()

    exp_dir = tmp_path / "experiments" / "exp-multi"
    exp_dir.mkdir(parents=True)

    # Claim 1: two arm logs, both old and <= 512 bytes -> silent_log and hung.
    hung_a = exp_dir / "arm-a.log"
    hung_b = exp_dir / "arm-b.log"
    hung_a.write_bytes(b"a" * 288)
    hung_b.write_bytes(b"b" * 120)
    os.utime(hung_a, (NOW - 3 * 3600, NOW - 3 * 3600))
    os.utime(hung_b, (NOW - 4 * 3600, NOW - 4 * 3600))
    t_hung = "stranske/Orchestrator#3001"
    _write_claim(
        handoff,
        t_hung,
        {
            "agent": "research",
            "lane": "research",
            "pids": [os.getpid()],
            "ts": NOW - 4 * 3600,
            "logs": [str(hung_b), str(hung_a)],
        },
    )

    # Claim 2: first arm log old & tiny, second arm log actively writing -> NOT hung.
    stale_arm = exp_dir / "stale-arm.log"
    active_arm = exp_dir / "active-arm.log"
    stale_arm.write_bytes(b"s" * 200)
    active_arm.write_bytes(b"w" * 4096)
    os.utime(stale_arm, (NOW - 5 * 3600, NOW - 5 * 3600))
    os.utime(active_arm, (NOW - 30, NOW - 30))
    t_active = "stranske/Orchestrator#3002"
    _write_claim(
        handoff,
        t_active,
        {
            "agent": "research",
            "lane": "research",
            "pids": [os.getpid()],
            "ts": NOW - 5 * 3600,
            "logs": [str(stale_arm), str(active_arm)],
        },
    )

    # Claim 3: both old, one large (> 512B) and one tiny -> hung=True, silent_log=False.
    large_old = exp_dir / "large-old.log"
    tiny_old = exp_dir / "tiny-old.log"
    large_old.write_bytes(b"L" * 2048)
    tiny_old.write_bytes(b"t" * 100)
    os.utime(large_old, (NOW - 3 * 3600, NOW - 3 * 3600))
    os.utime(tiny_old, (NOW - 3 * 3600, NOW - 3 * 3600))
    t_stalled_after_output = "stranske/Orchestrator#3003"
    _write_claim(
        handoff,
        t_stalled_after_output,
        {
            "agent": "research",
            "lane": "research",
            "pids": [os.getpid()],
            "ts": NOW - 4 * 3600,
            "logs": [str(tiny_old), str(large_old)],
        },
    )

    # Claim 4: one log old & tiny, sibling log unreadable -> log_error set, hung=False.
    ok_old = exp_dir / "ok-old.log"
    blocked_log = exp_dir / "blocked.log"
    ok_old.write_bytes(b"o" * 100)
    blocked_log.write_bytes(b"x" * 100)
    os.utime(ok_old, (NOW - 4 * 3600, NOW - 4 * 3600))
    os.utime(blocked_log, (NOW - 4 * 3600, NOW - 4 * 3600))
    t_unreadable = "stranske/Orchestrator#3004"
    _write_claim(
        handoff,
        t_unreadable,
        {
            "agent": "research",
            "lane": "research",
            "pids": [os.getpid()],
            "ts": NOW - 4 * 3600,
            "logs": [str(ok_old), str(blocked_log)],
        },
    )

    # Direct _log_path helper resolves meta['logs'] instead of nonexistent dispatch-logs path.
    assert (
        fleet_doctor._log_path(  # noqa: SLF001
            handoff, t_hung, "research", {"logs": [str(hung_b), str(hung_a)]}
        )
        == hung_b
    )

    real_stat = Path.stat
    blocked_resolved = blocked_log.resolve()

    def _stat(self, *args, **kwargs):
        if self.resolve() == blocked_resolved:
            raise PermissionError(13, "Permission denied", str(self))
        return real_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", _stat)
    report = fleet_doctor.diagnose(
        db_path=db, handoff_dir=handoff, state_dir=tmp_path / "local-loop", now=NOW
    )
    by_target = {slot["target"]: slot for slot in report["local_slots"]}

    slot_hung = by_target[t_hung]
    assert slot_hung["log"] == str(hung_a)
    assert slot_hung["logs"] == [str(hung_b), str(hung_a)]
    assert slot_hung["log_bytes"] == 288
    assert slot_hung["log_age_s"] == 3 * 3600
    assert slot_hung["silent_log"] is True
    assert slot_hung["hung"] is True

    slot_active = by_target[t_active]
    assert slot_active["log"] == str(active_arm)
    assert slot_active["logs"] == [str(stale_arm), str(active_arm)]
    assert slot_active["log_bytes"] == 4096
    assert slot_active["log_age_s"] == 30
    assert slot_active["silent_log"] is False
    assert slot_active["hung"] is False

    slot_stalled = by_target[t_stalled_after_output]
    assert slot_stalled["log"] == str(large_old)
    assert slot_stalled["log_bytes"] == 2048
    assert slot_stalled["silent_log"] is False
    assert slot_stalled["hung"] is True

    slot_unreadable = by_target[t_unreadable]
    assert slot_unreadable["log_error"] and "Permission denied" in slot_unreadable["log_error"]
    assert slot_unreadable["silent_log"] is False
    assert slot_unreadable["hung"] is False


@pytest.mark.parametrize(
    ("older", "newer", "large"),
    [
        (30.9, 30.1, 4096),  # the same whole second: the size must not pick the older one
        (4 * 3600, 3 * 3600, 2048),  # a newer small log beside an older one with output
    ],
)
def test_the_freshest_log_is_chosen_before_its_age_is_rounded(tmp_path, older, newer, large):
    big, small = tmp_path / "big.log", tmp_path / "small.log"
    big.write_bytes(b"b" * large)
    small.write_bytes(b"s" * 100)
    os.utime(big, (NOW - older, NOW - older))
    os.utime(small, (NOW - newer, NOW - newer))
    meta = {"agent": "research", "ts": NOW - 5 * 3600, "logs": [str(big), str(small)]}
    row = fleet_doctor._inspect_claim(tmp_path, "o/r#1", meta, now=NOW)
    assert (row["log"], row["log_bytes"], row["log_age_s"]) == (str(small), 100, int(newer))
    assert row["silent_log"] is False
    assert row["hung"] is (newer >= fleet_doctor.HUNG_AGE_S)
