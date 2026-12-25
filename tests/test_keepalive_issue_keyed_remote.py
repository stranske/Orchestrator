"""Issue-keyed opener remote rows must not double-score with keepalive ingest (#1975)."""

from __future__ import annotations

import json
import subprocess

import feedback
import keepalive_outcomes

REPO = "o/r"
ISSUE = 6
PR = 7
AGENT = "gemini"
MERGE = "b" * 40


def _merged_pr() -> dict:
    return {
        "number": PR,
        "state": "MERGED",
        "title": "Gemini bootstrap",
        "labels": [{"name": f"agent:{AGENT}"}],
        "createdAt": "2026-09-18T10:00:00Z",
        "updatedAt": "2026-09-18T12:00:00Z",
        "mergedAt": "2026-09-18T12:00:00Z",
        "closedAt": "2026-09-18T12:00:00Z",
        "headRefName": f"{AGENT}/issue-{ISSUE}",
        "mergeCommit": {"oid": MERGE},
        "author": {"login": "stranske"},
        "body": f"Closes #{ISSUE}",
        "closingIssuesReferences": {"nodes": [{"number": ISSUE}]},
    }


def _route_n_obs(version: int, agent: str = AGENT) -> int:
    with feedback._conn() as c:
        row = c.execute(
            "SELECT n_obs FROM route_weights WHERE version=? AND task_type='implement' AND agent=?",
            (version, agent),
        ).fetchone()
    return int(row[0]) if row else 0


def _seed_issue_keyed_start() -> str:
    run_id = f"remote:{REPO}#{ISSUE}:{AGENT}"
    feedback.record_run(
        run_id,
        f"{REPO}#{ISSUE}",
        "implement",
        AGENT,
        mode="remote",
        source="orchestrator_remote",
        pr_number=ISSUE,
    )
    feedback.record_outcome(run_id, merged=True, adjudicated_verdict="PASS", durability="durable")
    return run_id


def _seed_keepalive_outcome() -> str:
    run_id = f"keepalive:{REPO}#{PR}:{AGENT}"
    feedback.record_run(
        run_id,
        f"{REPO}#{PR}",
        "implement",
        AGENT,
        mode="remote",
        source="keepalive",
        pr_number=PR,
    )
    feedback.record_outcome(run_id, merged=True, adjudicated_verdict="PASS", durability="durable")
    return run_id


def test_issue_keyed_start_and_keepalive_row_score_once(tmp_path, monkeypatch):
    """Deliberate-break (issue AC): restore PR-number-only lookup in
    ``keepalive_outcomes._existing_remote_for_pr`` (drop the closing-issue branch); ingest then
    records a keepalive row and this test's ``n_obs == 1`` assertion FAILS until reverted."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    _seed_issue_keyed_start()

    summary = keepalive_outcomes.ingest_keepalive_outcomes(
        [REPO],
        _pr_fetch_fn=lambda _repo, _days: [_merged_pr()],
        _revert_fn=lambda _pr: (False, "not reverted"),
        _now=1_790_000_000,
    )
    assert summary["skipped_existing"] >= 1

    version = feedback.relearn_quality({"implement": {AGENT: 0.5}})
    assert _route_n_obs(version) == 1


def test_closing_pr_for_issue_uses_closed_by_refs(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    _seed_issue_keyed_start()
    _seed_keepalive_outcome()
    closed_at = "2026-09-18T12:00:00Z"
    nodes = [
        {
            "number": number,
            "state": "MERGED",
            "mergedAt": merged_at,
            "repository": {"nameWithOwner": repo},
        }
        for number, merged_at, repo in (
            (ISSUE, closed_at, REPO),
            (PR, closed_at, "other/repo"),
            (PR + 1, "2026-09-18T13:00:00Z", REPO),
            (PR + 2, closed_at, REPO),
            (PR, closed_at, REPO),
        )
    ]
    issue = {
        "closedAt": closed_at,
        "closedByPullRequestsReferences": {"nodes": nodes, "pageInfo": {"hasNextPage": False}},
    }
    pages = [{"data": {"repository": {"issueOrPullRequest": issue}}}]

    def gh(args, **kwargs):
        if args[:3] != ["gh", "api", "graphql"]:
            return subprocess.CompletedProcess(args, 0, json.dumps(issue), "")
        assert any("closedByPullRequestsReferences" in arg for arg in args)
        assert f"number={ISSUE}" in args
        return subprocess.CompletedProcess(args, 0, json.dumps(pages), "")

    monkeypatch.setattr(subprocess, "run", gh)
    assert keepalive_outcomes._closing_pr_for_issue(REPO, ISSUE) == PR + 2
    assert keepalive_outcomes._closing_pr_for_issue(REPO, ISSUE, agent=AGENT) == PR
    dry_run = keepalive_outcomes.backfill_issue_keyed_remote_duplicate_pairs()
    assert dry_run["pairs_found"] == dry_run["pairs_both_scored_after"] == 1


def test_backfill_excludes_historical_issue_keyed_keepalive_pairs(tmp_path, monkeypatch):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    _seed_issue_keyed_start()
    _seed_keepalive_outcome()

    before = feedback.relearn_quality({"implement": {AGENT: 0.5}})
    assert _route_n_obs(before) == 2

    applied = keepalive_outcomes.backfill_issue_keyed_remote_duplicate_pairs(
        apply=True, _closing_pr_fn=lambda _repo, issue: PR if issue == ISSUE else None
    )
    assert applied["pairs_found"] == 1
    assert applied["pairs_changed"] == 1
    assert applied["pairs_both_scored_after"] == 0

    after = feedback.relearn_quality({"implement": {AGENT: 0.5}})
    assert _route_n_obs(after) == 1
