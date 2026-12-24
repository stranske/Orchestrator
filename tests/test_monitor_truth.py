"""Four monitors that reported something other than what happened (owner decisions, 2026-12-22).

1. The silence monitor read only heartbeats: it named adversarial-review silent for 44.8 days on a
   day with a recorded panel. A capability's own current run record now moves the row out of the
   findings, named; an unread record changes nothing.
2. The capacity policy's row read a relay log nothing has appended to since the relay retired. It now
   counts the opener's own agent choices.
3. An observer that ran and found nothing has no situation; it is not a broken chain.
4. The hosted route weights went unpublished for 17 days and nothing said so.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import subprocess

import pytest

import capabilities
import capability_firing_monitor as firing
import feedback
import instrument_findings
import route_weights_export
import value_chain_monitor as monitor

NOW = 1_800_000_000
DAY = 86400


@pytest.fixture(autouse=True)
def hermetic(tmp_path, monkeypatch):
    monkeypatch.setattr(firing, "STATE_DIR", tmp_path)
    monkeypatch.setattr(firing, "HISTORY", tmp_path / "firing-history.json")
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(
        subprocess, "Popen", lambda *a, **k: pytest.fail("this test must not spawn anything")
    )
    monkeypatch.delenv("ORCH_CAPABILITY_HEARTBEATS", raising=False)


def _review(tmp_path, cap_id, *, cadence, stamps, registry=()):
    row = capabilities._blank_capability(cap_id)
    row.update(
        status="wired",
        trigger_cadence=cadence,
        matcher={"kind": "transport", "name": "t"},
        event_history=[{"type": "invocation", "timestamp": t, "ref": "tick"} for t in stamps],
        last_invocation=max(stamps, default=0) or None,
    )
    ledger = tmp_path / "capabilities.json"
    capabilities.save({cap_id: row}, ledger)
    return firing.review(now=NOW, path=ledger, environ={}, registry=registry)


def _panel(tmp_path, at):
    import adversarial

    root = tmp_path / adversarial.PANEL_ARTIFACT_DIR
    root.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.fromtimestamp(at, dt.timezone.utc).isoformat()
    (root / f"p{at}.json").write_text(json.dumps({"recorded_at": stamp}))


# --- 1. the silence monitor ----------------------------------------------------------------------


def test_a_recorded_panel_answers_for_a_silent_heartbeat(tmp_path):
    quiet = {"cadence": "daily", "stamps": [NOW - 44 * DAY]}
    assert _review(tmp_path, "adversarial-review", **quiet)["overdue_count"] == 1  # no record
    _panel(tmp_path, NOW - 3600)
    rep = _review(tmp_path, "adversarial-review", **quiet)
    assert (rep["overdue_count"], rep["ran_unrecorded_count"]) == (0, 1)
    assert rep["ran_unrecorded"][0]["capability_id"] == "adversarial-review"
    text = firing.format_report(rep)
    assert "RAN WITHOUT A HEARTBEAT (1)" in text
    assert "adversarial-review" in text


def test_an_old_or_unreadable_record_leaves_the_finding(tmp_path):
    quiet = {"cadence": "daily", "stamps": [NOW - 44 * DAY]}
    _panel(tmp_path, NOW - 30 * DAY)
    old = _review(tmp_path, "adversarial-review", **quiet)
    assert (old["overdue_count"], old["ran_unrecorded_count"]) == (1, 0)
    import adversarial

    (tmp_path / adversarial.PANEL_ARTIFACT_DIR / "torn.json").write_text("{not json")
    torn = _review(tmp_path, "adversarial-review", **quiet)
    assert torn["overdue_count"] == 1
    assert torn["silence_evidence"]["adversarial-review"]["own_run"]["errors"]
    assert "its own run record: panel torn.json: unread" in firing.format_report(torn)
    # One torn file does not hide the readable panels beside it.
    _panel(tmp_path, NOW - 3600)
    beside = _review(tmp_path, "adversarial-review", **quiet)
    assert (beside["overdue_count"], beside["ran_unrecorded_count"]) == (0, 1)
    assert beside["ran_unrecorded"][0]["errors"]
    # And with nothing recorded at all the report says so in words.
    assert "ran without a heartbeat: none" in firing.format_report(torn)


def test_a_playbook_injection_is_read_from_the_brain(tmp_path):
    with sqlite3.connect(feedback.DB_PATH) as conn:
        conn.execute("CREATE TABLE runs (ts INTEGER, routing_metadata TEXT)")
        conn.executemany(
            "INSERT INTO runs VALUES (?, ?)",
            [
                (NOW - 5 * DAY, json.dumps({"repo_playbook": {"injected": True}})),
                (NOW - 60, json.dumps({"repo_playbook": {"injected": False}})),
                (NOW - 30, "not json"),
            ],
        )
    conn.close()
    assert firing._newest_playbook_injection(tmp_path, []) == NOW - 5 * DAY
    stale = firing.own_run("repo-playbook", tolerance_days=1.0, now=NOW, registry=())
    assert stale["current"] is False
    assert firing.own_run("repo-playbook", tolerance_days=7.0, now=NOW, registry=())["current"]


def _research_log(rows):
    with sqlite3.connect(feedback.DB_PATH) as conn:
        conn.execute("DROP TABLE IF EXISTS research_subject_events")
        conn.execute(
            "CREATE TABLE research_subject_events (ts INTEGER, decision TEXT, reason TEXT)"
        )
        conn.executemany("INSERT INTO research_subject_events VALUES (?, ?, ?)", rows)
    conn.close()


def test_no_eligible_issue_explains_a_research_silence_for_a_week_and_no_longer(tmp_path):
    launch = ("launched", "research_tick_launch")
    idle = ("rejected", "no_subject")
    newest = firing._newest_research_phase
    _research_log([(NOW - 60, *idle)])
    assert newest(tmp_path, []) is None  # never launched: nothing explains it
    _research_log([(NOW - 2 * DAY, *launch), (NOW - 60, *idle)])
    assert newest(tmp_path, []) == NOW - 60
    # Launches stopped, whether the ticks since were empty or planned a job that never launched.
    _research_log([(NOW - 9 * DAY, *launch), (NOW - 60, *idle)])
    assert newest(tmp_path, []) == NOW - 9 * DAY
    # A launch held for another reason is not an empty feed.
    _research_log([(NOW - 2 * DAY, *launch), (NOW - 60, "rejected", "launches held")])
    assert newest(tmp_path, []) == NOW - 2 * DAY


def test_a_declared_period_tighter_than_the_rows_own_gap_is_widened_and_capped(tmp_path):
    daily = [NOW - n * DAY - 20 * 3600 for n in range(6)]
    rep = _review(tmp_path, "review-outcomes", cadence="hourly", stamps=daily)
    assert rep["overdue_count"] == 0
    # The same rail stopped: named within the week the cap allows, however slow its own rhythm.
    stopped = [t - 8 * DAY for t in daily]
    late = _review(tmp_path, "review-outcomes", cadence="hourly", stamps=stopped)
    (row,) = late["overdue"]
    assert row["tolerance_source"] == "declared_widened_to_rhythm"
    assert row["tolerance_days"] <= firing.RHYTHM_FLOOR_DAYS


# --- 2. the capacity policy ----------------------------------------------------------------------


def _journal(tmp_path, items):
    path = tmp_path / "rounds.jsonl"
    stamp = dt.datetime.fromtimestamp(NOW - 60, dt.timezone.utc).isoformat()
    path.write_text(json.dumps({"ts": stamp, "items": items}) + "\n")
    return path


def test_the_capacity_policy_counts_the_openers_choices(tmp_path, monkeypatch):
    closed = dict(adjudicated_verdict="PASS", verifier_verdict="PASS", durability="durable")
    closed.update(merged=1, failure_class=None, run_id="closer-core:1")
    monkeypatch.setattr(monitor, "_issue_closures", lambda *a: {"o/r#1": closed})
    path = _journal(
        tmp_path,
        [
            {"target": "o/r#1", "action": "start", "agent": "codex"},
            {"target": "o/r#1", "action": "retry-start", "agent": "claude"},  # chosen again
            {"target": "o/r#2", "action": "no-capacity", "reason": "machine load"},
            {"target": "o/r#3", "action": "no-capacity"},
            {"target": "o/r#4", "action": "skip", "reason": "held"},  # no agent was chosen
            {"target": "o/r#5", "action": "start", "agent": "codex"},
        ],
    )
    got = monitor._capacity_policy_population(feedback.DB_PATH, NOW, path)
    chain = got["situation_chain"]
    assert (got["demand"], got["usable"]) == (5, 4)
    assert (chain["invocation_count"], chain["acted_on"]) == (5, 3)
    # One closed issue is one outcome, however many starts it took: the replaced start has none.
    split = [chain[k] for k in ("outcome", "outcome_success", "outcome_no_merge", "outcome_open")]
    assert split == [1, 1, 1, 1]


def test_an_unread_opener_journal_is_unmeasured_never_zero(tmp_path):
    got = monitor._capacity_policy_population(feedback.DB_PATH, NOW, tmp_path / "absent.jsonl")
    assert (got["demand"], got["usable"], got["situation_chain"]["acted_on"]) == (None, None, None)


# --- 3. an observer with nothing to report -------------------------------------------------------


def test_an_observer_that_ran_and_found_nothing_has_no_situation(tmp_path):
    artifact = tmp_path / monitor.OBSERVER_ARTIFACTS["capability-activation-audit"][0]
    run = {"capability-activation-audit": {"ts": NOW, "artifact_ts": NOW, "findings": 0}}
    instrument_findings._write_record({"findings": {}, "runs": run}, tmp_path)
    artifact.write_text(json.dumps({"generated_at": NOW, "total": 45}))
    got = monitor._observer_usable(NOW, tmp_path)["capability-activation-audit"]
    assert got["demand"] == 0
    assert "45 live rows judged" in got["demand_scope"]
    # A run over an empty ledger is still a run; an old artifact is not one.
    artifact.write_text(json.dumps({"generated_at": NOW, "total": 0}))
    empty = monitor._observer_usable(NOW, tmp_path)["capability-activation-audit"]
    assert (empty["demand"], empty["usable"]) == (0, 0)
    artifact.write_text(
        json.dumps({"generated_at": NOW - (monitor.WINDOW_DAYS + 1) * DAY, "total": 45})
    )
    assert "demand" not in monitor._observer_usable(NOW, tmp_path)["capability-activation-audit"]


# --- 4. the publication's age --------------------------------------------------------------------


def _commit(day):
    return {"commit": {"committer": {"date": f"{day}T14:00:00Z"}}}


def _at(day):
    return int(dt.datetime.fromisoformat(f"{day}T14:00:00+00:00").timestamp())


def test_the_autumn_outage_is_named_a_week_before_the_consumer_ignores_the_weights():
    commits = [_commit(d) for d in ("2026-10-23", "2026-10-24", "2026-11-10", "2026-11-11")]
    gap = route_weights_export.publication_gap
    days = [dt.date(2026, 10, 25) + dt.timedelta(n) for n in range(18)]
    stale = [str(d) for d in days if gap(commits, now=_at(str(d)))["stale"]]
    assert stale[0] == "2026-10-31"  # gap 7; the consumer stops reading at 14, on 2026-11-07
    assert stale[-1] == "2026-11-09"
    assert gap(commits, now=_at("2026-11-10") - 60)["gap_days"] == pytest.approx(17, abs=0.01)


def test_no_publication_read_is_unmeasured_and_files_nothing(tmp_path):
    unread = route_weights_export.publication_gap([], now=NOW)
    assert (unread["gap_days"], unread["stale"]) == (None, None)
    name = instrument_findings.ARTIFACTS[instrument_findings.PUBLICATION]
    (tmp_path / name).write_text(json.dumps(unread))
    read = instrument_findings.read_findings(instrument_findings.PUBLICATION, state_dir=tmp_path)
    assert "not measured" in read["skipped"]
    old = {**unread, "gap_days": 8.0, "stale": True}
    assert [f["kind"] for f in instrument_findings.publication_findings(old)] == [
        "publication_stale"
    ]
    assert instrument_findings.publication_findings({**old, "stale": False}) == []


def test_an_empty_successful_publication_read_is_stale_never_unmeasured():
    gap = route_weights_export.publication_gap([], now=NOW, read_days=90)
    assert (gap["stale"], gap["gap_days"], gap["gap_is_minimum"]) == (True, 90, True)
    undated = route_weights_export.publication_gap([{"sha": "a"}], now=NOW, read_days=90)
    assert (undated["stale"], undated["gap_is_minimum"]) == (None, False)


def test_the_publication_age_is_judged_unrounded():
    commits = [_commit("2026-12-01")]
    due = _at("2026-12-01") + route_weights_export.PUBLICATION_WARN_DAYS * 86400
    assert route_weights_export.publication_gap(commits, now=due - 300)["stale"] is False
    assert route_weights_export.publication_gap(commits, now=due)["stale"] is True


@pytest.mark.parametrize("date", ["not a date", 20261222])
def test_a_commit_with_an_unusable_date_exits_1_with_one_line(monkeypatch, capsys, date):
    commit = {"sha": "a", "commit": {"committer": {"date": date}}}
    monkeypatch.setattr(route_weights_export, "_fetch_publish_commits", lambda _endpoint: [commit])
    monkeypatch.setattr("sys.argv", ["route_weights_export.py", "--publication-gap"])
    assert route_weights_export.main() == 1
    out = capsys.readouterr()
    assert out.out == "" and len(out.err.splitlines()) == 1


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(1, "gh"),
        subprocess.TimeoutExpired("gh", 60),
        ValueError("unmeasured commit history"),
    ],
)
def test_a_failed_publication_read_exits_1_with_one_line(monkeypatch, capsys, error):
    def fail(_endpoint):
        raise error

    monkeypatch.setattr(route_weights_export, "_fetch_publish_commits", fail)
    monkeypatch.setattr("sys.argv", ["route_weights_export.py", "--publication-gap"])
    assert route_weights_export.main() == 1
    out = capsys.readouterr()
    assert out.out == "" and out.err.startswith("publication gap unread: ")
    assert len(out.err.splitlines()) == 1


def test_a_rhythm_that_cannot_be_read_is_named_on_the_row(monkeypatch, tmp_path):
    import capabilities
    import capability_firing_monitor as firing

    def torn(_cap):
        raise ValueError("torn history")

    monkeypatch.setattr(firing, "observed_rhythm", torn)
    ledger = tmp_path / "capabilities.json"
    capabilities.register("offload", {"status": "shadow"}, ledger)
    rep = firing.review(now=NOW, path=ledger)
    row = next(r for r in rep["rows"] if r["capability_id"] == "offload")
    assert row["rhythm_error"] == "ValueError: torn history"
