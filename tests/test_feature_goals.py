"""Goal ledger acceptance gates; all state and GitHub effects are fixture-owned."""

import json
import shutil
import sqlite3
import time
from dataclasses import asdict, replace
from datetime import datetime, timezone

import pytest

import feature_goals as fg
import pacing

NOW = 1_800_000_000
GOAL = fg.FEATURES[0]
pytestmark = pytest.mark.feature_goals_real


def observation(value, when, goal=GOAL):
    return {
        "feature": goal.feature,
        "goal_id": goal.goal_id,
        "as_of": when,
        "measurement": asdict(
            fg.Measurement(value, "recorded fixture", when, "scored judge query")
        ),
    }


def section(value, days=0, goal=GOAL):
    return fg.drift(
        [observation(value, NOW - days * fg.DAY, goal), observation(value, NOW, goal)],
        NOW,
        goals=[goal],
    )


def test_unmeasured_and_measured_zero_are_distinct():
    missing = section(None)
    zero = section(0.0)
    assert missing["goals"][0]["state"] == "unmeasured"
    assert zero["goals"][0]["state"] == "measured_zero"
    assert "unmeasured — would need scored judge query" in "\n".join(fg.format_lines(missing))
    assert "measured zero" in "\n".join(fg.format_lines(zero))
    assert "measured zero" not in "\n".join(fg.format_lines(missing))


def test_drained_ledger_prints_zero_drifting(monkeypatch):
    import switch_review

    drained = fg.drift(
        [observation(1.0, NOW, g) for g in fg.FEATURES if g.direction == "increase"]
        + [observation(0.0, NOW, g) for g in fg.FEATURES if g.direction != "increase"],
        NOW,
    )
    assert drained["drifting"] == 0
    assert drained["features"] == 6
    assert all(row["state"] == "ok" for row in drained["goals"])
    rendered = "\n".join(fg.format_lines(drained))
    assert "feature goals: 6 features, 0 drifting" in rendered
    assert len(drained["goals"]) == len(fg.FEATURES)
    # Actual weekly formatter, including the drained state, immediately after value chain.
    monkeypatch.setattr(switch_review, "profile_trial_summary_line", lambda: "")
    import triage_shadow

    monkeypatch.setattr(triage_shadow, "summary_line", lambda: "")
    report = {
        "as_of": NOW,
        "review_days": 7,
        "held_off": [],
        "on_but_idle": [],
        "unconditioned": [],
        "raise_count": 0,
        "feature_goals": drained,
    }
    text = switch_review.format_report(report)
    assert "## Feature goals" in text
    assert "6 features, 0 drifting" in text


def test_check_exits_3_after_14_days_silence_and_0_before(monkeypatch, capsys):
    for days, code in [(13, 0), (14, 3)]:
        monkeypatch.setattr(fg, "report", lambda: section(None, days))
        assert fg.main(["--check"]) == code
        assert f"Drift horizon: {fg.GOAL_SILENCE_DAYS} days" in capsys.readouterr().out
    monkeypatch.setattr(fg, "GOAL_SILENCE_DAYS", 13)
    monkeypatch.setattr(fg, "report", lambda: section(None, 13))
    assert fg.main(["--check"]) == 3
    assert "Drift horizon: 13 days" in capsys.readouterr().out


class RecordedGh:
    """REST pages and mutation fields, retaining state across daily invocations."""

    def __init__(self):
        self.issues = []
        self.calls = []
        self.labels = {"goal-drift", "priority:high"}

    def __call__(self, args):
        self.calls.append(args)
        assert args[0] == "api" and "graphql" not in args
        if args[1].startswith(f"repos/{fg.REPO}/issues?"):
            assert args == [
                "api",
                f"repos/{fg.REPO}/issues?labels=goal-drift&state=all&per_page=100",
                "--paginate",
                "--slurp",
            ]
            return json.dumps([self.issues[:1], self.issues[1:]])
        if args[1].startswith(f"repos/{fg.REPO}/labels/"):
            if args[1].rsplit("/", 1)[1] not in self.labels:
                raise RuntimeError("HTTP 404")
            return "{}"
        assert args[1] == "-X"
        method, endpoint = args[2:4]
        fields = args[4:]
        values = [fields[i + 1] for i in range(0, len(fields), 2)]

        def field(name):
            return next(v.split("=", 1)[1] for v in values if v.startswith(name + "="))

        if method == "POST" and endpoint.endswith("/labels"):
            self.labels.add(field("name"))
        elif method == "POST":
            assert endpoint == f"repos/{fg.REPO}/issues"
            assert field("title") == (
                "[goal-drift] experiments: multi-source feedback on sizable features — measured_zero for 14 days"
            )
            assert [v for v in values if v.startswith("labels[]=")] == [
                "labels[]=goal-drift",
                "labels[]=priority:high",
            ]
            assert "<!-- goal-drift:experiments:G1 -->" in field("body")
            self.issues.append(
                {
                    "number": 701,
                    "state": "open",
                    "body": field("body"),
                    "labels": [{"name": "goal-drift"}, {"name": "priority:high"}],
                }
            )
        else:
            assert method == "PATCH"
            issue = next(i for i in self.issues if endpoint.endswith("/" + str(i["number"])))
            issue["state"] = field("state")
            if "state=open" in values:
                issue["body"] = field("body")
                issue["labels"] = [
                    {"name": v.split("=", 1)[1]} for v in values if v.startswith("labels[]=")
                ]
        return "{}"


def test_drift_issue_is_idempotent_and_closes_on_recovery():
    gh = RecordedGh()
    bad = section(0.0, 14)
    assert fg.reconcile_issues(bad, gh=gh)["changes"] == ["created"]
    assert "<!-- goal-drift:experiments:G1 -->" in gh.issues[0]["body"]
    gh.issues[0]["labels"].append({"name": "owner:triage"})
    assert fg.reconcile_issues(bad, gh=gh)["changes"] == ["updated"]
    assert {label["name"] for label in gh.issues[0]["labels"]} == {
        "goal-drift",
        "priority:high",
        "owner:triage",
    }
    assert len(gh.issues) == 1
    assert fg.reconcile_issues(section(None), gh=gh)["changes"] == []
    assert gh.issues[0]["state"] == "open", "unknown cannot close a drift issue"
    assert fg.reconcile_issues(section(1.0), gh=gh)["changes"] == ["closed"]
    assert gh.issues[0]["state"] == "closed"
    fg.reconcile_issues(bad, gh=gh)
    assert len(gh.issues) == 1
    assert gh.issues[0]["state"] == "open"
    assert (
        sum(call[:4] == ["api", "-X", "POST", f"repos/{fg.REPO}/issues"] for call in gh.calls) == 1
    )


def test_feature_groups_multiple_drifting_goals_into_one_issue():
    gh = RecordedGh()
    goals = fg.FEATURES[:3]
    history = [observation(0.0, when, g) for g in goals for when in [NOW - 14 * fg.DAY, NOW]]
    rep = fg.drift(history, NOW, goals=goals)
    assert rep["drifting"] == 1
    fg.reconcile_issues(rep, gh=gh)
    assert len(gh.issues) == 1
    assert all(f"goal-drift:experiments:{g.goal_id}" in gh.issues[0]["body"] for g in goals)
    # Changing the oldest/selected bad goal cannot create a second issue.
    history += [observation(1.0, NOW, goals[0])]
    fg.reconcile_issues(fg.drift(history, NOW, goals=goals), gh=gh)
    assert len(gh.issues) == 1


def test_report_appends_and_recovery_resets_silence(tmp_path):
    path = tmp_path / "feature-goals-history.jsonl"

    def read(value):
        return lambda goal, now: fg.Measurement(value, "fixture", now, "query")

    assert fg.report(NOW, path=path, goals=[GOAL], measure_fn=read(0))["drifting"] == 0
    assert (
        fg.report(NOW + 14 * fg.DAY, path=path, goals=[GOAL], measure_fn=read(0))["drifting"] == 1
    )
    assert (
        fg.report(NOW + 15 * fg.DAY, path=path, goals=[GOAL], measure_fn=read(1))["drifting"] == 0
    )
    assert (
        fg.report(NOW + 16 * fg.DAY, path=path, goals=[GOAL], measure_fn=read(None))["drifting"]
        == 0
    )
    assert len(path.read_text().splitlines()) == 4


def test_wrong_direction_uses_the_horizon_and_zero_target_recovers():
    rep = fg.drift([observation(5, NOW - 14 * fg.DAY), observation(4, NOW)], NOW, goals=[GOAL])
    assert rep["goals"][0]["state"] == "wrong_direction"
    assert rep["drifting"] == 0, "a newly detected regression is not fourteen days of regression"
    zero_goal = next(g for g in fg.FEATURES if g.feature == "dedup-guard")
    assert section(0.0, 14, zero_goal)["goals"][0]["state"] == "ok"
    assert section(1.0, 14, zero_goal)["drifting"] == 1


