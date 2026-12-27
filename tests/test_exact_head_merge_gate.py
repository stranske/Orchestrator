from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from typing import Any

import pytest

import exact_head_merge_gate as gate

HEAD = "a" * 40
NOW = 2_000.0


def _page(
    *,
    threads: list[dict[str, Any]] | None = None,
    has_next: Any = False,
    cursor: str | None = None,
    head: str = HEAD,
    head_ref_name: str = "feature",
    head_repository: str = "o/r",
    pr_created_at: str | None = "1970-01-01T00:01:40Z",
    pr_updated_at: str | None = "1970-01-01T00:03:20Z",
    ready_for_review_at: str | None = None,
    repository_pushed_at: str | None = None,
    cross_referenced_at: str | None = None,
    check_state: str = "SUCCESS",
    gate_state: str | None = "SUCCESS",
    mergeable: str = "MERGEABLE",
    merge_state_status: str = "CLEAN",
    total_count: int | None = None,
    comments: list[dict[str, Any]] | None = None,
    reviews: list[dict[str, Any]] | None = None,
    comments_total: int | None = None,
    reviews_total: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    edits_total: int | None = None,
) -> dict[str, Any]:
    thread_nodes = threads or []
    comment_nodes = comments or []
    review_nodes = reviews or []
    edit_nodes = edits or []
    for index, thread in enumerate(thread_nodes):
        thread.setdefault("id", f"thread-{index}")
    head_repo: dict[str, Any] = {"id": "R_head", "nameWithOwner": head_repository}
    if repository_pushed_at is not None:
        # The query no longer asks for it. A page that carries it anyway is the repository's last
        # push to ANY branch, which the floor must ignore.
        head_repo["pushedAt"] = repository_pushed_at
    ready_nodes = [] if ready_for_review_at is None else [{"createdAt": ready_for_review_at}]
    pull_request: dict[str, Any] = {
        "id": "PR_5",
        "state": "OPEN",
        "isDraft": False,
        "headRefOid": head,
        "headRefName": head_ref_name,
        "mergeable": mergeable,
        "mergeStateStatus": merge_state_status,
        "createdAt": pr_created_at,
        "updatedAt": pr_updated_at,
        "userContentEdits": {
            "totalCount": len(edit_nodes) if edits_total is None else edits_total,
            "nodes": edit_nodes,
        },
        "comments": {
            "totalCount": len(comment_nodes) if comments_total is None else comments_total,
            "nodes": comment_nodes,
        },
        "reviews": {
            "totalCount": len(review_nodes) if reviews_total is None else reviews_total,
            "nodes": review_nodes,
        },
        "headRepository": head_repo,
        "headRef": {"target": {"oid": head}},
        "readyForReview": {"nodes": ready_nodes},
    }
    if cross_referenced_at is not None:
        # Nor this: the timeline connection's updatedAt, which moves when ANOTHER PR or issue
        # references this one.
        pull_request["timelineItems"] = {"updatedAt": cross_referenced_at}
    return {
        "data": {
            "repository": {
                "pullRequest": {
                    **pull_request,
                    "commits": {
                        "nodes": [
                            {
                                "commit": {
                                    "oid": head,
                                    "statusCheckRollup": {"state": check_state},
                                    "status": {
                                        "context": (
                                            None if gate_state is None else {"state": gate_state}
                                        )
                                    },
                                }
                            }
                        ]
                    },
                    "reviewThreads": {
                        "totalCount": len(thread_nodes) if total_count is None else total_count,
                        "nodes": thread_nodes,
                        "pageInfo": {"hasNextPage": has_next, "endCursor": cursor},
                    },
                }
            }
        }
    }


BOT = {"__typename": "Bot"}
PERSON = {"__typename": "User"}


def _comment(at: str, *, author: dict[str, Any] | None = PERSON, edited: str | None = None):
    return {"author": author, "createdAt": at, "updatedAt": edited or at}


def _review(at: str | None, *, author: dict[str, Any] | None = PERSON, edited: str | None = None):
    return {"author": author, "submittedAt": at, "updatedAt": edited or at}


def _edit(at: str, *, editor: dict[str, Any] | None = PERSON):
    return {"editedAt": at, "editor": editor}


def _activity(
    *,
    after: str = HEAD,
    timestamp: str = "1970-01-01T00:16:40Z",
    activity_type: str = "push",
    ref: str = "refs/heads/feature",
) -> list[dict[str, Any]]:
    """One entry of GET /repos/{owner}/{repo}/activity, as GitHub lists it."""
    return [
        {
            "id": 1,
            "node_id": "RA_1",
            "before": "0" * 40,
            "after": after,
            "ref": ref,
            "timestamp": timestamp,
            "activity_type": activity_type,
            "actor": {"login": "stranske"},
        }
    ]


def _cmd_page(cmd: list[str]) -> int:
    for index in range(len(cmd) - 1):
        if cmd[index] == "-f" and cmd[index + 1].startswith("page="):
            return int(cmd[index + 1].split("=", 1)[1])
    return 1


