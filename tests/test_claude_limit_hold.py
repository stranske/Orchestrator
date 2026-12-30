"""claude's own limit refusal holds the seat until the reset the refusal states.

Until 2026-12-11 `rate_incidents.classify_provider_failure` matched only codex's "You've hit your
usage limit", so claude's "You've hit your weekly limit · resets ... (America/Chicago)" classified as
unknown: no incident, no capacity-shed marker, and the router kept sending claude work that failed in
seconds. 88 of 680 claude offload logs from 2026-09-12 to 2026-12-11 were that refusal, and the
incident ledger holds no claude row after 2026-11-09. The four wordings below are every variant
those logs contain.
"""

import json
import subprocess
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import capacity
import dispatcher
import rate_incidents

NOW = int(datetime(2026, 12, 11, 23, 0, tzinfo=timezone.utc).timestamp())  # 17:00 in Chicago


def _utc(*args) -> int:
    return int(datetime(*args, tzinfo=timezone.utc).timestamp())


# Every refusal wording in the production claude offload logs, with the reset it states.
PRODUCTION_REFUSALS = [
    (
        "You've hit your weekly limit · resets Dec 12 at 11pm (America/Chicago)",
        _utc(2026, 12, 13, 5, 0),
    ),
    (
        "You've hit your weekly limit · resets Nov 14 at 11pm (America/Chicago)",
        None,  # Nov 14 has passed by NOW: an old line read again, never a reset next year (#2281)
    ),
    ("You've hit your weekly limit · resets 12am (America/Chicago)", _utc(2026, 12, 12, 6, 0)),
    ("You've hit your session limit · resets 1am (America/Chicago)", _utc(2026, 12, 12, 7, 0)),
]


@pytest.mark.parametrize("line,reset", PRODUCTION_REFUSALS)
def test_every_production_wording_is_an_authoritative_quota_refusal(line, reset):
    assert rate_incidents.classify_provider_failure(line) == ("quota", "quota_exhausted", "high")


@pytest.mark.parametrize("line,reset", PRODUCTION_REFUSALS)
def test_claude_reset_is_the_stated_clock_in_the_stated_zone(line, reset):
    assert rate_incidents.provider_reset_at("claude", ["", line], now=NOW) == reset


def test_codex_usage_wording_is_unchanged():
    refusal = "You've hit your usage limit. Try again at Jan 5th, 2099 3:11 AM."
    assert rate_incidents.classify_provider_failure(refusal) == ("quota", "quota_exhausted", "high")


@pytest.mark.parametrize(
    "line",
    [
        "I read the provider docs: quota resets Dec 12 at 11pm (America/Chicago)",  # not a refusal
        "You've hit your weekly limit · resets Dec 12 at 11pm",  # no zone: the clock is ambiguous
        "You've hit your weekly limit · resets Dec 12 at 11pm (Mars/Olympus)",  # unknown zone
        "You've hit your weekly limit",  # no reset stated
    ],
)
def test_no_reset_without_an_authoritative_line_and_a_named_zone(line):
    assert rate_incidents.provider_reset_at("claude", [line], now=NOW) is None


def test_a_claude_reset_line_is_never_read_for_another_agent():
    line = PRODUCTION_REFUSALS[0][0]
    assert rate_incidents.provider_reset_at("cursor", [line], now=NOW) is None


def test_a_bare_refusal_counts_even_on_exit_zero_but_a_quoting_summary_does_not():
    bare = PRODUCTION_REFUSALS[0][0] + "\n"
    assert rate_incidents.is_bare_limit_refusal(bare)
    assert rate_incidents.stdout_carries_capacity_evidence(bare)
    summary = "Done. The fixture now contains: You've hit your weekly limit"
    assert not rate_incidents.is_bare_limit_refusal(summary)
    assert not rate_incidents.stdout_carries_capacity_evidence(summary)
    assert not rate_incidents.is_bare_limit_refusal("")