def test_measure_missing_brain_is_unknown_and_does_not_create_it(tmp_path, monkeypatch):
    import feedback

    db = tmp_path / "missing.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    result = fg.measure(GOAL, NOW)
    assert result.value is None
    assert "multi_source_feedback" in result.reason
    assert not db.exists()


def test_measure_empty_schema_is_zero_but_missing_table_is_unknown(tmp_path, monkeypatch):
    import feedback

    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    with sqlite3.connect(db) as conn:
        conn.executescript(
            "CREATE TABLE runs(experiment_id TEXT,target TEXT);"
            "CREATE TABLE evaluations_v2(experiment_id TEXT,ts INT,score REAL,evaluator_id TEXT);"
        )
    assert fg.measure(GOAL, NOW).value == 0.0
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE evaluations_v2")
    assert fg.measure(GOAL, NOW).value is None


def test_multi_source_feedback_live_targets_and_metadata(tmp_path, monkeypatch):
    import exp_abcd
    import feedback

    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path / "experiments")
    fixtures = {
        "a": {"subject": {"target": "stranske/Orchestrator#1 (feature)"}},
        "b": {"subject": {"target": "unresolved subject"}, "target": "stranske/Orchestrator#2"},
        "c": {"subject": {"target": "stranske/Orchestrator#3"}},
        "missing": None,
        "invalid": {"subject": None},
        "bad-json": "{",
        "excluded": {"subject": {"target": next(iter(fg.EXCLUDED_REPOS)) + "#1"}},
    }
    for experiment, meta in fixtures.items():
        directory = exp_abcd.exp_paths(experiment)
        directory.mkdir(parents=True)
        if meta is not None:
            (directory / "meta.json").write_text(
                meta if isinstance(meta, str) else json.dumps(meta)
            )
    with sqlite3.connect(db) as conn:
        conn.executescript(
            "CREATE TABLE runs(experiment_id TEXT,target TEXT);"
            "CREATE TABLE evaluations_v2(experiment_id TEXT,ts INT,score REAL,evaluator_id TEXT);"
        )
        for experiment in fixtures:
            conn.execute(
                "INSERT INTO runs VALUES(?,?)",
                (experiment, f"stranske/Orchestrator [exp {experiment} arm default member codex]"),
            )
            for judge in ("judge1", "judge2"):
                conn.execute(
                    "INSERT INTO evaluations_v2 VALUES(?,?,?,?)", (experiment, NOW, 1, judge)
                )
        conn.execute(
            "INSERT INTO runs VALUES('a','stranske/Orchestrator [exp a arm second member y]')"
        )
        conn.execute(
            "INSERT INTO runs VALUES('single','stranske/Orchestrator [exp single arm x member y]')"
        )
        conn.execute("INSERT INTO evaluations_v2 VALUES('single',?,1,'judge1')", (NOW,))
    calls = []

    def issue(args):
        calls.append(args)
        assert args[0] == "api"
        if args[1].endswith("/1"):
            return json.dumps({"body": "- [ ] goal\n" * 9, "labels": []})
        if args[1].endswith("/2"):
            return json.dumps({"body": None, "labels": [{"name": "experiment:forum"}]})
        raise RuntimeError("HTTP 404")

    monkeypatch.setattr(fg, "_gh", issue)
    result = fg.multi_source_feedback(NOW)
    assert result.value == 2.0
    assert result.reason == "unattributable 3; issue reads failed 1"
    assert calls == [["api", f"repos/stranske/Orchestrator/issues/{n}"] for n in (1, 2, 3)]
    monkeypatch.setattr(fg, "_gh", lambda args: json.dumps({"body": "small", "labels": []}))
    result = fg.multi_source_feedback(NOW)
    # Three experiments' metadata are unreadable, and any of them could have qualified: an
    # unreadable population is unmeasured, never a measured zero with a 14-day inactive_since.
    assert result.value is None
    assert result.inactive_since is None
    assert "unattributable 3" in result.reason and "ORCH_EXP_DIR" in result.reason


def test_multi_source_feedback_zero_only_when_every_experiment_was_read(tmp_path, monkeypatch):
    """A real zero (all scored experiments read, none sizable) still reads as measured zero."""
    import exp_abcd
    import feedback

    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE runs(experiment_id TEXT, target TEXT)")
        conn.execute(
            "CREATE TABLE evaluations_v2(experiment_id TEXT, ts INTEGER, score REAL, evaluator_id TEXT)"
        )
        conn.execute("INSERT INTO runs VALUES('e1','stranske/Orchestrator#7')")
        for judge in ("j1", "j2"):
            conn.execute("INSERT INTO evaluations_v2 VALUES('e1',?,1,?)", (NOW, judge))
    exp_dir = tmp_path / "experiments"
    (exp_dir / "e1").mkdir(parents=True)
    (exp_dir / "e1" / "meta.json").write_text(json.dumps({"subject": "stranske/Orchestrator#7"}))
    monkeypatch.setattr(exp_abcd, "EXP_DIR", exp_dir)
    monkeypatch.setattr(fg, "_gh", lambda args: json.dumps({"body": "small", "labels": []}))
    result = fg.multi_source_feedback(NOW)
    assert result.value == 0.0
    assert result.inactive_since == NOW - fg.GOAL_SILENCE_DAYS * fg.DAY
    # Same population, metadata directory absent (a checkout without ORCH_EXP_DIR): unmeasured.
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path / "absent")
    result = fg.multi_source_feedback(NOW)
    assert result.value is None and result.inactive_since is None


def test_absent_sources_have_explicit_reasons():
    # Every live goal now has a source; an unresolvable measure must still explain itself.
    goal = replace(GOAL, measure="feature_goals.py:no_such_measure")
    result = fg.measure(goal, NOW)
    assert result.value is None
    assert result.reason


def test_promotion_reuses_existing_reader(monkeypatch):
    import switch_review

    monkeypatch.setattr(
        switch_review, "_promote_age_days", lambda **kw: {"days_since_success": 17.0}
    )
    assert fg.sync_promotion(NOW).value == 17.0
    monkeypatch.setattr(
        switch_review,
        "_promote_age_days",
        lambda **kw: {"days_since_success": None, "measurement": "gh unavailable"},
    )
    assert fg.sync_promotion(NOW).value is None


def test_duplicate_population_is_paginated_and_truncation_is_unknown(monkeypatch):
    import issue_size_quality

    monkeypatch.setattr(issue_size_quality, "fleet_repos", lambda: ["owner/repo"])

    def recorded(args):
        second = "cursor=next" in args
        pr = {
            "number": 2 if second else 1,
            "createdAt": datetime.fromtimestamp(NOW, timezone.utc).isoformat(),
            "closingIssuesReferences": {
                "pageInfo": {"hasNextPage": False},
                "nodes": [{"number": 5, "repository": {"nameWithOwner": "owner/repo"}}],
            },
        }
        return json.dumps(
            {
                "data": {
                    "repository": {
                        "pullRequests": {
                            "pageInfo": {"hasNextPage": not second, "endCursor": "next"},
                            "nodes": [pr],
                        }
                    }
                }
            }
        )

    monkeypatch.setattr(fg, "_gh", recorded)
    assert fg.duplicate_prs(NOW).value == 1.0
    monkeypatch.setattr(fg, "_gh", lambda args: '{"errors":[{"message":"rate limit"}]}')
    goal = next(g for g in fg.FEATURES if g.feature == "dedup-guard")
    assert fg.measure(goal, NOW).value is None


@pytest.mark.parametrize("shed", ["graphql", "core", "none"])
@pytest.mark.parametrize("code", [0, 3, 1])
def test_daily_cadence_executes_once_after_both_budget_gates(tmp_path, shed, code):
    import subprocess

    import cadence_registry
    import paths

    row = next(r for r in cadence_registry.CADENCE_STEPS if r["key"] == "feature-goals")
    assert row["cadence_days"] == 0
    source = (paths.REPO_ROOT / "orchestrate.sh").read_text()
    block = (
        "if _cadence_due feature-goals"
        + source.split("if _cadence_due feature-goals", 1)[1].split(
            "if _cadence_due switch-review", 1
        )[0]
    )
    script = r"""ORCH=fixture
STAMP_DIR="$1"
_cadence_due() { return 0; }
_attempt_ok() { return 0; }
_gh_gate() { echo "gate:$1"; [[ "$1" != "$SHED" ]]; }
python3() { echo "measure:$*" >> "$STAMP_DIR/calls"; return "$CODE"; }
_mark_success() { echo success; }
_mark_fail() { echo failure; }
"""
    proc = subprocess.run(
        ["bash", "-c", script + block, "cadence", str(tmp_path)],
        env={"SHED": shed, "CODE": str(code)},
        capture_output=True,
        text=True,
        check=True,
    )
    calls = tmp_path / "calls"
    if shed != "none":
        assert not calls.exists()
        assert "success" not in proc.stdout and "failure" not in proc.stdout
    else:
        assert calls.read_text().splitlines() == [
            "measure:fixture/feature_goals.py --check --file-drift-issues"
        ]
        assert "gate:graphql\ngate:core" in proc.stdout
        assert ("failure" if code == 1 else "success") in proc.stdout