def _runner(
    *pages: dict[str, Any],
    activity: Any = None,
    activity_rc: int = 0,
    activity_stdout: str | None = None,
    calls: list[list[str]] | None = None,
    gate_runs: Any | None = None,
    gate_run_pages: list[Any] | None = None,
    gate_runs_rc: int = 0,
    gate_runs_stderr: str = "",
    actions_permissions: dict[str, Any] | None = None,
    gate_workflow: dict[str, Any] | None = None,
    gate_workflow_rc: int = 0,
    workflows_pages: list[dict[str, Any]] | None = None,
):
    remaining = list(pages)
    entries = _activity() if activity is None else activity
    default_runs = {"workflow_runs": []}
    permissions = actions_permissions if actions_permissions is not None else {"enabled": True}
    workflow = gate_workflow if gate_workflow is not None else {"id": 1, "path": gate.GATE_WORKFLOW}
    if gate_run_pages is None:
        gate_run_pages = [gate_runs if gate_runs is not None else default_runs]
    run_page_queue = list(gate_run_pages)
    workflow_pages = list(
        workflows_pages
        if workflows_pages is not None
        else [{"workflows": [{"id": 9, "path": ".github/workflows/ci.yml"}]}]
    )
    fail_gate_runs_once = gate_runs_rc != 0

    def run(cmd, capture_output=True, text=True):
        if calls is not None:
            calls.append(cmd)
        if cmd[:3] == ["gh", "api", "graphql"]:
            return subprocess.CompletedProcess(
                cmd, 0, stdout=json.dumps(remaining.pop(0)), stderr=""
            )
        if cmd[:4] == ["gh", "api", "-X", "GET"] and cmd[4].endswith("/activity"):
            stdout = json.dumps(entries) if activity_stdout is None else activity_stdout
            return subprocess.CompletedProcess(cmd, activity_rc, stdout=stdout, stderr="")
        if len(cmd) >= 5 and cmd[4].endswith(f"/actions/workflows/{gate.GATE_WORKFLOW}/runs"):
            nonlocal fail_gate_runs_once
            if fail_gate_runs_once:
                fail_gate_runs_once = False
                return subprocess.CompletedProcess(
                    cmd, gate_runs_rc, stdout="", stderr=gate_runs_stderr
                )
            if not run_page_queue:
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps(default_runs), stderr=""
                )
            spec = run_page_queue.pop(0)
            if isinstance(spec, tuple):
                rc, stderr, payload = spec
                stdout = "" if payload is None else json.dumps(payload)
                return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(spec), stderr="")
        if len(cmd) >= 5 and cmd[4].endswith("/actions/permissions"):
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(permissions), stderr="")
        if len(cmd) >= 5 and cmd[4] == "repos/o/r/actions/workflows":
            page = _cmd_page(cmd)
            index = page - 1
            if index >= len(workflow_pages):
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"workflows": []}), stderr=""
                )
            spec = workflow_pages[index]
            if isinstance(spec, tuple):
                rc, stderr, payload = spec
                stdout = "" if payload is None else json.dumps(payload)
                return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(spec), stderr="")
        if len(cmd) >= 5 and cmd[4].endswith(f"/actions/workflows/{gate.GATE_WORKFLOW}"):
            if gate_workflow_rc != 0:
                return subprocess.CompletedProcess(
                    cmd, gate_workflow_rc, stdout='{"message":"Not Found"}', stderr=""
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(workflow), stderr="")
        raise AssertionError(f"unexpected gh command: {cmd}")

    return run


def _epoch(iso: str) -> float:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()


def test_incident_shape_blocks_active_review_thread() -> None:
    calls: list[list[str]] = []
    result = gate.snapshot(
        "o/r#391",
        expected_head=HEAD,
        run_fn=_runner(_page(threads=[{"isResolved": False, "isOutdated": False}]), calls=calls),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert result["active_threads"] == 1
    # Blocked before the floor, so the head ref's activity is never read.
    assert [cmd[:3] for cmd in calls] == [["gh", "api", "graphql"]]


def test_reads_every_page_before_allowing_merge() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(has_next=True, cursor="page-2", total_count=1),
            _page(
                threads=[{"isResolved": False, "isOutdated": False}],
                total_count=1,
            ),
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert result["active_threads"] == 1


def test_partial_graphql_response_fails_closed() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner({**_page(), "errors": [{"message": "timeout"}]}),
        now_fn=lambda: NOW,
    )

    assert result == {"blocked": True, "reason": "review-thread GraphQL errors: timeout"}


def test_graphql_retries_transient_gh_failure_once() -> None:
    attempts = {"n": 0}
    slept: list[float] = []

    def run(cmd, capture_output=True, text=True):
        if cmd[:3] == ["gh", "api", "graphql"]:
            attempts["n"] += 1
            if attempts["n"] == 1:
                return subprocess.CompletedProcess(
                    cmd, 1, stdout="", stderr="gh: API rate limit already exceeded for user ID 1"
                )
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(_page()), stderr="")
        stdout = json.dumps(_activity())
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=run,
        sleep_fn=lambda seconds: slept.append(seconds),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is False
    assert attempts["n"] == 2
    assert slept == [1.0]


def test_graphql_non_transient_failure_surfaces_stderr() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=lambda cmd, capture_output=True, text=True: subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr="gh: Could not resolve to a Repository with the name 'o/r'"
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert result["reason"].startswith("review-thread GraphQL query failed:")
    assert "Could not resolve to a Repository" in result["reason"]


