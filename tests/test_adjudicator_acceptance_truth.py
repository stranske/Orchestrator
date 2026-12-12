"""Acceptance-primary truth and run-time packet evidence for the live adjudicator (2026-12-10).

Attempt 2 of the role-adjudicator trial (Orchestrator #1651) found the PASS label blind: durability
("nothing broke later") cannot see unmet acceptance criteria, and 26 of 47 decisions were
needs_more_evidence for lack of run-time evidence. These pin the repaired label and packet.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

import adjudicator_live as live
import roles

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


def _brain(tmp_path, events):
    db = tmp_path / "brain.db"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TABLE completion_events (event_id TEXT, producer TEXT, phase TEXT, "
            "payload_json TEXT, created_ts INTEGER)"
        )
        for i, (sha, result, ts) in enumerate(events):
            payload = {
                "runtime_ac_post_merge": {"merge_sha": sha, "result": result, "issue": "o/r#1"}
            }
            conn.execute(
                "INSERT INTO completion_events VALUES (?,?,?,?,?)",
                (f"e{i}", "runtime_ac_gate", "post_merge_recheck", json.dumps(payload), ts),
            )
    return db


def _row(sha, durability, *, decision="uphold_blocker", paths=("src/x.py",)):
    return {
        "run_id": f"run-{sha[:1]}-{durability}",
        "decision": decision,
        "later_truth": durability,
        "packet": {"ground_truth_evidence": {"merge_sha": sha}},
        "collection_requirements": {"source_paths": list(paths)},
        "certification": {"status": "certified"},
    }


def test_acceptance_truth_is_the_first_executed_recheck_per_merge_sha(tmp_path):
    db = _brain(
        tmp_path,
        [
            (SHA_A, "UNRUNNABLE", 1),  # no answer: skipped
            (SHA_A, "FAIL", 2),  # first executed: this is the truth
            (SHA_A, "PASS", 3),
            (SHA_B, "PASS", 4),
            ("d" * 40, "FAIL", 5),  # not asked for
        ],
    )
    found = live.acceptance_truths({SHA_A, SHA_B, SHA_C}, db)
    assert {sha: v["truth"] for sha, v in found.items()} == {SHA_A: "FAIL", SHA_B: "PASS"}
    assert found[SHA_A]["event_id"] == "e1"
    assert live.acceptance_truths({SHA_A}, tmp_path / "missing" / "brain.db") == {}
    assert live.acceptance_truths(set(), db) == {}


def test_refresh_truth_is_acceptance_primary_and_durable_only_is_not_graded(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_ADJUDICATOR_TRUTH", "visible")  # the visible-at-merge label
    db = _brain(tmp_path, [(SHA_A, "FAIL", 1), (SHA_B, "PASS", 2)])

    def durability(rows, db=None):  # the Brain's durability label for decided rows
        for row in rows:
            if row.get("decision"):
                row["later_truth"] = row["durability_label"]

    monkeypatch.setattr(live.retro, "_refresh_saved_verdicts", durability)
    ac_fail = dict(_row(SHA_A, "PASS"), durability_label="PASS")  # durable, criteria unmet
    ac_pass = dict(_row(SHA_B, "FAIL"), durability_label="FAIL")  # acceptance wins
    durable_only = dict(_row(SHA_C, "PASS"), durability_label="PASS")
    # Visible-at-merge (owner, 2026-12-10): a broke_later FAIL counts only when its repair touched
    # lines this merge wrote; `resolve_fail_visibility` writes that answer, here given directly.
    broke = dict(_row("e" * 40, "FAIL"), durability_label="FAIL", fail_visibility={"visible": True})
    broke_elsewhere = dict(
        _row("d" * 40, "FAIL"), durability_label="FAIL", fail_visibility={"visible": False}
    )
    undecided = _row("f" * 40, "PASS", decision=None)
    rows = [ac_fail, ac_pass, durable_only, broke, broke_elsewhere, undecided]
    for _ in range(2):  # idempotent, including the undecided row whose label is not re-read
        live.refresh_truth(rows, db)
        assert (ac_fail["later_truth"], ac_fail["truth_basis"]) == ("FAIL", "runtime_ac_post_merge")
        assert ac_fail["durability_truth"] == "PASS"
        assert ac_pass["later_truth"] == "PASS" and ac_pass["durability_truth"] == "FAIL"
        assert durable_only["later_truth"] is None and "truth_basis" not in durable_only
        assert (broke["later_truth"], broke["truth_basis"]) == ("FAIL", "durability_broke_later")
        assert broke_elsewhere["later_truth"] is None and "truth_basis" not in broke_elsewhere
        assert undecided["later_truth"] is None and undecided["durability_truth"] == "PASS"
    summary = live.live_summary(rows)
    assert summary["graded"] == 3  # durable-only, not-visible and undecided rows are not graded
    assert summary["fail_not_visible"] == 1
    assert summary["graded_truth_acceptance"] == 2
    assert (summary["graded_truth_pass"], summary["graded_truth_fail"]) == (1, 2)


def test_durability_switch_restores_the_previous_label(tmp_path, monkeypatch):
    monkeypatch.setenv("ORCH_ADJUDICATOR_TRUTH", "durability")
    db = _brain(tmp_path, [(SHA_A, "FAIL", 1)])
    monkeypatch.setattr(live.retro, "_refresh_saved_verdicts", lambda rows, db=None: None)
    row = _row(SHA_A, "PASS")
    live.refresh_truth([row], db)
    assert row["later_truth"] == "PASS" and "truth_basis" not in row
    assert "acceptance_truth" not in row


def _reader(sha, calls, *, review=None):
    detail = "https://api.github.com/repos/o/r/check-runs/"

    def reader(args):
        calls.append(args)
        if args[1] == "graphql":
            if review is None:
                raise RuntimeError("graphql down")
            return review
        endpoint = args[1]
        if "commits/" in endpoint:
            runs = [
                ("python ci shard 1/6", "success"),
                ("lint", "success"),  # not a test job: no log
                ("unit tests", "failure"),
                ("verify.py aggregate", "success"),
            ]
            return {
                "total_count": len(runs),
                "check_runs": [
                    {"id": i, "head_sha": sha, "name": n, "conclusion": c, "url": f"{detail}{i}"}
                    for i, (n, c) in enumerate(runs)
                ],
            }
        number = endpoint.rsplit("/", 1)[1]
        return {
            "head_sha": sha,
            "details_url": f"https://github.com/o/r/actions/runs/9/job/{number}",
        }

    return reader


def test_run_time_evidence_carries_passing_test_logs_gate_runs_review_state_and_limits():
    calls: list = []
    review = {
        "data": {
            "repository": {
                "pullRequest": {
                    "reviewDecision": None,
                    "reviews": {"nodes": [{"state": "COMMENTED", "author": {"login": "bot"}}]},
                    "reviewThreads": {
                        "totalCount": 2,
                        "nodes": [
                            {
                                "isResolved": False,
                                "isOutdated": False,
                                "path": "src/x.py",
                                "comments": {
                                    "nodes": [{"author": {"login": "bot"}, "body": "x" * 999}]
                                },
                            },
                            {"isResolved": True, "isOutdated": True, "path": None, "comments": {}},
                        ],
                    },
                }
            }
        }
    }
    events = [
        {
            "event_id": "g1",
            "gate_status": "executed",
            "verifier_verdict": "PASS",
            "audit_evidence": [{"command": "pytest t.py", "status": "PASS", "returncode": 0}],
        },
        {"event_id": "g2", "gate_status": "planned"},
    ]
    evidence = live._execution_evidence(
        {"target": "o/r#1"},
        SHA_A,
        [],
        body="no commands here",
        github_reader=_reader(SHA_A, calls, review=review),
        runtime_events_reader=lambda: events,
        log_reader=lambda endpoint: "... 12 passed in 3.1s\n",
        run_time_evidence=True,
    )
    logs = evidence["passing_test_logs"]
    # Runner-named jobs rank first (attempt 4): verify.py ahead of a bare shard match.
    assert [item["name"] for item in logs] == ["verify.py aggregate", "python ci shard 1/6"]
    assert all(item["log_tail"].endswith("12 passed in 3.1s\n") for item in logs)
    assert [run["event_id"] for run in evidence["runtime_ac_gate_runs"]] == ["g1"]
    state = evidence["review_state"]
    assert (state["threads_total"], state["threads_unresolved"], state["threads_shown"]) == (
        2,
        1,
        2,
    )
    assert len(state["threads"][0]["first_comment"].encode()) <= live.REVIEW_COMMENT_BYTES
    assert evidence["evidence_limits"] == list(live.EVIDENCE_LIMITS)


def test_run_time_evidence_states_an_unreadable_review_and_is_off_for_injected_readers():
    calls: list = []
    evidence = live._execution_evidence(
        {"target": "o/r#1"},
        SHA_A,
        [],
        body="none",
        github_reader=_reader(SHA_A, calls),
        runtime_events_reader=lambda: [],
        log_reader=lambda endpoint: "ok",
        run_time_evidence=True,
    )
    assert evidence["review_state"] == {"unavailable": "review state unreadable: RuntimeError"}
    calls.clear()
    plain = live._execution_evidence(
        {"target": "o/r#1"},
        SHA_A,
        [],
        body="none",
        github_reader=_reader(SHA_A, calls),
        runtime_events_reader=lambda: pytest.fail("no scan without commands or run-time evidence"),
        log_reader=lambda endpoint: "ok",
    )
    assert "review_state" not in plain and "evidence_limits" not in plain
    assert all(args[1] != "graphql" for args in calls)


def test_switch_turns_run_time_evidence_off():
    assert live.run_time_evidence_enabled({}) is True
    assert live.run_time_evidence_enabled({"ORCH_ADJUDICATOR_RUN_TIME_EVIDENCE": "0"}) is False


@pytest.mark.parametrize("limits,expected", [(["x"], True), ([], False), (None, False)])
def test_prompt_rule_only_for_cases_carrying_evidence_limits(limits, expected):
    live_evidence = {"check_runs": []}
    if limits is not None:
        live_evidence["evidence_limits"] = limits
    case = {"ground_truth_evidence": {"live_execution_evidence": live_evidence}}
    prompt = roles._adjudicator_prompt({"case": case, "complete_collected_case": True})
    assert ("its absence alone is not an" in prompt) is expected
