"""Brain schema DDL and migrations run once per process when the stored version matches code."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

import feedback


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_SCHEMA_ENSURED", set())
    return tmp_path / "brain.db"


@pytest.mark.parametrize(
    ("stored_version", "expected_migrations"),
    [(feedback.BRAIN_SCHEMA_VERSION, 1), (0, 2)],
    ids=["current", "older"],
)
def test_second_open_does_not_run_the_schema_script(
    brain, monkeypatch, stored_version, expected_migrations
):
    migrate_calls: list[int] = []
    real = feedback._migrate_schema

    def counting_migrate(conn: sqlite3.Connection) -> None:
        migrate_calls.append(1)
        real(conn)

    monkeypatch.setattr(feedback, "_migrate_schema", counting_migrate)

    with feedback._conn():
        pass
    with closing(sqlite3.connect(brain)) as conn:
        assert feedback._read_user_version(conn) == feedback.BRAIN_SCHEMA_VERSION
        conn.execute(f"PRAGMA user_version = {stored_version}")
    with feedback._conn():
        pass

    assert len(migrate_calls) == expected_migrations


def test_older_version_is_migrated_on_open(brain):
    with feedback._conn():
        pass
    with closing(sqlite3.connect(brain)) as conn:
        conn.execute("ALTER TABLE review_rounds DROP COLUMN head_sha")
        conn.execute("PRAGMA user_version = 0")

    with feedback._conn():
        pass

    with closing(sqlite3.connect(brain)) as conn:
        assert conn.execute("SELECT head_sha FROM review_rounds").fetchall() == []
        assert feedback._read_user_version(conn) == feedback.BRAIN_SCHEMA_VERSION


def test_failed_profile_migration_does_not_advance_schema_version(brain, monkeypatch):
    with feedback._conn():
        pass
    with closing(sqlite3.connect(brain)) as conn:
        conn.execute("PRAGMA user_version = 0")

    def fail_profile_migration(conn: sqlite3.Connection) -> None:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)
        raise sqlite3.OperationalError("profile schema migration failed")

    with monkeypatch.context() as patch:
        patch.setattr(feedback.execution_profiles, "ensure_schema", fail_profile_migration)
        with pytest.raises(sqlite3.OperationalError, match="profile schema migration failed"):
            with feedback._conn():
                pytest.fail("opened the Brain after its profile migration failed")

    with closing(sqlite3.connect(brain)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (0,)

    with feedback._conn() as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (feedback.BRAIN_SCHEMA_VERSION,)


def test_cached_connection_can_open_while_the_version_read_is_locked(brain, monkeypatch):
    monkeypatch.setattr(feedback, "SCHEMA_RETRY_BUSY_MS", 0)
    with feedback._conn():
        pass

    with closing(sqlite3.connect(brain, timeout=0)) as writer:
        writer.execute("BEGIN EXCLUSIVE")
        with feedback._conn(timeout=0.01) as reader:
            writer.rollback()
            assert reader.execute("PRAGMA busy_timeout").fetchone() == (10,)
            assert reader.execute("SELECT COUNT(*) FROM outcomes").fetchone() == (0,)