def test_incomplete_pagination_fails_closed() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(has_next=True, cursor=None)),
        now_fn=lambda: NOW,
    )

    assert result == {"blocked": True, "reason": "review-thread pagination is incomplete"}


def test_non_boolean_pagination_flag_fails_closed() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(has_next="false")),
        now_fn=lambda: NOW,
    )

    assert result == {"blocked": True, "reason": "review-thread pagination is malformed"}


def test_merge_fact_drift_across_pages_fails_closed() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(has_next=True, cursor="page-2", check_state="SUCCESS"),
            _page(check_state="FAILURE"),
        ),
        now_fn=lambda: NOW,
    )

    assert result == {
        "blocked": True,
        "reason": "merge facts changed during review-thread pagination",
    }


def test_review_floor_blocks_at_419_seconds_and_passes_at_420() -> None:
    page = _page()
    blocked = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(page),
        now_fn=lambda: 1_419.0,
    )
    allowed = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(page),
        now_fn=lambda: 1_420.0,
    )

    assert blocked["blocked"] is True
    assert "1s remaining" in blocked["reason"]
    assert allowed["blocked"] is False


def test_review_floor_uses_latest_supported_timestamp() -> None:
    page = _page(
        pr_created_at="1970-01-01T00:10:00Z",
        pr_updated_at="1970-01-01T00:20:00Z",
        ready_for_review_at="1970-01-01T00:25:00Z",
    )
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(page, activity=_activity(timestamp="1970-01-01T00:30:00Z")),
        now_fn=lambda: 2_220.0,
    )

    assert result["blocked"] is False
    assert result["review_not_before"] == 1_800.0
    assert result["review_anchor"] == gate.HEAD_REF_MOVED


def test_unrelated_branch_push_does_not_reset_the_floor() -> None:
    """stranske/Orchestrator#439, 2026-10-04: its head ref was created at 19:33:55Z and never moved
    again; the PR last changed at 19:40:32Z. Other sessions pushed OTHER branches at 19:43:27,
    19:44:36, 19:45:12, 19:51:32 and 19:55:24Z, and the repository-wide anchor read each of them as
    this PR's: the attempt that measured 189s (19:48:21Z, after the 19:45:12Z push) was blocked
    with 231s left. Its own floor had passed at 19:47:32Z."""
    page = _page(
        pr_created_at="2026-10-04T19:34:35Z",
        pr_updated_at="2026-10-04T19:40:32Z",
        comments=[_comment("2026-10-04T19:40:32Z")],
        repository_pushed_at="2026-10-04T19:45:12Z",
    )
    result = gate.snapshot(
        "stranske/Orchestrator#439",
        expected_head=HEAD,
        run_fn=_runner(
            page,
            activity=_activity(timestamp="2026-10-04T19:33:55Z", activity_type="branch_creation"),
        ),
        now_fn=lambda: _epoch("2026-10-04T19:48:21Z"),
    )

    assert result["blocked"] is False, result
    assert result["review_anchor"] == gate.NON_BOT_ACTIVITY
    assert result["review_anchor_at"] == "2026-10-04T19:40:32Z"
    assert result["review_age_seconds"] == 469.0
    assert "2026-10-04T19:45:12Z" not in result["review_anchors"].values()


def test_a_cross_reference_from_another_pr_does_not_reset_the_floor() -> None:
    """2026-10-04 22:14:44Z: PR #447's body cited #411, #439 and #404, and that moved each one's
    timeline-connection updatedAt while their own updatedAt stayed put (#411's at 14:28:38Z). Read
    as an anchor, every PR that cites another re-arms its floor for 420 seconds."""
    page = _page(
        pr_created_at="2026-10-04T13:00:00Z",
        pr_updated_at="2026-10-04T14:28:38Z",
        reviews=[_review("2026-10-04T14:28:38Z")],
        cross_referenced_at="2026-10-04T22:14:44Z",
    )
    result = gate.snapshot(
        "stranske/Orchestrator#411",
        expected_head=HEAD,
        run_fn=_runner(page, activity=_activity(timestamp="2026-10-04T13:05:00Z")),
        now_fn=lambda: _epoch("2026-10-04T22:16:00Z"),
    )

    assert result["blocked"] is False, result
    assert result["review_anchor"] == gate.NON_BOT_ACTIVITY
    assert "2026-10-04T22:14:44Z" not in result["review_anchors"].values()


def test_marking_the_pr_ready_for_review_resets_the_floor() -> None:
    """A draft is first reviewable when it is marked ready, so that event holds the floor itself,
    whether or not GitHub also moves the PR's updatedAt for it."""
    page = _page(
        pr_created_at="2026-10-04T19:20:00Z",
        pr_updated_at="2026-10-04T19:30:00Z",
        ready_for_review_at="2026-10-04T19:45:00Z",
    )
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(page, activity=_activity(timestamp="2026-10-04T19:25:00Z")),
        now_fn=lambda: _epoch("2026-10-04T19:48:21Z"),
    )

    assert result["blocked"] is True
    assert result["reason"] == (
        "exact-head review floor has 219s remaining "
        "(reset by ready_for_review_at at 2026-10-04T19:45:00Z)"
    )