def test_retrospective_zero_window_can_raise_on_first_report(tmp_path):
    def read(goal, now):
        return fg.Measurement(0, "complete Brain query", now, inactive_since=now - 14 * fg.DAY)

    path = tmp_path / "history.jsonl"
    first = fg.report(NOW, path=path, goals=[GOAL], measure_fn=read)
    assert first["drifting"] == 1
    assert first["goals"][0]["days"] == 14
    later = fg.report(
        NOW + fg.DAY,
        path=path,
        goals=[GOAL],
        measure_fn=lambda g, n: fg.unknown(n, "source missing now"),
    )
    assert later["drifting"] == 1, "losing evidence cannot erase already observed silence"


def test_history_write_failure_remains_visible_and_fails_machine_check(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "not-a-directory"
    path.write_text("blocked")
    rep = fg.report(NOW, path=path / "history.jsonl", goals=[GOAL])
    assert rep["errors"]
    assert rep["goals"][0]["state"] == "unmeasured"
    monkeypatch.setattr(fg, "report", lambda: rep)
    assert fg.main(["--check"]) == 1
    assert "history unavailable" in capsys.readouterr().out


def test_invalid_history_warns_and_truncated_last_line_still_reconciles(
    tmp_path, monkeypatch, capsys
):
    path = tmp_path / "history.jsonl"
    path.write_text('{"measurement":null}\n{"truncated":')
    rep = fg.report(NOW, path=path, goals=[GOAL], measure_fn=lambda g, n: fg.unknown(n, "query"))
    assert not rep["errors"]
    assert len(rep["warnings"]) == 2
    assert rep["goals"][0]["state"] == "unmeasured"
    assert rep["drifting"] == 0
    # The next append is a separate valid line even after a truncated record.
    rep2 = fg.report(NOW, path=path, goals=[GOAL], measure_fn=lambda g, n: fg.unknown(n, "query"))
    assert len(rep2["warnings"]) == 2
    calls = []
    monkeypatch.setattr(fg, "report", lambda: rep2)
    monkeypatch.setattr(fg, "reconcile_issues", lambda report: calls.append(report))
    assert fg.main(["--check", "--file-drift-issues"]) == 0
    assert calls == [rep2]
    output = capsys.readouterr().out
    assert "skipped 2 unparseable rows" in output
    assert "history line 1" in output and "history line 2" in output


def test_empty_roster_is_unknown(monkeypatch):
    import issue_size_quality

    monkeypatch.setattr(issue_size_quality, "fleet_repos", lambda: [])
    assert fg.duplicate_prs(NOW).value is None


def test_issue_read_failure_never_creates_or_closes():
    calls = []

    def failed(args):
        calls.append(args)
        raise RuntimeError("recorded gh rate limit")

    with pytest.raises(RuntimeError, match="rate limit"):
        fg.reconcile_issues(section(0, 14), gh=failed)
    assert len(calls) == 1
    assert calls[0][0] == "api" and "issues?labels=goal-drift" in calls[0][1]


def test_stale_measurement_cannot_close_issue(monkeypatch):
    monkeypatch.setattr(
        fg, "multi_source_feedback", lambda now: fg.Measurement(1, "fixture", now - 2 * fg.DAY)
    )
    assert fg.measure(GOAL, NOW).value is None
    assert "stale" in fg.measure(GOAL, NOW).reason


def test_drift_suppresses_nothing_due(monkeypatch):
    import switch_review
    import triage_shadow

    monkeypatch.setattr(triage_shadow, "summary_line", lambda: "")
    rep = {
        "review_days": 7,
        "held_off": [],
        "on_but_idle": [],
        "unconditioned": [],
        "raise_count": 0,
        "mirror_drift": {"status": "ok"},
        "feature_goals": section(1),
    }
    assert "Nothing due" in switch_review.format_report(rep)
    rep["feature_goals"] = section(0, 14)
    assert "Nothing due" not in switch_review.format_report(rep)

    rep["feature_goals"] = {**section(1), "errors": ["history unavailable"]}
    assert "Nothing due" not in switch_review.format_report(rep)


def test_combined_check_and_filer_measures_and_appends_once(tmp_path, monkeypatch):
    real_report = fg.report
    path = tmp_path / "history.jsonl"
    calls = []

    def measure(goal, now):
        calls.append(goal)
        return fg.Measurement(1, "fixture", now)

    monkeypatch.setattr(
        fg, "report", lambda: real_report(NOW, path=path, goals=[GOAL], measure_fn=measure)
    )
    monkeypatch.setattr(fg, "reconcile_issues", lambda report: {"changes": []})
    assert fg.main(["--check", "--file-drift-issues"]) == 0
    assert calls == [GOAL]
    assert len(path.read_text().splitlines()) == 1


def test_filer_ignores_pull_requests_and_creates_missing_labels():
    gh = RecordedGh()
    gh.labels.clear()
    gh.issues.append(
        {
            "number": 700,
            "state": "open",
            "body": "<!-- goal-drift:experiments:G1 -->",
            "pull_request": {},
        }
    )
    fg.reconcile_issues(section(0, 14), gh=gh)
    assert len(gh.issues) == 2
    assert gh.labels == {"goal-drift", "priority:high"}


def test_keepalive_window_uses_configured_horizon(monkeypatch):
    monkeypatch.setattr(fg, "GOAL_SILENCE_DAYS", 19)
    queries = []
    monkeypatch.setattr(fg, "_gh", lambda args: queries.append(args) or json.dumps({"items": []}))
    fg.keepalive_acceptance(NOW)
    start = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(NOW - 19 * fg.DAY))
    assert any(f"merged:>={start} " in arg for arg in queries[0])


def test_producer_subject_string_is_attributed(tmp_path, monkeypatch):
    """Producer experiments store `subject` as `owner/repo#N`; the measure must link them."""
    import exp_abcd
    import feedback

    db = tmp_path / "brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", db)
    monkeypatch.setattr(exp_abcd, "EXP_DIR", tmp_path / "experiments")
    experiment = "tick-1-stranske-workflows-3972"
    directory = exp_abcd.exp_paths(experiment)
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text(
        json.dumps({"producer": "experiment_producer", "subject": "stranske/Workflows#3972"})
    )
    with sqlite3.connect(db) as conn:
        conn.executescript(
            "CREATE TABLE runs(experiment_id TEXT,target TEXT);"
            "CREATE TABLE evaluations_v2(experiment_id TEXT,ts INT,score REAL,evaluator_id TEXT);"
        )
        conn.execute(
            "INSERT INTO runs VALUES(?,?)",
            (experiment, "stranske/Workflows [exp x arm a member b]"),
        )
        for judge in ("codex", "cursor"):
            conn.execute("INSERT INTO evaluations_v2 VALUES(?,?,?,?)", (experiment, NOW, 8, judge))
    body = "\n".join("- [ ] task" for _ in range(12))
    monkeypatch.setattr(fg, "_gh", lambda args: json.dumps({"body": body, "labels": []}))
    result = fg.multi_source_feedback(NOW)
    assert result.value == 1.0
    assert result.reason == "unattributable 0; issue reads failed 0"


def test_random_retest_reads_producer_cells(monkeypatch):
    import experiment_producer

    state = {"cells_fresh": 4, "cells_total": 37, "last_draw_ts": NOW - 3600}
    monkeypatch.setattr(experiment_producer, "read_state", lambda: state)
    result = fg.random_retest(NOW)
    assert result.value == 4 / 37 and result.reason == "4/37 cells fresh"
    state["last_draw_ts"] = NOW - fg.PRODUCER_STATE_MAX_AGE - 1
    stale = fg.random_retest(NOW)
    assert stale.value is None and stale.reason.startswith(
        "producer not ticking: last draw 2.0 days"
    )
    monkeypatch.setattr(experiment_producer, "read_state", lambda: {})
    assert fg.random_retest(NOW).value is None


