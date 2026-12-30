"""Concurrent cold opens of a new Brain serialize schema migration under BEGIN IMMEDIATE."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Any

import execution_profiles
import feedback


def test_two_opens_of_a_new_file_add_each_column_once(tmp_path: Path, monkeypatch: Any) -> None:
    db_path = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db_path)
    monkeypatch.setattr(feedback, "_SCHEMA_ENSURED", set())

    real_connect = sqlite3.connect
    first_at_alter = threading.Event()
    second_entered = threading.Event()
    second_progressed = threading.Event()
    conn_lock = threading.Lock()
    conn_index = 0
    saw_table_info_before_pause = False
    paused_once = False
    second_raced_ahead = False
    alter_counts: dict[int, int] = {1: 0, 2: 0}

    def hooked_connect(database: Any, *args: Any, **kwargs: Any) -> sqlite3.Connection:
        nonlocal conn_index
        if Path(str(database)) != db_path:
            return real_connect(database, *args, **kwargs)
        with conn_lock:
            conn_index += 1
            cid = conn_index
        base_factory = kwargs.get("factory") or sqlite3.Connection

        class TracedConnection(base_factory):  # type: ignore[valid-type, misc]
            def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
                if cid == 2:
                    second_entered.set()
                return super().executescript(sql_script)

            def execute(self, sql: str, parameters: Any = (), /) -> sqlite3.Cursor:
                nonlocal paused_once, saw_table_info_before_pause, second_raced_ahead
                if cid == 2:
                    second_entered.set()
                sql_upper = str(sql).lstrip().upper()
                if cid == 1 and not paused_once and sql_upper.startswith("PRAGMA TABLE_INFO("):
                    saw_table_info_before_pause = True
                is_alter = sql_upper.startswith("ALTER TABLE")
                if cid == 1 and is_alter and not paused_once:
                    paused_once = True
                    first_at_alter.set()
                    assert second_entered.wait(
                        timeout=5.0
                    ), "second connection never attempted to open the Brain"
                    # Give an unlocked second open enough time to run its ALTER TABLE and wake us
                    # immediately, while staying well under the 5s busy timeout of a locked open.
                    second_raced_ahead = second_progressed.wait(timeout=0.3)
                result = super().execute(sql, parameters)
                if is_alter:
                    alter_counts[cid] = alter_counts.get(cid, 0) + 1
                    if cid == 2:
                        second_progressed.set()
                return result

        kwargs["factory"] = TracedConnection
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(feedback.sqlite3, "connect", hooked_connect)

    errors: list[tuple[int, BaseException]] = []

    def open_first() -> None:
        try:
            with feedback._conn(timeout=5.0):
                pass
        except BaseException as exc:
            errors.append((1, exc))

    def open_second() -> None:
        try:
            assert first_at_alter.wait(
                timeout=5.0
            ), "first connection never paused before its first ALTER TABLE"
            with feedback._conn(timeout=5.0):
                pass
        except BaseException as exc:
            errors.append((2, exc))
        finally:
            second_progressed.set()

    t1 = threading.Thread(target=open_first)
    t2 = threading.Thread(target=open_second)
    t1.start()
    t2.start()
    t1.join(timeout=15.0)
    t2.join(timeout=15.0)

    assert not t1.is_alive(), "first open did not finish"
    assert not t2.is_alive(), "second open did not finish"
    if errors:
        raise errors[0][1]

    assert saw_table_info_before_pause, "expected PRAGMA table_info before first ALTER TABLE"
    assert paused_once, "expected first open to pause before its first ALTER TABLE"
    assert not second_raced_ahead, "second open progressed before first open committed"
    assert alter_counts[1] > 0
    assert alter_counts[2] == 0

    with closing(real_connect(str(db_path))) as verify_conn:
        for table in (
            "outcomes",
            "runs",
            "review_rounds",
            "execution_attempts",
            "completion_events",
            "influence_edges",
            "owner_questions",
            "owner_question_events",
            "route_weights_v2",
        ):
            cols = [row[1] for row in verify_conn.execute(f"PRAGMA table_info({table})").fetchall()]
            assert cols, f"table {table} missing after concurrent cold opens"
            assert len(cols) == len(set(cols)), f"duplicate columns in {table}: {cols}"
        outcome_cols = [
            row[1] for row in verify_conn.execute("PRAGMA table_info(outcomes)").fetchall()
        ]
        assert outcome_cols.count("failure_class") == 1
        assert outcome_cols.count("failure_class_origin") == 1
        assert feedback._read_user_version(verify_conn) == feedback.BRAIN_SCHEMA_VERSION


def test_begin_immediate_stays_open_through_profile_schema_until_commit(
    tmp_path: Path, monkeypatch: Any
) -> None:
    db_path = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db_path)
    monkeypatch.setattr(feedback, "_SCHEMA_ENSURED", set())

    observed: list[tuple[str, bool]] = []
    real_migrate = feedback._migrate_schema
    real_ensure = execution_profiles.ensure_schema

    def traced_migrate(conn: sqlite3.Connection) -> None:
        observed.append(("before_migrate", conn.in_transaction))
        real_migrate(conn)
        observed.append(("after_migrate", conn.in_transaction))

    def traced_ensure(conn: sqlite3.Connection, *, now: int | None = None) -> None:
        observed.append(("before_ensure", conn.in_transaction))
        real_ensure(conn, now=now)
        observed.append(("after_ensure", conn.in_transaction))

    monkeypatch.setattr(feedback, "_migrate_schema", traced_migrate)
    monkeypatch.setattr(execution_profiles, "ensure_schema", traced_ensure)

    with feedback._conn() as conn:
        observed.append(("after_open", conn.in_transaction))

    assert observed == [
        ("before_migrate", True),
        ("after_migrate", True),
        ("before_ensure", True),
        ("after_ensure", True),
        ("after_open", False),
    ]