@pytest.mark.parametrize(
    "ready",
    [None, {"nodes": None}, {"nodes": [{}]}, {"nodes": [{"createdAt": "x"}, {"createdAt": "y"}]}],
    ids=["no-connection", "no-nodes", "no-time", "two-events"],
)
def test_malformed_ready_for_review_evidence_fails_closed(ready: Any) -> None:
    page = _page()
    page["data"]["repository"]["pullRequest"]["readyForReview"] = ready
    result = gate.snapshot("o/r#5", expected_head=HEAD, run_fn=_runner(page), now_fn=lambda: NOW)

    assert result == {"blocked": True, "reason": "review-thread state is unknown or malformed"}


def test_a_push_to_this_prs_own_head_resets_the_floor() -> None:
    """The head move alone holds the floor: it does not rely on GitHub also bumping updatedAt."""
    page = _page(
        pr_created_at="2026-10-04T19:34:35Z",
        pr_updated_at="2026-10-04T19:40:32Z",
    )
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(page, activity=_activity(timestamp="2026-10-04T19:46:41Z")),
        now_fn=lambda: _epoch("2026-10-04T19:48:21Z"),
    )

    assert result["blocked"] is True
    assert result["reason"] == (
        "exact-head review floor has 320s remaining "
        "(reset by head_ref_moved_at at 2026-10-04T19:46:41Z)"
    )
    assert result["review_floor_remaining_seconds"] == 320.0
    assert result["review_anchor"] == gate.HEAD_REF_MOVED
    assert result["head_ref_activity"] == "push"


def test_drained_floor_reports_zero_remaining_beside_its_anchor() -> None:
    """What the gate says at zero: a pass that names the anchor and reports 0 seconds remaining."""
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page()),
        now_fn=lambda: 1_000.0 + gate.REVIEW_FLOOR_SECONDS,
    )

    assert result["blocked"] is False and result["reason"] is None
    assert result["review_floor_remaining_seconds"] == 0.0
    assert result["review_age_seconds"] == float(gate.REVIEW_FLOOR_SECONDS)
    assert result["review_anchor"] == gate.HEAD_REF_MOVED
    # A PR that was never a draft has no ready-for-review anchor, and one nobody has commented on
    # has no non-bot activity: answers, not unknowns. Its updatedAt is reported, never an anchor.
    assert set(result["review_anchors"]) == {gate.HEAD_REF_MOVED, "pr_created_at"}
    assert result["review_ignored"] == {"pr_updated_at": "1970-01-01T00:03:20Z"}
    assert result["activity_window_complete"] is True


def _pr_1782_page(**overrides: Any) -> dict[str, Any]:
    """stranske/Orchestrator#1782 at head 42870372 on 2026-12-13, as GitHub listed it."""
    fields: dict[str, Any] = {
        "pr_created_at": "2026-12-13T00:51:00Z",
        "pr_updated_at": "2026-12-13T02:15:50Z",
        "comments": [
            _comment("2026-12-13T00:56:29Z", author=BOT, edited="2026-12-13T02:10:43Z"),
            _comment("2026-12-13T01:06:45Z", author=BOT, edited="2026-12-13T02:15:10Z"),
            _comment("2026-12-13T01:07:36Z", author=BOT, edited="2026-12-13T02:15:50Z"),
        ],
        "reviews": [
            _review("2026-12-13T01:02:45Z", author=BOT, edited="2026-12-13T01:02:46Z"),
            _review("2026-12-13T01:10:03Z"),
            _review("2026-12-13T01:10:09Z"),
            _review("2026-12-13T01:11:24Z", author=BOT),
            _review("2026-12-13T01:16:16Z"),
            _review("2026-12-13T01:17:09Z", author=BOT),
            _review("2026-12-13T01:24:37Z"),
        ],
        "edits": [
            _edit("2026-12-13T01:24:47Z"),
            _edit("2026-12-13T01:16:26Z"),
            _edit("2026-12-13T00:55:18Z"),
        ],
    }
    fields.update(overrides)
    return _page(**fields)


def test_bot_edits_after_green_ci_do_not_reset_the_floor() -> None:
    """stranske/Orchestrator#1782, 2026-12-13: the head moved at 02:09:33Z, CI went green, and the
    gate-summary and followups bots edited their comments at 02:15:10Z and 02:15:50Z. The PR's
    updatedAt followed them, and as an anchor it held the merge until 02:22:50Z, 13 minutes after
    the push. Main took a non-exempt merge at 02:15:10Z and 02:21:09Z, and the PR lost the cycle.
    Its own floor ran from the push and passed at 02:16:33Z."""
    result = gate.snapshot(
        "stranske/Orchestrator#1782",
        expected_head=HEAD,
        run_fn=_runner(_pr_1782_page(), activity=_activity(timestamp="2026-12-13T02:09:33Z")),
        now_fn=lambda: _epoch("2026-12-13T02:16:40Z"),
    )

    assert result["blocked"] is False, result
    assert result["review_anchor"] == gate.HEAD_REF_MOVED
    assert result["review_age_seconds"] == 427.0
    assert result["review_anchors"][gate.NON_BOT_ACTIVITY] == "2026-12-13T01:24:47Z"
    assert result["review_anchors"][gate.REVIEW_SUBMITTED] == "2026-12-13T01:24:37Z"
    assert result["review_ignored"] == {
        "pr_updated_at": "2026-12-13T02:15:50Z",
        "latest_bot_activity_at": "2026-12-13T02:15:50Z",
    }