def test_comparative_routing_reads_the_shadow_report(monkeypatch):
    import comparative

    monkeypatch.setattr(
        comparative,
        "report",
        lambda *a, **k: {"classes_differing": 1, "status": "optimal", "reasons": []},
    )
    result = fg.comparative_routing(NOW)
    assert result.value == 1.0 and "status optimal" in result.reason
    monkeypatch.setattr(
        comparative,
        "report",
        lambda *a, **k: {"classes_differing": 0, "status": "not_testable_slack", "reasons": []},
    )
    result = fg.comparative_routing(NOW)
    assert result.value is None and "slack" in result.reason
    monkeypatch.setattr(
        comparative,
        "report",
        lambda *a, **k: {
            "classes_differing": 2,
            "status": "inputs_unmeasured",
            "reasons": ["thin"],
        },
    )
    assert fg.comparative_routing(NOW).value is None
    monkeypatch.setattr(
        comparative,
        "report",
        lambda *a, **k: {
            "classes_differing": None,
            "status": "inputs_unmeasured",
            "reasons": ["claude stale"],
        },
    )
    result = fg.comparative_routing(NOW)
    assert result.value is None and "claude stale" in result.reason


def _search(items, incomplete=False):
    return json.dumps({"incomplete_results": incomplete, "items": items})


def test_keepalive_acceptance_counts_prs_whose_gates_all_pass(monkeypatch):
    items = [
        {
            "repository_url": "https://api.github.com/repos/stranske/Workflows",
            "body": "x\nDeterministic gates: 2/2 passed\nCriterion 1: PASS",
        },
        {
            "repository_url": "https://api.github.com/repos/stranske/Workflows",
            "body": "Deterministic gates: 1/2 passed",
        },
        {"repository_url": "https://api.github.com/repos/stranske/Ready", "body": "no gates"},
        {
            "repository_url": "https://api.github.com/repos/stranske/Ready",
            "body": "Deterministic gates: 0/0 passed",
        },
    ]
    monkeypatch.setattr(
        fg, "KEEPALIVE_GATE_REPOS", frozenset({"stranske/Workflows", "stranske/Ready"})
    )
    monkeypatch.setattr(fg, "_gh", lambda args: _search(items))
    result = fg.keepalive_acceptance(NOW)
    assert result.value == 0.25
    assert result.reason.startswith("1/4 keepalive PRs merged since ")


def test_keepalive_acceptance_names_why_the_rest_did_not_cite(monkeypatch):
    """The share is unchanged; the reason splits the misses so the first break is readable."""
    wf = "https://api.github.com/repos/stranske/Workflows"
    items = [
        {"repository_url": wf, "body": "Deterministic gates: 1/1 passed"},
        {"repository_url": wf, "body": "Deterministic gates: 1/2 passed"},
        {"repository_url": wf, "body": "- [x] a\nDeterministic gates: 0/0 passed"},
        {"repository_url": wf, "body": "## Tasks\n- [x] a\n- [ ] b"},
        {"repository_url": wf, "body": "  * [ ] only task"},
        {"repository_url": wf, "body": "- [x] all done, no line"},
    ]
    monkeypatch.setattr(fg, "_gh", lambda args: _search(items))
    result = fg.keepalive_acceptance(NOW)
    assert result.value == 1 / 6
    assert (
        "(of the rest: 2 merged with unchecked tasks and no gate line, 1 with a failing named "
        "gate, 1 whose issue names no command, 1 other)" in result.reason
    )


def test_keepalive_acceptance_counts_only_repos_with_the_gate(monkeypatch):
    items = [
        {
            "repository_url": "https://api.github.com/repos/stranske/Workflows",
            "body": "Deterministic gates: 1/1 passed",
        },
        {"repository_url": "https://api.github.com/repos/stranske/Ready", "body": "no gates"},
        {"repository_url": "https://api.github.com/repos/stranske/Ready", "body": "no gates"},
    ]
    monkeypatch.setattr(fg, "_gh", lambda args: _search(items))
    result = fg.keepalive_acceptance(NOW)
    assert result.value == 1.0
    assert result.reason.endswith("; 2 merged in repos without the gate")
    monkeypatch.setattr(fg, "_gh", lambda args: _search(items[1:]))
    consumers_only = fg.keepalive_acceptance(NOW)
    assert consumers_only.value is None and "2 in repos without the gate" in consumers_only.reason


def test_keepalive_acceptance_is_unknown_without_a_complete_population(monkeypatch):
    monkeypatch.setattr(fg, "_gh", lambda args: _search([], incomplete=True))
    assert fg.keepalive_acceptance(NOW).value is None
    monkeypatch.setattr(fg, "_gh", lambda args: _search([]))
    empty = fg.keepalive_acceptance(NOW)
    assert (
        empty.value is None and "in gate repos (none; 0 in repos without the gate)" in empty.reason
    )


def test_keepalive_acceptance_window_never_starts_before_the_gate(monkeypatch):
    queries = []

    def search(args):
        queries.append(next(a for a in args if a.startswith("q=")))
        return _search([])

    monkeypatch.setattr(fg, "_gh", search)
    fg.keepalive_acceptance(NOW)
    assert queries == [
        f"q=org:stranske is:pr is:merged merged:>={max(time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(NOW - fg.GOAL_SILENCE_DAYS * fg.DAY)), fg.KEEPALIVE_GATE_LIVE)} label:agents:keepalive"
    ]


def test_pacing_unknown_carries_the_reports_reason(monkeypatch):
    import capacity

    monkeypatch.setattr(
        capacity,
        "pacing_report",
        lambda now: {
            "quota_incidents_while_other_ok": {
                "value": None,
                "evidence_class": "e",
                "as_of": NOW,
                "reason": "coverage 59/1008",
            },
            "usage_in_target_band": {
                "value": 0.5,
                "evidence_class": "e",
                "as_of": NOW,
                "reason": "claude in band",
            },
        },
    )
    unknown = fg.pacing_incidents(NOW)
    assert unknown.value is None and unknown.reason.endswith("coverage 59/1008")
    measured = fg.pacing_usage(NOW)
    assert measured.value == 0.5 and measured.reason == "claude in band"


def test_pacing_measure_survives_the_freshness_check(monkeypatch):
    """measure() rejects as_of > now; the pacing reader must be stamped with the ledger's clock."""
    import capacity

    monkeypatch.setattr(
        capacity,
        "pacing_report",
        lambda now: {
            "usage_in_target_band": {
                "value": 0.0,
                "evidence_class": "e",
                "as_of": int(now),
                "reason": "claude 0.98",
            }
        },
    )
    goal = replace(GOAL, measure="feature_goals.py:pacing_usage")
    result = fg.measure(goal, NOW)
    assert result.value == 0.0 and result.as_of == NOW


def test_pacing_share_queries_pass3_report_key_from_pacing_usage(monkeypatch):
    """#1045: feature_goals.pacing_share reads the same pass-3 key pacing_usage.pass_numbers emits."""
    import pacing_usage

    captured: list[str] = []
    monkeypatch.setattr(
        fg,
        "_pacing",
        lambda now, field: captured.append(field)
        or fg.Measurement(0.0, "stub", int(now), reason="stub"),
    )
    fg.pacing_share(NOW)
    assert captured == [pacing_usage.PASS3_SHARE_REPORT_KEY]


def test_pacing_share_reads_constrained_pool_share_halved_from_report(monkeypatch):
    """#1045: G3 query field is constrained_pool_share_halved on capacity.pacing_report."""
    import capacity
    import pacing_usage

    monkeypatch.setattr(
        capacity,
        "pacing_report",
        lambda now: {
            pacing_usage.PASS3_SHARE_REPORT_KEY: {
                "value": 1.0,
                "evidence_class": "usage store + rate-limit ledger",
                "as_of": int(now),
                "reason": "3: PASS [usage store + rate-limit ledger]",
            }
        },
    )
    measured = fg.pacing_share(NOW)
    assert measured.value == 1.0
    assert measured.evidence_class == "usage store + rate-limit ledger"
    assert "PASS" in measured.reason


def test_capacity_pacing_goals_resolve_their_measure_functions():
    """#1045: capacity-pacing G1–G3 stay wired to pacing_usage, pacing_incidents, pacing_share."""
    expected = {
        "G1": "pacing_usage",
        "G2": "pacing_incidents",
        "G3": "pacing_share",
    }
    pacing_goals = [goal for goal in fg.FEATURES if goal.feature == "capacity-pacing"]
    assert [goal.goal_id for goal in pacing_goals] == list(expected)
    for goal in pacing_goals:
        symbol = expected[goal.goal_id]
        assert goal.measure == f"feature_goals.py:{symbol}"
        fn = getattr(fg, symbol)
        assert callable(fn) and fn.__name__ == symbol


