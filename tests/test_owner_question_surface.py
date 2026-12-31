"""The session-start surface for owner questions (2026-12-13).

Before it, 9 of 129 owner questions had ever been answered, each by the interactive session that
raised it; 93 expired unseen. The surface lists a few open questions to an attended top-level Claude
session (a SessionStart hook runs `feedback.py questions --session-start`), and the session asks them
in one AskUserQuestion call. These tests pin who is offered what, the weekly attention cap and its
drain, the deferral record, and the pass number (`questions --funnel`).
"""

from __future__ import annotations

import io
import json
import sqlite3
import time

import pytest

import feedback

NOW = 1_800_000_000
DAY = 86400
TOP_LEVEL = {"CLAUDECODE": "1"}  # a top-level Claude Code session with no other session markers


@pytest.fixture(autouse=True)
def _private_state_dir(tmp_path, monkeypatch):
    """Every test gets its own state folder. The hook writes its run record, snapshot and queue
    under `$ORCH_STATE_DIR`; one test without this read the live snapshot and wrote 28
    "unreadable" runs into the live record (found 2026-12-17)."""
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))


def _brain(tmp_path, monkeypatch):
    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path / "state"))  # the hook's run record
    with feedback._conn():
        pass  # a private Brain at the current schema
    return db


def _q(db, qid, *, target, ts=NOW - DAY, expires=NOW + 3 * DAY, status="open", answered_ts=None):
    con = sqlite3.connect(db)
    con.execute(
        "INSERT INTO owner_questions (question_id, ts, run_id, target, repo, question, "
        "default_action, options, expires_ts, status, answer, answered_ts) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            qid,
            ts,
            None,
            target,
            None,
            f"question {qid}?",
            f"default {qid}",
            json.dumps(["yes", "no"]),
            expires,
            status,
            "yes" if status == "answered" else None,
            answered_ts,
        ),
    )
    con.commit()
    con.close()


def _events(db, event):
    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT question_id, session FROM owner_question_events WHERE event=? ORDER BY question_id",
        (event,),
    ).fetchall()
    con.close()
    return rows


# --- who is offered anything ------------------------------------------------------------------


def test_only_an_attended_claude_code_session_is_offered_questions():
    gate = feedback.owner_question_session_gate
    cc = dict(TOP_LEVEL)
    assert gate(cc) == (True, "")
    # The owner's own desktop session, as measured 2026-12-15: the app sets CHILD_SESSION=1 for it.
    desktop = {
        **cc,
        "CLAUDE_CODE_CHILD_SESSION": "1",
        "CLAUDE_CODE_SESSION_ATTENDED": "1",
        "CLAUDE_CODE_ENTRYPOINT": "claude-desktop",
        "CLAUDE_CODE_ENABLE_ASK_USER_QUESTION_TOOL": "true",
    }
    assert gate(desktop) == (True, "")
    assert gate({**cc, "CLAUDE_CODE_SESSION_ATTENDED": "0"}) == (False, "unattended session")
    assert gate({**cc, "CLAUDE_CODE_ENABLE_ASK_USER_QUESTION_TOOL": "false"})[0] is False
    assert gate({**cc, "ORCH_OWNER_QUESTION_SURFACE": "0"})[0] is False


def test_a_hook_run_outside_claude_code_is_offered_nothing(tmp_path, monkeypatch):
    # Cursor's agent runs ~/.claude/settings.json hooks with none of Claude Code's markers.
    db = _brain(tmp_path, monkeypatch)
    _q(db, "q-a", target="switch:ORCH_A", expires=int(time.time()) + DAY)
    assert feedback.owner_question_session_gate({}) == (False, "not a Claude Code session")
    assert feedback.owner_question_session_start(env={}, stream=io.StringIO("")) == ""
    assert _events(db, "surfaced") == []