@pytest.mark.parametrize(
    ("change", "at"),
    [
        ({"comments": [_comment("2026-12-13T02:14:00Z")]}, "2026-12-13T02:14:00Z"),
        (
            {"comments": [_comment("2026-12-13T01:00:00Z", edited="2026-12-13T02:14:00Z")]},
            "2026-12-13T02:14:00Z",
        ),
        ({"reviews": [_review("2026-12-13T02:14:00Z")]}, "2026-12-13T02:14:00Z"),
        ({"reviews": [_review(None, edited="2026-12-13T02:14:00Z")]}, "2026-12-13T02:14:00Z"),
        ({"comments": [_comment("2026-12-13T02:14:00Z", author=None)]}, "2026-12-13T02:14:00Z"),
        ({"edits": [_edit("2026-12-13T02:14:00Z")]}, "2026-12-13T02:14:00Z"),
        (
            {
                "edits": [
                    _edit("2026-12-13T02:14:45Z", editor=BOT),
                    _edit("2026-12-13T02:14:00Z"),
                ]
            },
            "2026-12-13T02:14:00Z",
        ),
    ],
    ids=[
        "comment",
        "comment-edit",
        "thread-reply",
        "pending-review",
        "deleted-author",
        "body-edit",
        "body-edit-then-bot-edit",
    ],
)
def test_non_bot_activity_after_the_push_still_resets_the_floor(
    change: dict[str, Any], at: str
) -> None:
    """A person's or an agent's comment, reply or edit is what the review bots answer, so it holds
    the floor as before. A deleted author counts as a person."""
    page = _pr_1782_page(**change)
    result = gate.snapshot(
        "stranske/Orchestrator#1782",
        expected_head=HEAD,
        run_fn=_runner(page, activity=_activity(timestamp="2026-12-13T02:09:33Z")),
        now_fn=lambda: _epoch("2026-12-13T02:16:40Z"),
    )

    assert result["blocked"] is True
    assert result["reason"] == (
        f"exact-head review floor has 260s remaining (reset by {gate.NON_BOT_ACTIVITY} at {at})"
    )


def test_a_bot_review_resets_the_floor_but_a_bot_body_edit_does_not() -> None:
    """A thread reply is a review, and hosted agents reply as bots, so any review submission holds
    the floor. A bot's edit of the PR body, like its comment edits, does not."""
    review = _pr_1782_page(reviews=[_review("2026-12-13T02:14:00Z", author=BOT)])
    body = _pr_1782_page(edits=[_edit("2026-12-13T02:14:30Z", editor=BOT)])
    results = [
        gate.snapshot(
            "stranske/Orchestrator#1782",
            expected_head=HEAD,
            run_fn=_runner(page, activity=_activity(timestamp="2026-12-13T02:09:33Z")),
            now_fn=lambda: _epoch("2026-12-13T02:16:40Z"),
        )
        for page in (review, body)
    ]

    assert results[0]["reason"] == (
        "exact-head review floor has 260s remaining "
        f"(reset by {gate.REVIEW_SUBMITTED} at 2026-12-13T02:14:00Z)"
    )
    assert results[1]["blocked"] is False, results[1]
    # The person's latest activity stays the anchor (a review at 01:24:37); the bot's edit is ignored.
    assert results[1]["review_anchors"][gate.NON_BOT_ACTIVITY] == "2026-12-13T01:24:37Z"
    assert results[1]["review_ignored"]["latest_bot_activity_at"] == "2026-12-13T02:15:50Z"


@pytest.mark.parametrize("connection", ["comments", "reviews", "edits"])
def test_an_activity_page_that_is_not_complete_falls_back_to_updated_at(connection: str) -> None:
    """With more comments or reviews than one page shows, the latest person's activity may be off
    the page, so the floor counts from updatedAt again and says why."""
    page = _pr_1782_page(**{f"{connection}_total": 101})
    result = gate.snapshot(
        "stranske/Orchestrator#1782",
        expected_head=HEAD,
        run_fn=_runner(page, activity=_activity(timestamp="2026-12-13T02:09:33Z")),
        now_fn=lambda: _epoch("2026-12-13T02:16:40Z"),
    )

    assert result["blocked"] is True
    assert result["reason"] == (
        "exact-head review floor has 370s remaining (reset by pr_updated_at at 2026-12-13T02:15:50Z)"
    )
    assert result["activity_window_complete"] is False
    assert "pr_updated_at" not in result["review_ignored"]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda pr: pr.pop("comments"),
        lambda pr: pr.update(reviews={"totalCount": 1}),
        lambda pr: pr.update(comments={"totalCount": True, "nodes": []}),
        lambda pr: pr["comments"]["nodes"].append("x"),
        lambda pr: pr["comments"]["nodes"].append({"author": BOT, "createdAt": "x"}),
        lambda pr: pr["reviews"]["nodes"].append(
            {"author": "bot", "submittedAt": None, "updatedAt": "2026-12-13T02:00:00Z"}
        ),
        lambda pr: pr["userContentEdits"]["nodes"].append({"editedAt": "yesterday"}),
        lambda pr: pr.pop("userContentEdits"),
    ],
    ids=[
        "no-comments",
        "no-review-nodes",
        "bool-total",
        "node-not-object",
        "bad-time",
        "author-not-object",
        "bad-edit-time",
        "no-edit-history",
    ],
)
def test_malformed_activity_evidence_fails_closed(mutate) -> None:
    page = _pr_1782_page()
    mutate(page["data"]["repository"]["pullRequest"])
    result = gate.snapshot("o/r#5", expected_head=HEAD, run_fn=_runner(page), now_fn=lambda: NOW)

    assert result == {"blocked": True, "reason": "review-thread state is unknown or malformed"}