def test_capacity_pacing_g1_measuring_query_against_usage_store_and_ledger(
    tmp_path, monkeypatch, capsys
):
    """#1045: capacity-pacing/G1 measure() reconciles usage polls + rate-limit ledger with pass_numbers."""
    import test_pacing_pass_numbers as pacing_fixture

    import capacity
    import pacing_usage

    as_of = pacing_fixture.OWNER_MEASUREMENT_AS_OF
    pacing_fixture._hourly_world(tmp_path, monkeypatch, now=as_of)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G1")
    assert goal.measure == "feature_goals.py:pacing_usage"
    assert (tmp_path / "rate-limit-incidents.ndjson").exists()
    polls = pacing_usage.POLL_DIR
    assert (polls / "codex-usage.ndjson").exists() and (polls / "claude-usage.ndjson").exists()

    recorded, replay, measured, direct = pacing_fixture.pacing_g1_measurement_record(
        tmp_path, as_of, goal, fg.measure
    )
    print(json.dumps(recorded, sort_keys=True))

    via_named_query = fg.pacing_usage(as_of)
    assert (
        via_named_query == measured
    ), "feature_goals.py:pacing_usage must match measure() for capacity-pacing/G1"
    assert measured.value is not None and measured.value > 0
    assert measured.value == direct["value"] == replay["g1_value"] == replay["replay_value"]
    assert measured.evidence_class == pacing_usage.PASS_EVIDENCE
    assert measured.as_of == as_of
    assert fg._state(goal, asdict(measured), [], as_of) == "ok"
    out = capsys.readouterr().out
    assert "capacity-pacing/G1" in out
    parsed = json.loads(next(line for line in out.splitlines() if line.strip().startswith("{")))
    assert parsed == recorded
    expected_record = json.loads(pacing_fixture.PACING_G1_RECORDED_FIXTURE.read_text())
    assert recorded == expected_record
    assert all(replay["pools"][pool]["measured"] for pool in ("codex", "claude"))


def test_capacity_pacing_g3_measuring_query_against_usage_store_and_ledger(
    tmp_path, monkeypatch, capsys
):
    """#1045: pacing_share grades own warn and own shed each at most half own ok."""
    import test_pacing_pass_numbers as pacing_fixture

    import capacity
    import pacing_usage

    as_of = pacing_fixture.OWNER_MEASUREMENT_AS_OF
    pacing_fixture._hourly_world(tmp_path, monkeypatch, now=as_of)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G3")
    assert goal.measure == "feature_goals.py:pacing_share"
    recorded, measured, direct = pacing_fixture.pacing_g3_measurement_record(
        tmp_path, as_of, goal, fg.measure
    )
    print(json.dumps(recorded, sort_keys=True))
    via_named_query = fg.pacing_share(as_of)
    assert via_named_query == measured
    assert measured.value == 1.0
    assert measured.value == direct["value"]
    assert measured.evidence_class == pacing_usage.PASS_EVIDENCE
    pacing_fixture.assert_pass3_warn_and_shed_halved_against_own_ok(tmp_path, as_of)
    graded = pacing_fixture.pass3_pool_shares_from_reason(measured.reason)
    assert graded["codex"]["ok"] == 1.0
    assert graded["codex"]["shed"] == 0.0
    assert graded["codex"]["shed"] <= graded["codex"]["ok"] / pacing.PASS_SHARE_MULTIPLIER
    assert fg._state(goal, asdict(measured), [], as_of) == "ok"
    out = capsys.readouterr().out
    assert "capacity-pacing/G3" in out
    parsed = json.loads(next(line for line in out.splitlines() if line.strip().startswith("{")))
    assert parsed == recorded
    assert parsed == json.loads(pacing_fixture.PACING_G3_RECORDED_FIXTURE.read_text())


def test_capacity_pacing_g3_pacing_share_warn_and_shed_graded_separately(
    tmp_path, monkeypatch, capsys
):
    """#1045: feature_goals.py:pacing_share grades own warn and own shed apart via usage store + ledger."""
    import test_pacing_pass_numbers as pacing_fixture

    import capacity
    import pacing_usage

    as_of = int(pacing_fixture.NOW)
    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G3")
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)

    pacing_fixture._pass3_warn_steers_from_pacing_state(tmp_path, monkeypatch)
    assert (tmp_path / "rate-limit-incidents.ndjson").exists()
    warn_steers = fg.pacing_share(as_of)
    share = pacing_usage.period_results(
        tmp_path, pacing_usage.pacing_snapshots(tmp_path, as_of), as_of
    )["share"]
    assert share["pools"]["codex/warn"] is True
    assert "codex/shed" not in share["pools"]
    assert warn_steers.value == 1.0
    assert warn_steers == fg.measure(goal, as_of)
    assert fg._state(goal, asdict(warn_steers), [], as_of) == "ok"
    pacing_fixture.assert_pass3_warn_and_shed_halved_against_own_ok(tmp_path, as_of)
    warn_direct = pacing_usage.pass_numbers(tmp_path, as_of)["constrained_pool_share_halved"]
    assert warn_direct["value"] == warn_steers.value
    warn_graded = pacing_fixture.pass3_pool_shares_from_reason(warn_steers.reason)
    assert warn_graded["codex"]["warn"] is not None
    assert warn_graded["codex"]["warn"] <= warn_graded["codex"]["ok"] / pacing.PASS_SHARE_MULTIPLIER

    shutil.rmtree(tmp_path / "polls", ignore_errors=True)
    pacing_fixture._hourly_world(tmp_path, monkeypatch, now=as_of)
    polls = pacing_usage.POLL_DIR
    assert (polls / "codex-usage.ndjson").exists() and (polls / "claude-usage.ndjson").exists()
    shed_steers = fg.pacing_share(as_of)
    share = pacing_usage.period_results(
        tmp_path, pacing_usage.pacing_snapshots(tmp_path, as_of), as_of
    )["share"]
    assert share["pools"]["codex/shed"] is True
    assert "codex/warn" not in share["pools"]
    assert shed_steers.value == 1.0
    assert shed_steers == fg.measure(goal, as_of)
    assert fg._state(goal, asdict(shed_steers), [], as_of) == "ok"
    pacing_fixture.assert_pass3_warn_and_shed_halved_against_own_ok(tmp_path, as_of)
    shed_direct = pacing_usage.pass_numbers(tmp_path, as_of)["constrained_pool_share_halved"]
    assert shed_direct["value"] == shed_steers.value
    shed_graded = pacing_fixture.pass3_pool_shares_from_reason(shed_steers.reason)
    assert shed_graded["codex"]["shed"] is not None
    assert shed_graded["codex"]["shed"] <= shed_graded["codex"]["ok"] / pacing.PASS_SHARE_MULTIPLIER

    pacing_fixture._pass3_warn_and_shed_graded_fail_world(tmp_path, monkeypatch)
    warn_fails = fg.pacing_share(as_of)
    share = pacing_usage.period_results(
        tmp_path, pacing_usage.pacing_snapshots(tmp_path, as_of), as_of
    )["share"]
    assert share["pools"]["codex/warn"] is False
    assert share["pools"]["codex/shed"] is True
    assert share["passed"] is False
    assert warn_fails.value == 0.0
    assert warn_fails == fg.measure(goal, as_of)
    assert fg._state(goal, asdict(warn_fails), [], as_of) == "measured_zero"
    direct = pacing_usage.pass_numbers(tmp_path, as_of)["constrained_pool_share_halved"]
    assert direct["value"] == warn_fails.value
    print(
        json.dumps({"goal": f"{goal.feature}/{goal.goal_id}", "warn_fail_value": warn_fails.value})
    )
    assert "capacity-pacing/G3" in capsys.readouterr().out


def test_capacity_pacing_g3_nonzero_requires_graded_warn_and_shed_cells(tmp_path, monkeypatch):
    """Deliberate break (#1045): warn share that does not halve records measured_zero."""
    import test_pacing_pass_numbers as pacing_fixture

    import capacity

    as_of = pacing_fixture.OWNER_MEASUREMENT_AS_OF
    pacing_fixture._hourly_world(tmp_path, monkeypatch, now=as_of)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G3")
    assert fg.measure(goal, as_of).value == 1.0
    rows = [
        json.loads(line) for line in (tmp_path / "capacity-ledger.ndjson").read_text().splitlines()
    ]
    for row in rows:
        if row["event"] == "pacing_snapshot":
            row["agents"]["claude"]["state"], row["agents"]["codex"]["state"] = (
                row["agents"]["codex"]["state"],
                "ok",
            )
        elif row["event"] == "start":
            row["agent"] = "claude"
    pacing_fixture._write(tmp_path, rows)
    broken = fg.measure(goal, as_of)
    assert broken.value == 0.0
    assert fg._state(goal, asdict(broken), [], as_of) == "measured_zero"


def test_capacity_pacing_g1_nonzero_requires_ledger_rows(tmp_path, monkeypatch):
    """Deliberate break (#1045): emptying the rate-limit ledger removes the nonzero usage measurement."""
    import test_pacing_pass_numbers as pacing_fixture

    import capacity

    as_of = pacing_fixture.OWNER_MEASUREMENT_AS_OF
    pacing_fixture._hourly_world(tmp_path, monkeypatch, now=as_of)
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G1")
    assert fg.measure(goal, as_of).value == 1.0
    (tmp_path / "capacity-ledger.ndjson").write_text("")
    broken = fg.measure(goal, as_of)
    assert broken.value is None and "unmeasured" in broken.reason


