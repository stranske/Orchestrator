"""`feedback._conn()` connections close at the end of their `with` block and take no write lock.

THE DEFECT (2026-12-10..12). sqlite3's statement cache is an lru_cache wrapping its connection, so
every connection is in a reference cycle and one that is never closed keeps its file handle until
a full GC pass. `with _conn() as c:` (222 call sites) only commits. The durability sweep opened one
per pending row: 135 open Brain handles 2.5 minutes into a run, and under the launchd tick's
256-file limit every run from 2026-12-10 died with "Too many open files". Separately, `_conn()` ran
the schema DDL on every connection, a write, so the sweep's per-row READ died on "database is
locked" whenever another process held the write lock.
"""

from __future__ import annotations

import gc
import os
import resource
import sqlite3

import pytest

import execution_profiles
import feedback


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    return tmp_path / "brain.db"


def test_a_with_block_closes_its_connection(brain):
    with feedback._conn() as c:
        assert c.execute("SELECT 1").fetchone() == (1,)
    with pytest.raises(sqlite3.ProgrammingError):
        c.execute("SELECT 1")


def test_many_with_blocks_fit_under_a_small_open_file_limit(brain):
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    gc.disable()  # the cycle collector is what used to free them, late
    already_open = len(os.listdir("/dev/fd"))  # a CI worker starts with more than a shell
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(already_open + 48, hard), hard))
    try:
        for _ in range(300):
            with feedback._conn() as c:
                c.execute("SELECT COUNT(*) FROM outcomes").fetchone()
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        gc.enable()


def test_the_schema_step_runs_once_when_the_stored_version_matches(brain, monkeypatch):
    """After the Brain is at BRAIN_SCHEMA_VERSION, later opens in this process skip schema DDL."""
    monkeypatch.setattr(feedback, "_SCHEMA_ENSURED", set())
    calls: list[int] = []
    real = execution_profiles.ensure_schema
    monkeypatch.setattr(
        execution_profiles, "ensure_schema", lambda conn: (calls.append(1), real(conn))[1]
    )
    for _ in range(3):
        with feedback._conn():
            pass
    assert len(calls) == 1


def test_a_first_open_under_a_write_lock_still_fails(brain):
    sqlite3.connect(str(brain)).close()  # the file exists, its schema was never ensured here
    writer = sqlite3.connect(str(brain), timeout=0)
    try:
        writer.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            feedback._conn(timeout=0.2)
    finally:
        writer.rollback()
        writer.close()


def test_a_first_open_of_a_brain_set_up_elsewhere_reads_under_a_write_lock(brain, monkeypatch):
    """The sweep's first read died here on 2026-12-13 while the tick held a write."""
    with feedback._conn():  # another process set the file up
        pass
    monkeypatch.setattr(feedback, "_SCHEMA_ENSURED", set())  # this process has not
    writer = sqlite3.connect(str(brain), timeout=0)
    try:
        writer.execute("BEGIN IMMEDIATE")
        with feedback._conn(timeout=0.2) as c:
            assert c.execute("SELECT COUNT(*) FROM outcomes").fetchone() == (0,)
    finally:
        writer.rollback()
        writer.close()


def test_a_read_succeeds_while_another_process_holds_the_write_lock(brain):
    with feedback._conn() as c:  # create and ensure the schema first
        pass
    writer = sqlite3.connect(str(brain), timeout=0)
    try:
        writer.execute("BEGIN IMMEDIATE")  # RESERVED: readers may proceed, writers may not
        with feedback._conn(timeout=0.2) as c:
            assert c.execute("SELECT COUNT(*) FROM outcomes").fetchone() == (0,)
    finally:
        writer.rollback()
        writer.close()