def test_head_ref_activity_is_read_for_the_head_repository_and_ref() -> None:
    calls: list[list[str]] = []
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(head_repository="fork-owner/r", head_ref_name="claude/fix-floor"),
            activity=_activity(ref="refs/heads/claude/fix-floor"),
            calls=calls,
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is False, result
    activity_calls = [cmd for cmd in calls if cmd[:3] != ["gh", "api", "graphql"]]
    assert len(activity_calls) == 1
    cmd = activity_calls[0]
    assert cmd[4] == "repos/fork-owner/r/activity"
    assert "ref=refs/heads/claude/fix-floor" in cmd
    assert "per_page=1" in cmd and "direction=desc" in cmd


def test_head_ref_moved_to_another_commit_blocks() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(), activity=_activity(after="b" * 40, activity_type="force_push")),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert result["reason"] == (
        "refs/heads/feature last moved to bbbbbbbbbbbb (force_push at 1970-01-01T00:16:40Z), "
        "not to the expected head aaaaaaaaaaaa"
    )


def test_no_recorded_head_ref_move_blocks_and_names_its_drain() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(), activity=[]),
        now_fn=lambda: NOW,
    )

    assert result == {
        "blocked": True,
        "reason": (
            "the activity log records no move of refs/heads/feature to aaaaaaaaaaaa; "
            "a push to the head records one"
        ),
    }


def test_unreadable_head_ref_activity_blocks() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(), activity_rc=1, activity_stdout=""),
        now_fn=lambda: NOW,
    )

    assert result == {
        "blocked": True,
        "reason": "the head ref's activity could not be read (refs/heads/feature)",
    }


@pytest.mark.parametrize(
    "stdout",
    [
        "not json",
        json.dumps({"message": "Not Found"}),
        json.dumps(_activity(ref="refs/heads/main")),
        json.dumps(_activity(timestamp="")),
        json.dumps([{**_activity()[0], "after": None}]),
        json.dumps(["entry"]),
    ],
    ids=["not-json", "not-a-list", "another-ref", "no-timestamp", "no-after", "not-an-object"],
)
def test_malformed_head_ref_activity_blocks(stdout: str) -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(), activity_stdout=stdout),
        now_fn=lambda: NOW,
    )

    assert result == {
        "blocked": True,
        "reason": "the head ref's activity is malformed (refs/heads/feature)",
    }


def test_missing_pr_timestamp_fails_closed() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(pr_updated_at=None)),
        now_fn=lambda: NOW,
    )

    assert result == {"blocked": True, "reason": "review-thread state is unknown or malformed"}


def test_missing_head_ref_name_fails_closed() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(head_ref_name="")),
        now_fn=lambda: NOW,
    )

    assert result == {"blocked": True, "reason": "review-thread state is unknown or malformed"}


def test_non_success_exact_head_checks_fail_closed() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(check_state="FAILURE")),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "FAILURE" in result["reason"]


def test_expected_head_drift_fails_closed() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(head="b" * 40)),
        now_fn=lambda: NOW,
    )

    assert result == {"blocked": True, "reason": "observed head changed"}


def test_graphql_null_stdout_fails_closed() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=lambda cmd, capture_output=True, text=True: subprocess.CompletedProcess(
            cmd, 1, stdout="null", stderr="rate limit"
        ),
        sleep_fn=lambda seconds: None,
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert result["reason"].startswith("review-thread GraphQL query failed")


def _gate_run(
    *,
    run_id: int,
    head_sha: str = HEAD,
    conclusion: str | None = "success",
    status: str = "completed",
    event: str = "pull_request",
    created_at: str = "2026-12-27T12:00:00Z",
) -> dict[str, Any]:
    return {
        "id": run_id,
        "head_sha": head_sha,
        "status": status,
        "conclusion": conclusion,
        "event": event,
        "created_at": created_at,
    }


def test_success_rollup_without_a_gate_blocks() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            actions_permissions={"enabled": True},
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "Gate" in result["reason"]


def test_green_gate_run_counts_when_its_status_was_lost() -> None:
    allowed = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": [_gate_run(run_id=9001)]},
        ),
        now_fn=lambda: NOW,
    )
    blocked = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": [_gate_run(run_id=9002, head_sha="b" * 40)]},
        ),
        now_fn=lambda: NOW,
    )

    assert allowed["blocked"] is False, allowed
    assert allowed["gate"] == "run 9001"
    assert blocked["blocked"] is True
    assert "Gate" in blocked["reason"]