def _pacing_g1_ledger_row(snap_ts, period_end, used_fraction, reserve):
    import pacing

    pacing_fields = dict(
        period_start=period_end - pacing.PERIOD_SECONDS,
        period_end=period_end,
        used_fraction=used_fraction,
        effective_reserve=reserve,
        stale=False,
    )
    return {
        "event": "pacing_snapshot",
        "ts": snap_ts,
        "agents": {
            "codex": {"pacing": dict(pacing_fields)},
            "claude": {"pacing": dict(pacing_fields)},
        },
    }


def test_pacing_usage_measuring_query_accepts_hourly_snapshot_before_t1(tmp_path, monkeypatch):
    """#1045: feature_goals.pacing_usage measures G1 when the last snapshot is one tick before T1."""
    import test_pacing_pass_numbers as pacing_fixture

    import capacity
    import pacing

    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    period_end = NOW - 60
    snap_ts = period_end - pacing.SNAPSHOT_TICK_SECONDS
    in_band = (lo + hi) / 2
    pacing_fixture._write(
        tmp_path,
        [_pacing_g1_ledger_row(snap_ts, period_end, in_band, reserve)],
    )
    (tmp_path / "rate-limit-incidents.ndjson").write_text("")
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G1")
    measured = fg.measure(goal, NOW)
    assert measured.value == 1.0, measured.reason
    assert fg._state(goal, asdict(measured), [], NOW) == "ok"


def test_pacing_usage_measuring_query_unmeasured_when_snapshot_too_old_for_t1(
    tmp_path, monkeypatch
):
    """Deliberate break (#1045): G1 via pacing_usage is unmeasured without a snapshot inside t1_max_age."""
    import test_pacing_pass_numbers as pacing_fixture

    import capacity
    import pacing

    reserve = 0.15
    lo, hi = pacing.pass_bounds(reserve)
    period_end = NOW - 60
    t1_max_age = max(
        max(pacing.usage_max_age(pool), pacing.SNAPSHOT_STALE_AFTER_SECONDS)
        for pool in ("codex", "claude")
    )
    too_old = period_end - t1_max_age - 1
    in_band = (lo + hi) / 2
    pacing_fixture._write(
        tmp_path,
        [_pacing_g1_ledger_row(too_old, period_end, in_band, reserve)],
    )
    (tmp_path / "rate-limit-incidents.ndjson").write_text("")
    monkeypatch.setattr(capacity, "HANDOFF", tmp_path)
    goal = next(g for g in fg.FEATURES if g.feature == "capacity-pacing" and g.goal_id == "G1")
    broken = fg.measure(goal, NOW)
    assert broken.value is None and "unmeasured" in broken.reason


def _closer_brain(tmp_path, monkeypatch, closures):
    """A real Brain with closer-core issue_closure runs, written the way the value-chain monitor's own
    fixture writes them (test_value_chain_monitor._check_real_brain_issue_closure_writes_supply_outcomes).
    """
    import hashlib

    import capabilities
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **kw: None)
    ledger = tmp_path / "capabilities.json"
    monkeypatch.setattr(capabilities, "REG", ledger)
    source = tmp_path / "closer_core.py"
    source.write_text("# recorded external entrypoint\n")
    declared = capabilities.KNOWN_DECLARATIONS["closer-core"]
    identity = capabilities.compiled_version_identity(
        "closer-core",
        artifact={
            "target_kind": "module",
            "entrypoint": declared["entrypoint"],
            "sources": [
                {"path": source.name, "sha256": hashlib.sha256(source.read_bytes()).hexdigest()}
            ],
        },
        lifecycle_policy={},
    )
    capabilities.register("closer-core", {**declared, **identity, "target_kind": "module"}, ledger)
    for n, item in enumerate(closures):
        stamp, verdict, *extra = item
        verifier_verdict = extra[0] if extra else None
        run_id = f"closer-core:g1-{n}"
        feedback.record_run(
            run_id,
            f"o/r#{n}",
            "issue_closure",
            "orchestrator",
            mode="deterministic",
            source="orchestrator_local",
            capability_ids=["closer-core"],
            ts=stamp,
        )
        feedback.record_outcome(
            run_id,
            verifier_verdict=verifier_verdict,
            adjudicated_verdict=verdict,
            durability="durable",
        )
    return feedback.DB_PATH


def _closer_goal():
    goal = next(g for g in fg.FEATURES if g.feature == "closer-campaign" and g.goal_id == "G1")
    assert goal.measure == "feature_goals.py:closer_live_closures"
    return goal


def canary_goal():
    """closer-campaign/G1 pointed at the 2026-11-09 canary record it read until 2026-12-07.

    The goal now reads live closures (closer_live_closures); closer_campaign_completion is kept, and these
    cases keep its reading finite, dated inside the horizon, and unmeasured without a valid stamp.
    """
    goal = next(g for g in fg.FEATURES if g.feature == "closer-campaign")
    return replace(goal, measure="feature_goals.py:closer_campaign_completion")


@pytest.mark.parametrize("age_days", [0, 2, 15, 26, 90])
def test_canary_record_query_is_finite_and_within_horizon(monkeypatch, age_days):
    """The registered query yields a finite reading no older than the drift horizon.

    The goal sat unmeasured for 25.7 days because the reading was dated at the
    one-time completion stamp, which ``measure`` rejects once it is a day old.
    """
    import math

    import closer_csv_completion as c

    goal = canary_goal()
    record = {
        "completed_at": NOW - age_days * fg.DAY - 1,
        "publication_url": "https://github.com/stranske/Orchestrator/pull/989#issuecomment-12",
    }
    monkeypatch.setattr(c, "read_completion", lambda **kwargs: record)
    measured = fg.measure(goal, NOW)
    assert measured.value == (1.0 if age_days < fg.GOAL_SILENCE_DAYS else 0.0)
    assert measured.value is not None and math.isfinite(measured.value)
    assert 0 <= NOW - measured.as_of <= fg.GOAL_SILENCE_DAYS * fg.DAY
    assert measured.evidence_class != "unmeasured"
    history = [
        {
            "feature": goal.feature,
            "goal_id": goal.goal_id,
            "as_of": NOW - days * fg.DAY,
            "measurement": asdict(fg.measure(goal, NOW - days * fg.DAY)),
        }
        for days in (28, 14, 0)
    ]
    report = fg.drift(history, NOW, goals=(goal,))
    assert report["goals"][0]["state"] == (
        "ok" if age_days < fg.GOAL_SILENCE_DAYS else "measured_zero"
    )


@pytest.mark.parametrize("stamp", [0, NOW + 1, "1800000000", None])
def test_canary_record_query_stays_unmeasured_without_a_valid_stamp(monkeypatch, stamp):
    import closer_csv_completion as c

    goal = canary_goal()
    monkeypatch.setattr(
        c, "read_completion", lambda **kwargs: {"completed_at": stamp, "publication_url": "u"}
    )
    assert fg.measure(goal, NOW).value is None


def test_closer_goal_counts_live_pass_closures_inside_the_window(tmp_path, monkeypatch):
    """Owner decision 2026-12-07 (Orchestrator#1276): G1 reads live closures, not the one-off canary.

    The count is the monitor's closer-core outcome_success over the drift window, and the value is the
    owner's threshold (at least one), so three closures read 1.0, not 3.0.
    """
    import value_chain_monitor

    now = int(time.time())
    db = _closer_brain(
        tmp_path,
        monkeypatch,
        [
            (now - 2 * fg.DAY, "PASS"),
            (now - 3 * fg.DAY, "PASS"),
            (now - 4 * fg.DAY, "PASS"),
            (now - 5 * fg.DAY, "CONCERNS"),
            (now - 20 * fg.DAY, "PASS"),
        ],
    )
    measured = fg.measure(_closer_goal(), now)
    assert measured.value == 1.0
    assert measured.as_of == now
    assert measured.evidence_class == "Brain closer-core issue closures, durable verifier PASS"
    assert measured.reason.startswith("3 durable PASS of 4 closer-core closures in 14 days")
    # The 20-day-old PASS is a valid closure that only the window leaves out.
    wide = value_chain_monitor._closer_core_outcomes(db, now - 30 * fg.DAY, now)
    assert wide["outcome_success"] == 4


