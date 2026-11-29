"""Cursor's capacity state from its dashboard-API usage poll (owner, 2026-11-29)."""

from __future__ import annotations

import json
import time

import pytest

import capacity
import pacing
import pacing_usage

NOW = 1_796_000_000
CYCLE_END = NOW + 14 * 86400


@pytest.fixture
def poll_dir(tmp_path, monkeypatch):
    d = tmp_path / "usage-poll"
    d.mkdir()
    monkeypatch.setattr(pacing_usage, "POLL_DIR", d)
    return d


def write(d, **over):
    row = {
        "ts": NOW - 60,
        "source": "cursor:DashboardService/GetCurrentPeriodUsage",
        "cycle_start": NOW - 16 * 86400,
        "cycle_end": CYCLE_END,
        "auto_used_percent": 19.0,
        "api_used_percent": 0.0,
        "total_used_percent": 17.0,
        "plan": "Pro+",
    }
    row.update(over)
    (d / "cursor-usage.json").write_text(json.dumps(row))


@pytest.mark.parametrize(
    ("auto", "api", "state", "words"),
    [
        (19.0, 0.0, capacity.OK, "cursor /usage poll: auto 19%, api 0%, resets"),
        (85.0, 0.0, capacity.WARN, "near cursor quota: auto 85%"),
        (100.0, 40.0, capacity.WARN, "near cursor quota: auto 100%, api 40%"),
        (100.0, 100.0, capacity.SHED, "exhausted: auto 100%, api 100%"),
    ],
)
def test_the_poll_decides_cursors_state(poll_dir, auto, api, state, words):
    write(poll_dir, auto_used_percent=auto, api_used_percent=api)
    got = capacity.cursor_polled_state(NOW)
    assert got[0] == state and words in got[1], got
    assert time.strftime("%Y-%m-%d", time.gmtime(CYCLE_END)) in got[1]
    assert got[2]["cycle_end"] == CYCLE_END


@pytest.mark.parametrize(
    "over",
    [
        {"ts": NOW - pacing.STALE_AFTER_SECONDS - 1},  # stale poll
        {"cycle_end": NOW - 1},  # the cycle already reset: old numbers
        {"auto_used_percent": None},  # malformed
        {"ts": NOW + 60},  # from the future
    ],
)
def test_a_stale_old_or_broken_poll_is_ignored(poll_dir, over):
    write(poll_dir, **over)
    assert capacity.cursor_polled_state(NOW) is None


def test_no_poll_keeps_the_old_ok_until_429(poll_dir, monkeypatch):
    monkeypatch.setattr(capacity.time, "time", lambda: NOW)
    state, reason, _ = capacity.compute("cursor", capacity.AGENTS["cursor"], None)
    assert state == capacity.OK and "METERED" in reason and "poll missing or stale" in reason


def test_compute_uses_a_fresh_poll(poll_dir, monkeypatch):
    monkeypatch.setattr(capacity.time, "time", lambda: NOW)
    write(poll_dir, auto_used_percent=90.0)
    state, reason, meta = capacity.compute("cursor", capacity.AGENTS["cursor"], None)
    assert state == capacity.WARN and "auto 90%" in reason and meta["policy"] == "cursor-polled"