def test_repository_with_actions_off_is_not_blocked_by_the_gate_rule() -> None:
    calls: list[list[str]] = []
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            actions_permissions={"enabled": False},
            calls=calls,
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is False, result
    assert result["gate"] == "actions-off"
    assert not any(
        len(cmd) >= 5 and cmd[4].endswith(f"/actions/workflows/{gate.GATE_WORKFLOW}")
        for cmd in calls
    )


def test_unreadable_gate_blocks() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(gate_state=None), gate_runs_rc=1, gate_runs={"workflow_runs": []}),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "could not be read" in result["reason"]


def test_missing_gate_workflow_when_runs_endpoint_404_is_exempt() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs_rc=1,
            gate_runs_stderr='{"message":"Not Found"}',
            gate_workflow_rc=1,
            workflows_pages=[{"workflows": [{"id": 9, "path": ".github/workflows/ci.yml"}]}],
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is False, result
    assert result["gate"] == "no-gate-workflow"


def test_newest_eligible_gate_run_on_a_later_runs_page_allows() -> None:
    filler = [
        _gate_run(
            run_id=index,
            conclusion="failure",
            created_at=f"2026-12-27T10:{index:02d}:00Z",
        )
        for index in range(30)
    ]
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_run_pages=[
                {"workflow_runs": filler},
                {"workflow_runs": [_gate_run(run_id=9003, created_at="2026-12-27T13:00:00Z")]},
            ],
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is False, result
    assert result["gate"] == "run 9003"


def test_failed_later_runs_page_blocks() -> None:
    filler = [_gate_run(run_id=index, conclusion="failure") for index in range(30)]
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_run_pages=[
                {"workflow_runs": filler},
                (1, "HTTP 502", {"workflow_runs": []}),
            ],
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "could not be read" in result["reason"]


def test_runs_404_with_present_gate_workflow_metadata_blocks() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs_rc=1,
            gate_runs_stderr='{"message":"Not Found"}',
            gate_workflow={"id": 1, "path": gate.GATE_WORKFLOW},
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "could not be read" in result["reason"]


def test_unconfirmed_gate_workflow_absence_blocks() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            gate_workflow_rc=1,
            workflows_pages=[(1, "HTTP 502", None)],
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "could not be read" in result["reason"]


def test_malformed_gate_workflow_response_blocks() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            gate_workflow={},
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "malformed workflow response" in result["reason"]


def test_invalid_gate_run_id_blocks() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={
                "workflow_runs": [{**_gate_run(run_id=1), "id": "invalid"}],
            },
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "malformed run id" in result["reason"]


def test_runs_short_page_with_higher_total_count_blocks() -> None:
    run_payload = {"total_count": 2, "workflow_runs": [_gate_run(run_id=1)]}
    runs, status = gate._collect_paginated_gate_runs(
        "o/r",
        expected_head=HEAD,
        run_fn=_runner(_page(gate_state=None), gate_runs=run_payload),
    )
    assert len(runs) == 1
    assert status == "incomplete runs pagination"

    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(_page(gate_state=None), gate_runs=run_payload),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "incomplete runs pagination" in result["reason"]


@pytest.mark.parametrize(
    "bad_total",
    [True, False, -1, "1", None],
    ids=["true", "false", "negative", "string", "none"],
)
def test_runs_malformed_total_count_blocks(bad_total: Any) -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"total_count": bad_total, "workflow_runs": [_gate_run(run_id=1)]},
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "malformed runs response" in result["reason"]


def test_runs_total_count_changing_across_pages_blocks() -> None:
    filler = [_gate_run(run_id=index, conclusion="failure") for index in range(30)]
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_run_pages=[
                {"total_count": 31, "workflow_runs": filler},
                {"total_count": 32, "workflow_runs": [_gate_run(run_id=9003)]},
            ],
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "runs count changed during pagination" in result["reason"]


def test_non_dict_gate_run_entry_blocks() -> None:
    eligible, err = gate._eligible_gate_runs(["not-a-dict"], expected_head=HEAD)
    assert eligible == []
    assert err == "malformed runs response"

    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": ["not-a-dict"]},
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "malformed runs response" in result["reason"]


@pytest.mark.parametrize(
    "bad_entry",
    [
        "not-a-dict",
        {"id": 9},
        {"id": 9, "path": 123},
        {"id": 9, "path": ""},
        {"id": 9, "path": "   "},
    ],
    ids=["non-dict", "missing-path", "non-string-path", "empty-path", "whitespace-path"],
)
def test_malformed_workflow_inventory_entry_blocks(bad_entry: Any) -> None:
    inventory_pages = [{"workflows": [bad_entry]}]
    present, err = gate._workflow_inventory_lists_gate(
        "o/r",
        _runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            gate_workflow_rc=1,
            workflows_pages=inventory_pages,
        ),
    )
    assert (present, err) == (None, "malformed workflow inventory")

    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            gate_workflow_rc=1,
            workflows_pages=inventory_pages,
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "malformed workflow inventory" in result["reason"]