def test_an_unattended_session_prints_nothing_and_records_nothing(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    _q(db, "q-a", target="switch:ORCH_A")
    out = feedback.owner_question_session_start(
        env={**TOP_LEVEL, "CLAUDE_CODE_SESSION_ATTENDED": "0"}, stream=io.StringIO("{}"), now=NOW
    )
    assert out == ""
    assert _events(db, "surfaced") == []


def test_every_hook_run_is_counted_by_its_result_and_the_funnel_prints_them(tmp_path, monkeypatch):
    # 2026-12-15: a gate that refused every owner session showed only as `surfaced 0`.
    db = _brain(tmp_path, monkeypatch)
    now = int(time.time())
    start = feedback.owner_question_session_start
    unattended = {**TOP_LEVEL, "CLAUDE_CODE_SESSION_ATTENDED": "0"}
    assert start(env=TOP_LEVEL, stream=io.StringIO(""), now=now) == ""  # nothing open
    _q(db, "q-a", target="switch:ORCH_A", expires=now + DAY)
    start(env=unattended, stream=io.StringIO(""), now=now)
    start(env=unattended, stream=io.StringIO(""), now=now)
    start(env={}, stream=io.StringIO(""), now=now)  # Cursor: not counted, not ours
    start(env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s"}'), now=now)
    runs = feedback.owner_question_hook_runs()
    assert runs["counts"] == {
        "nothing open": 1,
        "refused: unattended session": 2,
        "offered": 1,
    }
    assert runs["last_result"] == "offered"
    text = feedback.format_owner_question_funnel(feedback.owner_question_funnel(now=now))
    assert "session-start hook since" in text
    assert "refused: unattended session 2" in text and "offered 1" in text


def test_a_funnel_with_no_hook_run_says_so(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch)
    text = feedback.format_owner_question_funnel(feedback.owner_question_funnel())
    assert "NOT MEASURABLE" in text and "session-start hook: no run recorded" in text


def test_capability_improve_items_point_at_the_procedure_that_ships(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    now = int(time.time())
    _q(db, "q-c", target="capability-improve:feedback-store", expires=now + DAY)
    out = feedback.owner_question_session_start(env=TOP_LEVEL, stream=io.StringIO(""), now=now)
    procedure = feedback.paths.checkout_root(feedback.Path(feedback.__file__).absolute().parent)
    procedure = procedure / feedback.OWNER_QUESTION_CAPABILITY_PROCEDURE
    assert procedure.exists()
    assert f"brief and carry out by {procedure}" in out


# --- what is offered --------------------------------------------------------------------------


def test_decision_producers_first_then_soonest_expiry_and_at_most_one_batch(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    _q(db, "q-off-soon", target="offload:/x", expires=NOW + 1 * DAY)
    _q(db, "q-off-late", target="offload:/y", expires=NOW + 5 * DAY)
    _q(db, "q-cap", target="capability-improve:x", expires=NOW + 6 * DAY)
    _q(db, "q-sw", target="switch:ORCH_A", expires=NOW + 4 * DAY)
    _q(db, "q-repo", target="stranske/Ready#1", expires=NOW + 2 * DAY)
    _q(db, "q-expired", target="switch:ORCH_B", expires=NOW - 1)
    view = feedback.owner_questions_for_session(NOW)
    assert view["open"] == 5  # the expired one is not open, whatever its status column says
    assert [r["question_id"] for r in view["selected"]] == ["q-sw", "q-cap", "q-repo"]
    assert len(view["selected"]) == 3
    assert view["selected"][0]["options"] == ["yes", "no"]


def test_a_re_raised_question_is_offered_after_a_prior_occurrence_was_deferred(
    tmp_path,
    monkeypatch,
):
    """Deferrals bind to one open occurrence: after expiry and record_owner_question re-opens the
    same id, a historical defer must not hide the new row from the session hook."""
    _brain(tmp_path, monkeypatch)
    q = feedback.record_owner_question(
        "Enable nightly cache warmup?",
        "keep off",
        repo="stranske/Orchestrator",
        expires_days=1,
    )
    assert feedback.record_owner_question_events([q["question_id"]], "deferred") == 1
    view_deferred = feedback.owner_questions_for_session()
    assert view_deferred["selected"] == []

    assert feedback.expire_owner_questions(now=int(time.time()) + 2 * DAY) >= 1
    re_asked = feedback.record_owner_question(
        "Enable nightly cache warmup?",
        "keep off",
        repo="stranske/Orchestrator",
        expires_days=7,
    )
    assert re_asked == {"question_id": q["question_id"], "status": "open", "deduped": False}
    view_fresh = feedback.owner_questions_for_session()
    assert [r["question_id"] for r in view_fresh["eligible"]] == [q["question_id"]]
    assert view_fresh["selected"]
    out = feedback.owner_question_session_start(
        env=TOP_LEVEL,
        stream=io.StringIO('{"session_id": "s-reask"}'),
    )
    assert f"[{q['question_id']}]" in out


def test_re_ask_preserves_prior_surfaced_events_for_funnel_history(tmp_path, monkeypatch):
    """Surfaced events stay append-only when the same question_id is re-opened."""
    _brain(tmp_path, monkeypatch)
    q = feedback.record_owner_question(
        "Enable nightly cache warmup?",
        "keep off",
        repo="stranske/Orchestrator",
        expires_days=1,
    )
    with feedback._conn() as c:
        shown_at = int(
            c.execute(
                "SELECT ts FROM owner_questions WHERE question_id=?", (q["question_id"],)
            ).fetchone()[0]
        )
    assert (
        feedback.record_owner_question_events(
            [q["question_id"]], "surfaced", "s-first", ts=shown_at
        )
        == 1
    )
    assert feedback.expire_owner_questions(now=int(time.time()) + 2 * DAY) >= 1
    feedback.record_owner_question(
        "Enable nightly cache warmup?",
        "keep off",
        repo="stranske/Orchestrator",
        expires_days=7,
    )
    with feedback._conn() as c:
        re_ask_occ = int(
            c.execute(
                "SELECT ts FROM owner_questions WHERE question_id=?", (q["question_id"],)
            ).fetchone()[0]
        )
    assert re_ask_occ > shown_at
    session_key = "shared-session"
    assert (
        feedback.record_owner_question_events(
            [q["question_id"]],
            "surfaced",
            session_key,
            ts=re_ask_occ,
            occurrence_ts=re_ask_occ,
        )
        == 1
    )
    assert (
        feedback.record_owner_question_events(
            [q["question_id"]],
            "surfaced",
            session_key,
            ts=re_ask_occ,
            occurrence_ts=re_ask_occ,
        )
        == 0
    )
    with feedback._conn() as c:
        surfaced = c.execute(
            "SELECT occurrence_ts, ts, session, still_open FROM owner_question_events "
            "WHERE question_id=? AND event='surfaced' ORDER BY occurrence_ts",
            (q["question_id"],),
        ).fetchall()
    assert surfaced == [
        (shown_at, shown_at, "s-first", None),
        (re_ask_occ, re_ask_occ, session_key, None),
    ]
    funnel = feedback.owner_question_funnel()
    assert funnel["measurable"] is True
    assert funnel["since_ts"] == shown_at


def test_owner_question_events_migration_preserves_legacy_rows(tmp_path, monkeypatch):
    """Pre-occurrence rows keep ts, session, still_open and gain occurrence_ts on upgrade."""
    db = tmp_path / "legacy.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(feedback, "_SCHEMA_ENSURED", set())
    con = sqlite3.connect(db)
    con.executescript("""
        CREATE TABLE runs (run_id TEXT PRIMARY KEY, ts INTEGER, source TEXT);
        CREATE TABLE outcomes (run_id TEXT PRIMARY KEY);
        CREATE TABLE owner_questions (
          question_id TEXT PRIMARY KEY, ts INTEGER, run_id TEXT, target TEXT, repo TEXT,
          question TEXT, default_action TEXT, options TEXT,
          expires_ts INTEGER, status TEXT DEFAULT 'open',
          answer TEXT, answered_ts INTEGER, settled_evidence TEXT, duplicate_of TEXT
        );
        CREATE TABLE owner_question_events (
          question_id TEXT NOT NULL, event TEXT NOT NULL, session TEXT NOT NULL DEFAULT '',
          ts INTEGER NOT NULL, still_open INTEGER,
          PRIMARY KEY (question_id, event, session)
        );
        INSERT INTO owner_questions VALUES (
          'q-old', 100, NULL, 'switch:X', NULL, 'old?', 'default', '[]',
          999999, 'open', NULL, NULL, NULL, NULL
        );
        INSERT INTO owner_question_events VALUES ('q-old', 'surfaced', 's-legacy', 120, 1);
        PRAGMA user_version = 1;
        """)
    con.commit()
    con.close()
    with feedback._conn() as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(owner_question_events)").fetchall()}
        row = c.execute(
            "SELECT question_id, event, session, occurrence_ts, ts, still_open "
            "FROM owner_question_events"
        ).fetchone()
    assert "occurrence_ts" in cols
    assert row == ("q-old", "surfaced", "s-legacy", 100, 120, 1)


def test_same_second_reask_queues_current_deferral_but_not_stale(tmp_path, monkeypatch):
    """A current-occurrence queued deferral binds; a prior-occurrence one does not."""
    _brain(tmp_path, monkeypatch)
    t0 = int(time.time())
    q = feedback.record_owner_question(
        "Rotate webhook signing keys?",
        "keep current keys",
        repo="stranske/Orchestrator",
        expires_days=1,
    )
    with feedback._conn() as c:
        occ1 = int(
            c.execute(
                "SELECT ts FROM owner_questions WHERE question_id=?", (q["question_id"],)
            ).fetchone()[0]
        )
    assert feedback._queue_owner_question_events(
        [q["question_id"]], "deferred", "s-same", occ1, occurrence_ts=occ1
    )
    assert feedback.expire_owner_questions(now=t0 + 2 * DAY) >= 1
    feedback.record_owner_question(
        "Rotate webhook signing keys?",
        "keep current keys",
        repo="stranske/Orchestrator",
        expires_days=7,
    )
    with feedback._conn() as c:
        occ2 = int(
            c.execute(
                "SELECT ts FROM owner_questions WHERE question_id=?", (q["question_id"],)
            ).fetchone()[0]
        )
    assert occ2 > occ1
    assert (
        feedback.record_owner_question_events(
            [q["question_id"]], "surfaced", "s-same", ts=occ2, occurrence_ts=occ2
        )
        == 1
    )
    assert feedback._queue_owner_question_events(
        [q["question_id"]], "deferred", "s-same", occ2, occurrence_ts=occ2
    )
    assert feedback._queue_owner_question_events(
        [q["question_id"]], "deferred", "s-same", occ1, occurrence_ts=occ1
    )
    assert feedback.flush_owner_question_pending_events() == 3
    view = feedback.owner_questions_for_session(now=occ2 + 120)
    assert view["selected"] == []
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT occurrence_ts, event, session FROM owner_question_events "
            "WHERE question_id=? ORDER BY occurrence_ts, event",
            (q["question_id"],),
        ).fetchall()
    assert rows == [
        (occ2, "deferred", "s-same"),
        (occ2, "surfaced", "s-same"),
    ]


def test_late_queued_deferral_does_not_hide_a_new_occurrence(tmp_path, monkeypatch):
    """A deferral queued for a prior occurrence is ignored after record_owner_question re-opens."""
    _brain(tmp_path, monkeypatch)
    t0 = int(time.time())
    q = feedback.record_owner_question(
        "Pause stale mirror drift checks?",
        "keep running",
        repo="stranske/Orchestrator",
        expires_days=1,
    )
    assert feedback.record_owner_question_events([q["question_id"]], "deferred", ts=t0) == 1
    assert feedback._queue_owner_question_events([q["question_id"]], "deferred", "", t0 + 60)
    assert feedback.expire_owner_questions(now=t0 + 2 * DAY) >= 1
    feedback.record_owner_question(
        "Pause stale mirror drift checks?",
        "keep running",
        repo="stranske/Orchestrator",
        expires_days=7,
    )
    assert feedback.flush_owner_question_pending_events() == 1
    view = feedback.owner_questions_for_session(now=t0 + 2 * DAY + 120)
    assert [r["question_id"] for r in view["eligible"]] == [q["question_id"]]


def test_a_deferred_question_is_not_offered_again_and_still_ratifies_its_default(
    tmp_path, monkeypatch
):
    db = _brain(tmp_path, monkeypatch)
    _q(db, "q-a", target="switch:ORCH_A", expires=int(time.time()) + DAY)
    _q(db, "q-b", target="switch:ORCH_B", expires=int(time.time()) + DAY)
    assert feedback.record_owner_question_events(["q-a", "q-nope"], "deferred") == 1
    view = feedback.owner_questions_for_session()
    assert [r["question_id"] for r in view["eligible"]] == ["q-b"]
    assert view["asks"] == 1  # a deferral is an ask: the owner spent attention on it
    # Deferring does not decide: the question stays open and its default applies at expiry.
    assert feedback.expire_owner_questions(now=int(time.time()) + 2 * DAY) == 2


def test_an_unknown_event_name_is_refused():
    try:
        feedback.record_owner_question_events(["q"], "answered")
    except ValueError:
        return
    raise AssertionError("only surfaced and deferred are events")


# --- the weekly cap and its drain ---------------------------------------------------------------


def test_a_fresh_store_has_zero_asks_and_offers_a_full_batch(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    _q(db, "q-a", target="switch:ORCH_A")
    view = feedback.owner_questions_for_session(NOW)
    assert view["asks"] == 0  # a countable zero, asserted as zero
    assert view["next_slot_ts"] is None
    assert len(view["selected"]) == 1


def test_a_used_week_offers_nothing_and_prints_when_it_drains(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    weekly = feedback.OWNER_QUESTION_WEEKLY_ASKS
    oldest = NOW - 6 * DAY
    for i in range(weekly):
        _q(db, f"q-done{i}", target="switch:X", status="answered", answered_ts=oldest + i * 60)
    _q(db, "q-open", target="switch:ORCH_A")
    view = feedback.owner_questions_for_session(NOW)
    assert view["asks"] == weekly
    assert view["selected"] == []
    assert view["next_slot_ts"] == oldest + feedback.OWNER_QUESTION_WINDOW_S
    text = feedback.format_owner_question_surface(view, cli="py fb.py", switch_report=None)
    assert f"asks this week {weekly}/{weekly}" in text
    assert "next slot opens" in text and "none offered" in text
    # The drain: one day later the oldest ask has left the window, with nothing having run.
    later = feedback.owner_questions_for_session(NOW + DAY + 1)
    assert later["asks"] == weekly - 1
    assert [r["question_id"] for r in later["selected"]] == ["q-open"]


def test_the_batch_never_exceeds_what_the_week_has_left(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    weekly = feedback.OWNER_QUESTION_WEEKLY_ASKS
    for i in range(weekly - 1):
        _q(db, f"q-done{i}", target="switch:X", status="answered", answered_ts=NOW - DAY)
    for i in range(3):
        _q(db, f"q-open{i}", target="switch:Y")
    assert len(feedback.owner_questions_for_session(NOW)["selected"]) == 1


# --- the hook --------------------------------------------------------------------------------


def test_session_start_lists_the_batch_and_records_it_once_per_session(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    now = int(time.time())
    _q(db, "q-a", target="switch:ORCH_A", expires=now + DAY)
    stdin = json.dumps({"session_id": "s-1", "source": "startup"})
    out = feedback.owner_question_session_start(env=TOP_LEVEL, stream=io.StringIO(stdin))
    assert "[q-a] switch:ORCH_A" in out
    assert "AskUserQuestion" in out and "questions defer" in out and " answer " in out
    assert "Default: default q-a" in out and "Options: yes | no" in out
    feedback.owner_question_session_start(env=TOP_LEVEL, stream=io.StringIO(stdin))
    assert _events(db, "surfaced") == [("q-a", "s-1")]


def test_nothing_open_prints_nothing(tmp_path, monkeypatch):
    _brain(tmp_path, monkeypatch)
    assert feedback.owner_question_session_start(env=TOP_LEVEL, stream=io.StringIO("")) == ""


def test_an_unreadable_store_is_one_line_not_silence(tmp_path, monkeypatch):
    def broken(*_a, **_k):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(feedback, "owner_questions_for_session", broken)
    out = feedback.owner_question_session_start(env=TOP_LEVEL, stream=io.StringIO(""))
    assert out.startswith("## Open owner questions (Orchestrator): unreadable (OperationalError")


def test_a_locked_brain_gets_the_longer_hook_wait_and_a_failed_record_still_shows_the_list(
    tmp_path, monkeypatch
):
    db = _brain(tmp_path, monkeypatch)
    now = int(time.time())
    _q(db, "q-a", target="switch:ORCH_A", expires=now + DAY)
    waits = {}
    real_view = feedback.owner_questions_for_session

    def view(now=None, **kw):
        waits["read"] = kw.get("timeout")
        return real_view(now, **kw)

    def locked(_ids, _event, _session="", *, timeout=2.0, ts=None):
        waits["write"] = timeout
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(feedback, "owner_questions_for_session", view)
    monkeypatch.setattr(feedback, "record_owner_question_events", locked)
    out = feedback.owner_question_session_start(env=TOP_LEVEL, stream=io.StringIO(""), now=now)
    assert "[q-a] switch:ORCH_A" in out and "unreadable" not in out
    assert waits["read"] >= 5 and waits["write"] >= 4
    assert waits["read"] + waits["write"] < 15  # the hook's timeout in ~/.claude/settings.json
    assert feedback.owner_question_hook_runs()["counts"] == {"offered (surfaced queued)": 1}
    assert [e["question_id"] for e in feedback.owner_question_pending_events()] == ["q-a"]


def _hold_brain_lock(db):
    """Another connection holding the Brain's write lock, as a tick's long write does."""
    con = sqlite3.connect(db, timeout=0, isolation_level=None)
    con.execute("BEGIN EXCLUSIVE")
    return con


def _surfaced_ts(db):
    con = sqlite3.connect(db)
    rows = con.execute(
        "SELECT question_id, session, ts FROM owner_question_events WHERE event='surfaced' "
        "ORDER BY ts, session"
    ).fetchall()
    con.close()
    return rows


def test_a_lock_longer_than_the_wait_lists_the_last_read_and_queues_its_record(
    tmp_path, monkeypatch
):
    # 2026-12-17 00:00-00:04 UTC: a lock held for minutes made 9 of 12 runs print "unreadable".
    db = _brain(tmp_path, monkeypatch)
    monkeypatch.setattr(feedback, "OWNER_QUESTION_HOOK_READ_TIMEOUT_S", 0.1)
    monkeypatch.setattr(feedback, "OWNER_QUESTION_HOOK_WRITE_TIMEOUT_S", 0.1)
    now = int(time.time())
    _q(db, "q-a", target="switch:ORCH_A", expires=now + DAY)
    start = feedback.owner_question_session_start
    live = start(env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s-1"}'), now=now)
    assert "[q-a]" in live and "Brain was busy" not in live

    holder = _hold_brain_lock(db)
    try:
        out = start(env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s-2"}'), now=now + 600)
    finally:
        holder.rollback()
        holder.close()
    assert "[q-a] switch:ORCH_A" in out and "unreadable" not in out
    as_of = time.strftime("%H:%M UTC", time.gmtime(now))
    assert f"(as of {as_of}; the Brain was busy)" in out
    pending = feedback.owner_question_pending_events()
    assert len(pending) == 1
    assert pending[0]["question_id"] == "q-a"
    assert pending[0]["event"] == "surfaced"
    assert pending[0]["session"] == "s-2"
    assert pending[0]["ts"] == now + 600
    assert "occurrence_ts" in pending[0]
    runs = feedback.owner_question_hook_runs()
    assert runs["counts"] == {"offered": 1, "offered (snapshot) (surfaced queued)": 1}
    assert "surfaced events queued 1" in feedback.format_owner_question_funnel(
        feedback.owner_question_funnel(now=now + 600)
    )

    # The next run that reads the Brain writes the queued event first, at its own time.
    start(env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s-3"}'), now=now + 1200)
    assert _surfaced_ts(db) == [
        ("q-a", "s-1", now),
        ("q-a", "s-2", now + 600),
        ("q-a", "s-3", now + 1200),
    ]
    assert feedback.owner_question_pending_events() == []
    assert feedback.owner_question_hook_runs()["queued"] == 0


def test_a_lock_with_no_fresh_snapshot_is_still_unreadable(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    monkeypatch.setattr(feedback, "OWNER_QUESTION_HOOK_READ_TIMEOUT_S", 0.1)
    now = int(time.time())
    _q(db, "q-a", target="switch:ORCH_A", expires=now + 3 * DAY)
    start = feedback.owner_question_session_start
    start(env=TOP_LEVEL, stream=io.StringIO(""), now=now)
    too_late = now + feedback.OWNER_QUESTION_SNAPSHOT_MAX_AGE_S + 1
    holder = _hold_brain_lock(db)
    try:
        out = start(env=TOP_LEVEL, stream=io.StringIO(""), now=too_late)
    finally:
        holder.rollback()
        holder.close()
    assert out.startswith("## Open owner questions (Orchestrator): unreadable (OperationalError")
    assert "no snapshot under 6 h" in out
    assert feedback.owner_question_pending_events() == []


@pytest.mark.parametrize("change", ["answer", "defer"])
def test_answering_or_deferring_drops_the_snapshot(tmp_path, monkeypatch, change):
    # An answered question must never be listed again from an old read.
    db = _brain(tmp_path, monkeypatch)
    monkeypatch.setattr(feedback, "OWNER_QUESTION_HOOK_READ_TIMEOUT_S", 0.1)
    now = int(time.time())
    _q(db, "q-a", target="switch:ORCH_A", expires=now + DAY)
    start = feedback.owner_question_session_start
    start(env=TOP_LEVEL, stream=io.StringIO(""), now=now)
    if change == "answer":
        assert feedback.answer_owner_question("q-a", "yes") is True
    else:
        assert feedback.record_owner_question_events(["q-a"], "deferred") == 1
    holder = _hold_brain_lock(db)
    try:
        out = start(env=TOP_LEVEL, stream=io.StringIO(""), now=now + 60)
    finally:
        holder.rollback()
        holder.close()
    assert "unreadable" in out and "[q-a]" not in out


def test_a_snapshot_drops_questions_expired_since_it_was_read(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    monkeypatch.setattr(feedback, "OWNER_QUESTION_HOOK_READ_TIMEOUT_S", 0.1)
    now = int(time.time())
    _q(db, "q-a", target="switch:ORCH_A", expires=now + 100)
    _q(db, "q-b", target="switch:ORCH_B", expires=now + DAY)
    start = feedback.owner_question_session_start
    start(env=TOP_LEVEL, stream=io.StringIO(""), now=now)
    holder = _hold_brain_lock(db)
    try:
        out = start(env=TOP_LEVEL, stream=io.StringIO(""), now=now + 200)
    finally:
        holder.rollback()
        holder.close()
    assert "[q-b]" in out and "[q-a]" not in out


def test_a_refused_flush_keeps_every_event_queued(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    now = int(time.time())
    _q(db, "q-a", target="switch:ORCH_A", expires=now + DAY)
    _q(db, "q-b", target="switch:ORCH_B", expires=now + DAY)
    assert feedback._queue_owner_question_events(["q-a", "q-b"], "surfaced", "s-1", now - 60)
    holder = _hold_brain_lock(db)
    try:
        with pytest.raises(sqlite3.OperationalError):
            feedback.flush_owner_question_pending_events(timeout=0.1)
    finally:
        holder.rollback()
        holder.close()
    assert [e["question_id"] for e in feedback.owner_question_pending_events()] == ["q-a", "q-b"]
    assert feedback.flush_owner_question_pending_events() == 2
    assert _surfaced_ts(db) == [("q-a", "s-1", now - 60), ("q-b", "s-1", now - 60)]
    assert feedback.flush_owner_question_pending_events() == 0  # nothing left, nothing twice


def test_a_locked_read_waits_once_in_a_fresh_hook_process(tmp_path, monkeypatch):
    # 2026-12-17 live check: under a held lock the hook took 10.8 s of its 15 s, because a
    # process's first `_conn` waits for the schema write and then again for the schema check.
    db = _brain(tmp_path, monkeypatch)
    monkeypatch.setattr(feedback, "_SCHEMA_ENSURED", set())  # as in a new hook process
    monkeypatch.setattr(feedback, "OWNER_QUESTION_HOOK_READ_TIMEOUT_S", 0.5)
    now = int(time.time())
    _q(db, "q-a", target="switch:ORCH_A", expires=now + DAY)
    holder = _hold_brain_lock(db)
    try:
        t0 = time.monotonic()
        out = feedback.owner_question_session_start(env=TOP_LEVEL, stream=io.StringIO(""), now=now)
        elapsed = time.monotonic() - t0
    finally:
        holder.rollback()
        holder.close()
    assert "unreadable" in out  # no snapshot yet
    assert 0.5 <= elapsed < 0.85, elapsed  # one read wait, not two


def test_a_brain_locked_after_the_read_costs_one_write_wait(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    monkeypatch.setattr(feedback, "_SCHEMA_ENSURED", set())
    monkeypatch.setattr(feedback, "OWNER_QUESTION_HOOK_WRITE_TIMEOUT_S", 0.5)
    now = int(time.time())
    _q(db, "q-a", target="switch:ORCH_A", expires=now + DAY)
    assert feedback._queue_owner_question_events(["q-a"], "surfaced", "s-0", now - 60)
    real_view = feedback.owner_questions_for_session
    held = []

    def read_then_lock(now=None, **kw):
        view = real_view(now, **kw)
        held.append(_hold_brain_lock(db))  # a tick takes the lock between read and record
        return view

    monkeypatch.setattr(feedback, "owner_questions_for_session", read_then_lock)
    try:
        t0 = time.monotonic()
        out = feedback.owner_question_session_start(
            env=TOP_LEVEL, stream=io.StringIO('{"session_id": "s-1"}'), now=now
        )
        elapsed = time.monotonic() - t0
    finally:
        for h in held:
            h.rollback()
            h.close()
    assert "[q-a]" in out
    assert elapsed < 0.95, elapsed  # one write wait (the flush), plus the short schema retry
    assert [(e["session"], e["ts"]) for e in feedback.owner_question_pending_events()] == [
        ("s-0", now - 60),
        ("s-1", now),
    ]
    assert feedback.owner_question_hook_runs()["counts"] == {"offered (surfaced queued)": 1}


def test_the_cli_entry_exits_zero(tmp_path, monkeypatch, capsys):
    db = _brain(tmp_path, monkeypatch)
    _q(db, "q-a", target="switch:ORCH_A", expires=int(time.time()) + DAY)
    for name in ("CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ATTENDED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CLAUDECODE", "1")
    monkeypatch.setattr(feedback.sys, "stdin", io.StringIO(""))
    assert feedback.main(["questions", "--session-start"]) == 0
    assert "[q-a]" in capsys.readouterr().out
    assert feedback.main(["questions", "defer", "q-a"]) == 0
    assert feedback.main(["questions", "defer", "q-unknown"]) == 1


def test_hook_input_never_blocks_on_a_terminal():
    class Tty(io.StringIO):
        def isatty(self):
            return True

    assert feedback._session_hook_input(Tty('{"session_id": "x"}')) == {}
    assert feedback._session_hook_input(io.StringIO("not json")) == {}


# --- the pass number --------------------------------------------------------------------------


def test_before_the_surface_ever_runs_the_share_is_unmeasurable_not_zero(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    _q(db, "q-a", target="switch:ORCH_A", status="expired_default", expires=NOW - DAY)
    f = feedback.owner_question_funnel(now=NOW)
    assert f["measurable"] is False and f["answered_share"] is None
    assert "NOT MEASURABLE" in feedback.format_owner_question_funnel(f)


def test_the_raised_population_counts_questions_raised_after_the_first_surfacing(
    tmp_path, monkeypatch
):
    db = _brain(tmp_path, monkeypatch)
    now = int(time.time())  # the surfaced event is stamped with the wall clock
    _q(db, "q-before", target="switch:ORCH_Z", ts=now - 30 * DAY, status="answered")
    _q(db, "q-seen", target="switch:ORCH_A", ts=now - 20 * DAY)
    feedback.record_owner_question_events(["q-seen"], "surfaced", "s")
    since = sqlite3.connect(db).execute("SELECT MIN(ts) FROM owner_question_events").fetchone()[0]
    assert feedback.owner_question_funnel(now=now + 2 * DAY)["since_ts"] == since
    _q(
        db,
        "q-ans",
        target="switch:ORCH_B",
        ts=since + 10,
        status="answered",
        answered_ts=since + 20,
    )
    _q(db, "q-lapsed", target="offload:/x", ts=since + 10, expires=since + 60)  # open, expired
    _q(db, "q-open", target="offload:/y", ts=since + 10, expires=now + 9 * DAY)
    f = feedback.owner_question_funnel(now=now + 2 * DAY, population="raised")
    assert (f["counted"], f["answered"], f["expired_default"], f["open"]) == (3, 1, 1, 1)
    assert f["resolved"] == 2 and f["answered_share"] == 0.5
    assert f["pass_ready"] is False
    assert f["by_producer"]["offload"]["expired_default"] == 1
    assert "pending: 2 of 10" in feedback.format_owner_question_funnel(f)


def test_a_measured_zero_share_is_zero_and_the_read_is_ready_at_ten(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    for i in range(feedback.OWNER_QUESTION_PASS_MIN):
        _q(db, f"q{i}", target="switch:X", ts=NOW - DAY, status="expired_default", expires=NOW - 1)
    f = feedback.owner_question_funnel(NOW - 2 * DAY, now=NOW, population="raised")
    assert f["answered_share"] == 0.0 and f["resolved"] == feedback.OWNER_QUESTION_PASS_MIN
    assert f["pass_ready"] is True
    assert "answered share 0.0%" in feedback.format_owner_question_funnel(f)


def test_the_listed_population_counts_questions_listed_since_whenever_they_were_raised(
    tmp_path, monkeypatch
):
    # 2026-12-16: the owner answered 4 listed questions, all raised before the fix, and the
    # raised-since population still read 0 of 10.
    db = _brain(tmp_path, monkeypatch)
    now = int(time.time())
    since = now - 60
    _q(db, "q-old", target="capability-improve:x", ts=now - 3 * DAY, expires=now + DAY)
    _q(db, "q-never", target="offload:/y", ts=now - 3 * DAY, expires=now + DAY)  # never listed
    _q(db, "q-new", target="switch:ORCH_A", ts=now - 30, expires=now + DAY)
    feedback.record_owner_question_events(["q-old", "q-new"], "surfaced", "s")
    feedback.answer_owner_question("q-old", "keep collecting")
    f = feedback.owner_question_funnel(since, now=now)
    assert f["population"] == "listed"
    assert (f["counted"], f["answered"], f["open"], f["resolved"]) == (2, 1, 1, 1)
    assert f["answered_share"] == 1.0
    raised = feedback.owner_question_funnel(since, now=now, population="raised")
    assert (raised["counted"], raised["answered"]) == (1, 0)
    text = feedback.format_owner_question_funnel(f)
    assert "1 answered of 1 resolved; listed since" in text
    with pytest.raises(ValueError):
        feedback.owner_question_funnel(since, now=now, population="asked")


def test_a_question_listed_only_before_since_is_not_counted(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    now = int(time.time())
    _q(db, "q-a", target="switch:ORCH_A", ts=now - DAY, expires=now + DAY)
    feedback.record_owner_question_events(["q-a"], "surfaced", "s")
    assert feedback.owner_question_funnel(now + 10, now=now + 20)["counted"] == 0


def test_producer_names_come_from_the_target():
    p = feedback.owner_question_producer
    assert p("switch:ORCH_A") == "switch"
    assert p("capability-improve:x@hook") == "capability-improve"
    assert p("offload:/tmp/x") == "offload"
    assert p("stranske/Ready#1") == "target"
    assert p(None, "stranske/Ready") == "repo"
    assert p("", None) == "fleet"


def test_the_printed_commands_keep_the_mirror_path_unresolved(tmp_path, monkeypatch):
    db = _brain(tmp_path, monkeypatch)
    _q(db, "q-a", target="switch:ORCH_A", expires=int(time.time()) + DAY)
    generation = tmp_path / "mirror.generation-1"
    generation.mkdir()
    (generation / "feedback.py").write_text("# stand-in\n")
    mirror = tmp_path / "mirror"
    mirror.symlink_to(generation)  # the deployed mirror is a symlink a later sync repoints
    monkeypatch.setattr(feedback, "__file__", str(mirror / "feedback.py"))
    out = feedback.owner_question_session_start(env=TOP_LEVEL, stream=io.StringIO(""))
    assert f"{mirror / 'feedback.py'} answer" in out
    assert "generation-1" not in out