def test_closer_goal_reads_zero_when_no_pass_closure_is_inside_the_window(tmp_path, monkeypatch):
    now = int(time.time())
    _closer_brain(
        tmp_path, monkeypatch, [(now - 2 * fg.DAY, "CONCERNS"), (now - 20 * fg.DAY, "PASS")]
    )
    goal = _closer_goal()
    measured = fg.measure(goal, now)
    assert measured.value == 0.0
    history = [
        {
            "feature": goal.feature,
            "goal_id": goal.goal_id,
            "as_of": now,
            "measurement": asdict(measured),
        }
    ]
    assert fg.drift(history, now, goals=(goal,))["goals"][0]["state"] == "measured_zero"


@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        (NOW - 14 * fg.DAY, 1.0),
        (NOW - 14 * fg.DAY - 1, 0.0),
    ],
)
def test_closer_goal_window_cutoff_boundary(tmp_path, monkeypatch, stamp, expected):
    _closer_brain(tmp_path, monkeypatch, [(stamp, "PASS")])
    measured = fg.measure(_closer_goal(), NOW)
    assert measured.value == expected


def test_closer_goal_reads_zero_on_initialized_brain_without_closures(tmp_path, monkeypatch):
    import feedback

    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setattr(feedback, "_capability_daily_heartbeat", lambda *a, **kw: None)
    feedback.record_run(
        "other:run-0",
        "o/r#0",
        "implement",
        "orchestrator",
        mode="local",
        source="orchestrator_local",
        ts=NOW - fg.DAY,
    )
    assert feedback.DB_PATH.exists()
    measured = fg.measure(_closer_goal(), NOW)
    assert measured.value == 0.0
    assert measured.reason.startswith("0 durable PASS of 0 closer-core closures in 14 days")


def test_closer_goal_shared_outcome_success_verifier_contract(tmp_path, monkeypatch):
    """Shared value_chain_monitor._closer_core_outcomes contract: durable adjudicated PASS with
    no verifier_verdict counts as success, while a recorded verifier failure disqualifies it."""
    import value_chain_monitor

    fail_dir = tmp_path / "verifier_fail"
    fail_dir.mkdir()
    fail_db = _closer_brain(
        fail_dir,
        monkeypatch,
        [(NOW - fg.DAY, "PASS", "NON_PASS")],
    )
    assert (
        value_chain_monitor._closer_core_outcomes(fail_db, NOW - 14 * fg.DAY, NOW)[
            "outcome_success"
        ]
        == 0
    )
    failed = fg.measure(_closer_goal(), NOW)
    assert failed.value == 0.0
    assert failed.reason.startswith("0 durable PASS of 1 closer-core closures in 14 days")

    pass_dir = tmp_path / "adjudicated_pass"
    pass_dir.mkdir()
    pass_db = _closer_brain(
        pass_dir,
        monkeypatch,
        [(NOW - fg.DAY, "PASS", None)],
    )
    assert (
        value_chain_monitor._closer_core_outcomes(pass_db, NOW - 14 * fg.DAY, NOW)[
            "outcome_success"
        ]
        == 1
    )
    passed = fg.measure(_closer_goal(), NOW)
    assert passed.value == 1.0
    assert passed.reason.startswith("1 durable PASS of 1 closer-core closures in 14 days")


def test_closer_goal_is_unmeasured_when_the_brain_cannot_be_read(tmp_path, monkeypatch):
    import feedback
    import value_chain_monitor

    missing_db = tmp_path / "missing-brain.db"
    monkeypatch.setattr(feedback, "DB_PATH", missing_db)
    assert fg.measure(_closer_goal(), NOW).value is None
    assert not missing_db.exists()

    monkeypatch.setattr(value_chain_monitor, "_closer_core_outcomes", lambda *a: None)
    assert fg.measure(_closer_goal(), NOW).value is None


def test_closer_goal_no_longer_reads_the_canary_record(tmp_path, monkeypatch):
    import closer_csv_completion

    def gone(**kwargs):
        raise OSError("canary record absent")

    now = int(time.time())
    _closer_brain(tmp_path, monkeypatch, [(now - fg.DAY, "PASS")])
    monkeypatch.setattr(closer_csv_completion, "read_completion", gone)
    assert fg.measure(_closer_goal(), now).value == 1.0