@pytest.mark.parametrize(
    "bad_total",
    [True, False, -1, "1", None],
    ids=["true", "false", "negative", "string", "none"],
)
def test_workflow_inventory_malformed_total_count_blocks(bad_total: Any) -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            gate_workflow_rc=1,
            workflows_pages=[
                {
                    "total_count": bad_total,
                    "workflows": [{"id": 9, "path": ".github/workflows/ci.yml"}],
                }
            ],
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "malformed workflow inventory" in result["reason"]


def test_workflow_inventory_short_page_with_higher_total_count_blocks() -> None:
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            gate_workflow_rc=1,
            workflows_pages=[
                {
                    "total_count": 2,
                    "workflows": [{"id": 9, "path": ".github/workflows/ci.yml"}],
                }
            ],
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "incomplete workflow inventory" in result["reason"]


def test_workflow_inventory_total_count_changing_across_pages_blocks() -> None:
    page1_workflows = [
        {"id": index, "path": f".github/workflows/wf-{index}.yml"} for index in range(100)
    ]
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            gate_workflow_rc=1,
            workflows_pages=[
                {"total_count": 101, "workflows": page1_workflows},
                {
                    "total_count": 102,
                    "workflows": [{"id": 101, "path": ".github/workflows/ci.yml"}],
                },
            ],
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "workflow inventory count changed during pagination" in result["reason"]


def test_multipage_workflow_inventory_finds_gate_on_page_2_and_blocks() -> None:
    page1_workflows = [
        {"id": index, "path": f".github/workflows/wf-{index}.yml"} for index in range(100)
    ]
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            gate_workflow_rc=1,
            workflows_pages=[
                {"total_count": 101, "workflows": page1_workflows},
                {
                    "total_count": 101,
                    "workflows": [{"id": 101, "path": ".github/workflows/pr-00-gate.yml"}],
                },
            ],
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert "no qualifying workflow run" in result["reason"]


def test_multipage_workflow_inventory_confirms_absence_across_2_pages() -> None:
    page1_workflows = [
        {"id": index, "path": f".github/workflows/wf-{index}.yml"} for index in range(100)
    ]
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": []},
            gate_workflow_rc=1,
            workflows_pages=[
                {"total_count": 101, "workflows": page1_workflows},
                {
                    "total_count": 101,
                    "workflows": [{"id": 101, "path": ".github/workflows/ci.yml"}],
                },
            ],
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is False, result
    assert result["gate"] == "no-gate-workflow"


@pytest.mark.parametrize(
    ("runs", "expect_blocked", "expect_fragment"),
    [
        (
            [_gate_run(run_id=1, status="in_progress", conclusion=None)],
            True,
            "pending",
        ),
        (
            [_gate_run(run_id=2, conclusion="failure")],
            True,
            "failure",
        ),
        (
            [_gate_run(run_id=3, event="workflow_dispatch")],
            True,
            "no qualifying workflow run",
        ),
        (
            [_gate_run(run_id=4, conclusion="skipped")],
            True,
            "no qualifying workflow run",
        ),
        (
            [
                _gate_run(
                    run_id=5,
                    conclusion="success",
                    created_at="2026-12-27T11:00:00Z",
                ),
                _gate_run(
                    run_id=6,
                    conclusion="failure",
                    created_at="2026-12-27T12:00:00Z",
                ),
            ],
            True,
            "concluded 'failure'",
        ),
        (
            [
                _gate_run(
                    run_id=7,
                    conclusion="success",
                    created_at="2026-12-27T12:00:00Z",
                ),
                _gate_run(
                    run_id=8,
                    conclusion="failure",
                    created_at="2026-12-27T11:00:00Z",
                ),
            ],
            False,
            "run 7",
        ),
        (
            [_gate_run(run_id=9, conclusion="neutral")],
            True,
            "concluded 'neutral'",
        ),
    ],
    ids=[
        "pending-run",
        "failed-run",
        "non-pull-request-event",
        "skipped-run-excluded",
        "newest-failed-run-wins",
        "newest-success-run-wins",
        "neutral-completed-run",
    ],
)
def test_gate_run_decision_branches(
    runs: list[dict[str, Any]],
    expect_blocked: bool,
    expect_fragment: str,
) -> None:
    normalized = [
        {**run, "created_at": run.get("created_at", "2026-12-27T12:00:00Z")} for run in runs
    ]
    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=_runner(
            _page(gate_state=None),
            gate_runs={"workflow_runs": normalized},
            actions_permissions={"enabled": True},
        ),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is expect_blocked, result
    if expect_blocked:
        assert expect_fragment in result["reason"]
    else:
        assert result.get("gate") == expect_fragment


def test_graphql_persistent_transient_failure_stops_after_retry_limit() -> None:
    attempts = {"n": 0}
    slept: list[float] = []

    def run(cmd, capture_output=True, text=True):
        attempts["n"] += 1
        return subprocess.CompletedProcess(
            cmd, 1, stdout="", stderr=f"gh: API rate limit exceeded (attempt {attempts['n']})"
        )

    result = gate.snapshot(
        "o/r#5",
        expected_head=HEAD,
        run_fn=run,
        sleep_fn=lambda seconds: slept.append(seconds),
        now_fn=lambda: NOW,
    )

    assert result["blocked"] is True
    assert attempts["n"] == 4
    assert slept == [1.0, 2.0, 4.0]
    assert "attempt 4" in result["reason"]