@pytest.fixture
def incident_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(rate_incidents, "HANDOFF", tmp_path)
    monkeypatch.setattr(rate_incidents, "INCIDENT_FILE", tmp_path / "rate-limit-incidents.ndjson")
    monkeypatch.setattr(rate_incidents, "LOCK_FILE", tmp_path / "rate-limit-incidents.ndjson.lock")
    monkeypatch.setattr(rate_incidents, "SHED_DIR", tmp_path / "capacity-shed")
    monkeypatch.setattr(capacity, "SHED_DIR", tmp_path / "capacity-shed")
    return tmp_path


def test_a_refused_claude_offload_holds_claude_until_the_stated_reset(incident_paths, monkeypatch):
    """The whole chain on the offload path: refusal -> incident -> marker -> the hold the router
    and every by-name offload read (`dispatcher.shed_hold`)."""
    # The reset is generated from the real clock, three days out at 11pm Chicago, so it always
    # lies beyond the default cooldown and is the expiry max(cooldown, reset) must keep. A fixed
    # date drifts: on its own day it falls inside the cooldown, and after it, a year away.
    frozen_now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: frozen_now)
    zone = ZoneInfo("America/Chicago")
    day = datetime.fromtimestamp(frozen_now, zone).date() + timedelta(days=3)
    expected_reset = int(datetime(day.year, day.month, day.day, 23, tzinfo=zone).timestamp())
    month = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()[day.month - 1]
    line = f"You've hit your weekly limit · resets {month} {day.day} at 11pm (America/Chicago)"
    monkeypatch.delenv("ORCH_PROVIDER_COOLDOWN_S", raising=False)
    assert expected_reset > frozen_now + rate_incidents.DEFAULT_COOLDOWN_S
    monkeypatch.setattr(dispatcher, "DISPATCH_LOG_DIR", incident_paths / "logs")
    monkeypatch.setattr(dispatcher, "_capability_heartbeat", lambda *args, **kwargs: None)
    monkeypatch.setattr(dispatcher, "_default_offload_timeout", lambda *args, **kwargs: 1)
    monkeypatch.setattr(dispatcher, "_offload_prompt", lambda prompt, *args: prompt)
    monkeypatch.setattr(dispatcher, "_select_offload_profile", lambda *args: None)
    monkeypatch.setattr(
        dispatcher.adapters, "can_report_cli_identity", lambda *args: (False, "test")
    )
    monkeypatch.setattr(dispatcher.adapters, "build_command", lambda *args, **kwargs: ["agent"])
    monkeypatch.setattr(dispatcher.adapters, "model_identity", lambda *args, **kwargs: "test-model")
    monkeypatch.setattr(dispatcher.adapters, "record_ledger", lambda *args, **kwargs: None)
    monkeypatch.setattr(dispatcher.feedback, "record_run", lambda *args, **kwargs: None)
    monkeypatch.setattr(dispatcher.feedback, "record_cost", lambda *args, **kwargs: None)
    monkeypatch.setattr(dispatcher, "_agent_log_tail_from_argv", lambda *args, **kwargs: "")
    monkeypatch.setattr(
        dispatcher.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(["agent"], 1, line + "\n", ""),
    )
    monkeypatch.setenv("ORCH_OFFLOAD_NETWORK_RETRIES", "0")
    assert dispatcher.shed_hold("claude") is None

    result = dispatcher.offload("claude", "test", cwd=str(incident_paths))

    assert result["rate_incident_evidence"]["is_authoritative"] is True
    row = json.loads(rate_incidents.INCIDENT_FILE.read_text())
    assert (row["agent"], row["category"]) == ("claude", "quota")
    assert rate_incidents.parse_claude_reset_at(line, now=frozen_now) == expected_reset
    assert row["reset_at"] == expected_reset
    assert row["expires_at"] == expected_reset
    marker = json.loads((incident_paths / "capacity-shed" / "claude").read_text())
    assert marker["expires_at"] == expected_reset
    hold = dispatcher.shed_hold("claude")
    assert hold is not None and "claude is held by quota" in hold
