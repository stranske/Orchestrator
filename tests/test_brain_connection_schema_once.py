"""Brain schema DDL and migrations run once per process when the stored version matches code."""

from __future__ import annotations

import sqlite3

import pytest

import execution_profiles
import feedback


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_SCHEMA_ENSURED", set())
    return tmp_path / "brain.db"


def test_second_open_does_not_run_the_schema_script(brain, monkeypatch):
    ensure_calls: list[int] = []
    real = execution_profiles.ensure_schema

    def counting_ensure(conn: sqlite3.Connection, **kwargs) -> None:
        ensure_calls.append(1)
        real(conn, **kwargs)

    monkeypatch.setattr(execution_profiles, "ensure_schema", counting_ensure)

    with feedback._conn():
        pass
    with feedback._conn():
        pass

    assert len(ensure_calls) == 1
    with sqlite3.connect(brain) as conn:
        assert feedback._read_user_version(conn) == feedback.BRAIN_SCHEMA_VERSION


def test_older_version_is_migrated_on_open(brain, monkeypatch):
    ensure_calls: list[int] = []
    real = execution_profiles.ensure_schema

    def counting_ensure(conn: sqlite3.Connection, **kwargs) -> None:
        ensure_calls.append(1)
        real(conn, **kwargs)

    monkeypatch.setattr(execution_profiles, "ensure_schema", counting_ensure)

    with feedback._conn():
        pass
    with sqlite3.connect(brain) as conn:
        conn.execute("PRAGMA user_version = 0")
        conn.commit()

    with feedback._conn():
        pass

    assert len(ensure_calls) == 2
    with sqlite3.connect(brain) as conn:
        assert feedback._read_user_version(conn) == feedback.BRAIN_SCHEMA_VERSION