def test_closer_completion_reads_registered_observation_and_exact_remote_pin(tmp_path, monkeypatch):
    """Current native proof, its exact pin and original frozen source all matter."""
    import closer_csv_completion as c

    read = c.read_completion
    monkeypatch.setattr(
        c, "read_completion", lambda **kwargs: read(root=kwargs.pop("root", tmp_path), **kwargs)
    )
    assert fg.closer_campaign_completion(NOW).value is None
    head, merge = "a" * 40, "b" * 40
    branch = "test/csv"
    state = {"key": c.KEY, "pr_repair": {"pid": 12, "agents": ["codex"], "log": "/native/log"}}
    records = [
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "exit_code": 0,
                "command": "git push origin HEAD:" + branch,
                "aggregated_output": f"{head[:8]} HEAD -> {branch}\n",
            },
        },
        {
            "type": "item.completed",
            "item": {
                "type": "command_execution",
                "exit_code": 0,
                "command": "git rev-parse HEAD",
                "aggregated_output": head,
            },
        },
        {"type": "turn.completed"},
        {"released": True, "target": f"{c.REPO}#{c.PR}"},
    ]
    raw = (
        "=== dispatch codex/mid -> stranske/Orchestrator#989 [implement] ===\n"
        + "\n".join(json.dumps(r) for r in records)
    ).encode()
    origin = json.dumps(state).encode()
    evidence = tmp_path / "completions/evidence"
    evidence.mkdir(parents=True)
    worker_path = evidence / c.digest(raw)
    worker_path.write_bytes(raw)
    (evidence / c.digest(origin)).write_bytes(origin)
    transcript = {
        "target": f"{c.REPO}#{c.PR}",
        "confirmed_run": True,
        "gate": {"verdict": "PASS"},
        "check_results": [
            {
                "id": "CSV-CONTRACT",
                "type": "command",
                "status": "PASS",
                "returncode": 0,
                "command": "python3 -I " + c.FIXTURE,
                "stdout_tail": "contract ok\n",
            }
        ],
    }
    record = {
        "schema": c.SCHEMA,
        "target": c.KEY,
        "head": head,
        "merge": merge,
        "publication_url": "https://github.com/stranske/Orchestrator/pull/989#issuecomment-12",
        "worker_sha256": c.digest(raw),
        "origin_sha256": c.digest(origin),
        "verification_engine": "runtime_ac_gate.recheck_merged",
        "verified_merge": merge,
        "verification": {"result": "PASS", "transcript": json.dumps(transcript)},
        "completed_at": NOW - 1,
    }
    receipt = c._path(tmp_path)
    receipt.write_text(json.dumps(record))
    pr = {
        "state": "MERGED",
        "updatedAt": "version-1",
        "headRefOid": head,
        "headRefName": branch,
        "mergeCommit": {"oid": merge},
        "comments": {
            "pageInfo": {"hasNextPage": False},
            "nodes": [
                {
                    "author": {"login": "stranske"},
                    "url": record["publication_url"],
                    "body": f"<!-- closer-core/v1 action=merge target=stranske/Orchestrator#989 head={head} round=20261106T121509Z -->",
                }
            ],
        },
    }
    calls = []

    def gh(args):
        calls.append(args)
        return json.dumps({"data": {"repository": {"pullRequest": pr}}})

    monkeypatch.setattr(c, "_gh", gh)
    c.record_completion(output_root=tmp_path)
    captured_calls = len(calls)
    measured = fg.closer_campaign_completion(NOW)
    assert measured.value == 1 and measured.as_of == NOW and measured.inactive_since is None
    assert fg.closer_campaign_completion(NOW).value == 1
    assert len(calls) == captured_calls, "measurement must reuse the native publication snapshot"
    pr["headRefOid"] = "c" * 40
    with pytest.raises(ValueError):
        c.record_completion(output_root=tmp_path)
    assert fg.closer_campaign_completion(NOW).value is None
    pr["headRefOid"] = head
    pr["updatedAt"] = "version-2"
    pr["comments"]["nodes"][0]["author"]["login"] = "untrusted"
    with pytest.raises(ValueError):
        c.record_completion(output_root=tmp_path)
    assert fg.closer_campaign_completion(NOW).value is None
    pr["updatedAt"] = "version-3"
    pr["comments"]["nodes"][0]["author"]["login"] = "stranske"
    c.record_completion(output_root=tmp_path)
    worker_path.write_bytes(b"altered")
    assert fg.closer_campaign_completion(NOW).value is None
    worker_path.write_bytes(raw)
    record["verification"]["result"] = "UNRUNNABLE"
    receipt.write_text(json.dumps(record))
    assert fg.closer_campaign_completion(NOW).value is None
    record["verification"]["result"] = "PASS"
    record["completed_at"] = NOW + 1
    receipt.write_text(json.dumps(record))
    c.record_completion(output_root=tmp_path)
    assert fg.closer_campaign_completion(NOW).value is None
    # G1 reads live closures since 2026-12-07; the canary record is still checked through measure(), as a
    # goal row that named it would be.
    closer_goal = replace(
        next(g for g in fg.FEATURES if g.feature == "closer-campaign"),
        measure="feature_goals.py:closer_campaign_completion",
    )
    # A completion older than measure()'s one-day freshness window stays measured.
    record["completed_at"] = NOW - 2 * fg.DAY
    receipt.write_text(json.dumps(record))
    c.record_completion(output_root=tmp_path)
    measured = fg.measure(closer_goal, NOW)
    assert measured.value == 1.0 and measured.as_of == NOW and measured.inactive_since is None
    # Completions >= 15 days old return 0.0 with as_of == NOW and state == 'measured_zero'
    record["completed_at"] = NOW - 15 * fg.DAY
    receipt.write_text(json.dumps(record))
    c.record_completion(output_root=tmp_path)
    measured = fg.measure(closer_goal, NOW)
    assert measured.value == 0.0 and measured.as_of == NOW
    report = fg.drift(
        [
            {
                "feature": "closer-campaign",
                "goal_id": "G1",
                "as_of": NOW,
                "measurement": asdict(measured),
            }
        ],
        NOW,
        goals=(closer_goal,),
    )
    assert report["goals"][0]["state"] == "measured_zero"
    # 27 days old also returns 0.0
    record["completed_at"] = NOW - 27 * fg.DAY
    receipt.write_text(json.dumps(record))
    c.record_completion(output_root=tmp_path)
    measured = fg.measure(closer_goal, NOW)
    assert measured.value == 0.0 and measured.as_of == NOW
    assert worker_path.read_bytes() == raw

    # Every malformed receipt layer remains unmeasured for the public reader.
    import contextlib
    import copy
    import importlib.util
    import io
    import sys
    from pathlib import Path

    for malformed in (None, [], {}):
        bad_pr = copy.deepcopy(pr)
        bad_pr["comments"]["nodes"][0]["body"] = malformed
        with pytest.raises(ValueError, match="acknowledgment missing"):
            c._publication(bad_pr)
        bad_transcript = copy.deepcopy(transcript)
        bad_transcript["check_results"][0]["command"] = malformed
        bad = {
            **record,
            "verification": {"result": "PASS", "transcript": json.dumps(bad_transcript)},
        }
        receipt.write_text(json.dumps(bad))
        with pytest.raises(ValueError, match="verification is incomplete"):
            c.record_completion(output_root=tmp_path)
    receipt.write_text(json.dumps(record))

    fixture_path = Path(__file__).parent / c.FIXTURE.removeprefix("tests/")
    spec = importlib.util.spec_from_file_location("csv_loader_regression", fixture_path)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    fake_root = tmp_path / "missing-reader"
    fake_root.mkdir()
    with monkeypatch.context() as scope:
        scope.setattr(fixture, "__file__", str(fake_root / c.FIXTURE))
        for missing in (True, False):
            if not missing:
                (fake_root / "closer_csv_completion.py").write_text(
                    'raise ImportError("reader import unavailable")\n'
                )
            original_path = list(sys.path)
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                assert fixture.main(["--chain-evidence"]) == 1
            assert "chain-evidence observation failed:" in errors.getvalue()
            assert "Traceback" not in errors.getvalue()
            assert sys.path == original_path

    for malformed in ([], None, "receipt"):
        receipt.write_text(json.dumps(malformed))
        assert fg.closer_campaign_completion(NOW).value is None
    record["completed_at"] = NOW - 1
    for malformed in (None, "verification", []):
        bad = {**record, "verification": malformed}
        receipt.write_text(json.dumps(bad))
        assert fg.closer_campaign_completion(NOW).value is None
    for malformed in ([], {**transcript, "gate": None}, {**transcript, "check_results": [None]}):
        bad = {**record, "verification": {"result": "PASS", "transcript": json.dumps(malformed)}}
        receipt.write_text(json.dumps(bad))
        assert fg.closer_campaign_completion(NOW).value is None
    receipt.write_text(json.dumps(record))
    for malformed in ([], {**state, "pr_repair": "origin"}):
        with pytest.raises(ValueError):
            c.worker_proof(raw, malformed, head, branch)
    for length in (4, 7, 9, 40):
        varied = copy.deepcopy(records)
        varied[0]["item"]["aggregated_output"] = f"{head[:length]} HEAD -> {branch}\n"
        varied_raw = (
            raw.split(b"\n", 1)[0] + b"\n" + b"\n".join(json.dumps(row).encode() for row in varied)
        )
        assert c.worker_proof(varied_raw, state, head, branch)["pid"] == 12
    for varied in ([records[0], *records[2:]], [records[1], records[0], *records[2:]]):
        varied = copy.deepcopy(varied)
        next(
            row for row in varied if row.get("item", {}).get("command", "").startswith("git push")
        )["item"]["aggregated_output"] += head
        varied_raw = (
            raw.split(b"\n", 1)[0] + b"\n" + b"\n".join(json.dumps(row).encode() for row in varied)
        )
        with pytest.raises(ValueError, match="publish and read back"):
            c.worker_proof(varied_raw, state, head, branch)
    malformed_item = (
        raw.split(b"\n", 1)[0]
        + b'\n{"type":"item.completed","item":null}\n'
        + raw.split(b"\n", 1)[1]
    )
    with pytest.raises(ValueError):
        c.worker_proof(malformed_item, state, head, branch)
    with pytest.raises(ValueError):
        c.remote(lambda args: "[]")
    # A measuring query cannot repair or mint publication authority. Only the
    # existing native evidence entry can refresh a missing/corrupt snapshot.
    publication = receipt.with_suffix(".publication.json")
    for broken in ("{", '{"state":"refreshing"}'):
        publication.write_text(broken)
        count = len(calls)
        assert fg.closer_campaign_completion(NOW).value is None
        assert len(calls) == count
        original_receipt = receipt.read_bytes()
        c.record_completion(output_root=tmp_path)
        assert receipt.read_bytes() == original_receipt
    snapshot = json.loads(publication.read_text())
    snapshot["publication"]["headRefOid"] = "e" * 40
    publication.write_text(json.dumps(snapshot))
    with pytest.raises(ValueError, match="snapshot digest"):
        read(root=tmp_path)
    c.record_completion(output_root=tmp_path)
    assert read(root=tmp_path)["head"] == head
    assert "comments(first:100)" in calls[-1][3]

    # Writer failures retain no acceptance proof; success is reread independently.
    import provision
    import runtime_ac_gate

    source = tmp_path / "native-source"
    target = source / "targets/stranske_orchestrator_988_989.json"
    target.parent.mkdir(parents=True)
    target.write_text(json.dumps(state))
    output = tmp_path / "written"
    marker = pr["comments"]["nodes"][0]
    monkeypatch.setattr(c, "remote", lambda *args, **kwargs: (pr, marker))
    with pytest.raises(ValueError, match="outside the native dispatch"):
        c.record_completion(state_root=source, output_root=output)
    monkeypatch.setattr(c.Path, "home", lambda: tmp_path)
    log = tmp_path / ".codex/handoff/dispatch-logs/worker.log"
    log.parent.mkdir(parents=True)
    log.write_bytes(raw)
    state["pr_repair"]["log"] = str(log)
    target.write_text(json.dumps(state))
    monkeypatch.setattr(
        provision, "temporary_exact_head_worktree", lambda *args: contextlib.nullcontext(tmp_path)
    )
    monkeypatch.setattr(
        runtime_ac_gate, "recheck_merged", lambda *args, **kwargs: {"result": "UNRUNNABLE"}
    )
    with pytest.raises(ValueError, match="runtime acceptance stopped"):
        c.record_completion(state_root=source, output_root=output)
    assert not c._path(output).exists()
    assert not (output / "completions/evidence").exists()
    monkeypatch.setattr(
        runtime_ac_gate,
        "recheck_merged",
        lambda *args, **kwargs: {"result": "PASS", "transcript": json.dumps(transcript)},
    )
    written = c.record_completion(state_root=source, output_root=output)
    assert written["head"] == head and c._path(output).is_file()
    monkeypatch.setattr(
        runtime_ac_gate,
        "recheck_merged",
        lambda *args, **kwargs: pytest.fail("unchanged acceptance reran"),
    )
    assert c.record_completion(state_root=source, output_root=output) == written


def test_goal_drift_issues_are_held_from_closer_closure():
    """Only the goals ledger closes its drift issues (Orchestrator#720 flapped daily otherwise)."""
    import keepalive_supervisor

    assert fg.GOAL_DRIFT_LABEL in keepalive_supervisor.CLOSURE_HOLD_LABELS
