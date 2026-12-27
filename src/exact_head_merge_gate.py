"""Fail-closed exact-head facts for terminal pull-request merges."""

from __future__ import annotations

import json
import math
import re
import subprocess
import time
from datetime import datetime, timezone
from typing import Any

import provision

REVIEW_FLOOR_SECONDS = 420
MAX_THREAD_PAGES = 100
_GRAPHQL_RETRY_ATTEMPTS = 4
_GRAPHQL_RETRY_BASE_S = 1.0
_TRANSIENT_GH_FAILURE = re.compile(
    r"(?i)(rate limit|error connecting to api\.github\.com|i/o timeout|connection (?:reset|refused)|"
    r"temporarily unavailable|\bHTTP 5\d\d\b|TLS handshake|curl: \(6\)|curl: \(7\)|curl: \(28\))"
)

# The review floor holds a merge until REVIEW_FLOOR_SECONDS have passed since THIS PR's latest event,
# so the review bots have had a whole floor to read the exact head. Its anchor is the latest of the
# PR's creation, its last update (comments, reviews and edits on it), the last time it was marked
# ready for review if it ever was, and the move of its head ref to the expected head (HEAD_REF_MOVED,
# read from the head repository's activity log, since GraphQL no longer supports
# `Commit.pushedDate`). Every one of them is about this PR alone. Until 2026-10-04 two were not:
# `headRepository.pushedAt` is the repository's last push to ANY branch, and the timeline
# connection's `updatedAt` moves whenever another PR or issue, in any repository, references this one
# (#447 re-stamped #411 and #439 at 22:14:44Z while neither PR changed). With several sessions and the
# keepalive bots pushing every few minutes, a 420-second quiet window existed in 20% of 19:00-21:00Z
# that day: #439 was blocked 4 times though its head never moved after the PR opened, and #437 19.
# Latched-gate answers. (1) The clock drains it, and only this PR's own events reset the anchor.
# (2) Nothing the gate forbids is needed for that: a PR goes quiet without merging. (3) The anchor
# measures this PR, and only this PR going quiet drains it; the repository-wide anchor measured every
# branch in the repository. (4) A drained floor reports `review_floor_remaining_seconds` 0 beside its
# anchor, and a blocked one names the anchor that reset it. A head move it cannot read blocks, and is
# never treated as an old one.
#
# 2026-12-13: the PR's own `updatedAt` is no longer an anchor either, because bots move it. A green CI
# run ends with the gate-summary and followups bots editing their comments on the PR, and each edit
# moved `updatedAt`, so the run the merge waits for re-armed the floor for 420 more seconds. On
# stranske/Orchestrator#1782 the head moved at 02:09:33Z, CI finished and the bots edited at 02:15:10Z
# and 02:15:50Z, and the floor held the merge until 02:22:50Z, about 13 minutes after the push instead
# of 7. Merges need main to stay put for that long (the fresh-base rule), and main took a non-exempt
# merge at 02:15:10Z and again at 02:21:09Z. The PR lost three such cycles in a row. In its place the
# floor counts two anchors. NON_BOT_ACTIVITY is the latest comment (posted or edited), review or PR
# body edit by any author that is not a GitHub `Bot`; a deleted author counts as a person. Body edits
# come from the edit history (`userContentEdits`), because the PR's `editor` names only the last
# editor, and a bot often edits the body within a minute of a person (9 of 40 PRs before
# 2026-12-13). REVIEW_SUBMITTED is the latest review submitted by ANY author, bots included: a thread
# reply is a review, and hosted agents reply as bots, so the bots get their window after a reply as
# before. CodeRabbit, the one bot that submits reviews here, does so about a minute after a push and
# did not review the guard's merges of main on #1782. Bot comments, their edits, bot body edits and
# `updatedAt` never reset the floor; they are reported in `review_ignored`. Labels, thread resolution,
# title edits and an edit of an inline review comment (a review's `updatedAt` does not move for it)
# do not reset it either: no review bot answers those, and an unresolved current thread blocks on its
# own. When the PR has more comments, reviews or body edits than one page shows, the latest
# non-bot one may be off the page, so the floor falls back to `updatedAt` (the old, longer anchor)
# and says so in `activity_window_complete`.
HEAD_REF_MOVED = "head_ref_moved_at"
NON_BOT_ACTIVITY = "last_non_bot_activity_at"
REVIEW_SUBMITTED = "last_review_at"
ACTIVITY_PAGE = 100
GATE_STATUS_CONTEXT = "Gate / gate"
GATE_WORKFLOW = "pr-00-gate.yml"
_GATE_WORKFLOW_PATH = f".github/workflows/{GATE_WORKFLOW}"
_GATE_RUNS_PER_PAGE = 30
_MAX_GATE_RUN_PAGES = 100
_WORKFLOWS_PER_PAGE = 100
_MAX_WORKFLOW_LIST_PAGES = 100
_GATE_PENDING_RUN_STATUSES = frozenset({"queued", "in_progress", "waiting", "requested", "pending"})

_QUERY_TEMPLATE = """
query($owner:String!,$name:String!,$number:Int!,$cursor:String){
 repository(owner:$owner,name:$name){pullRequest(number:$number){
  id state isDraft headRefOid headRefName mergeable mergeStateStatus createdAt updatedAt
  userContentEdits(first:%d){totalCount nodes{editedAt editor{__typename}}}
  comments(last:%d){totalCount nodes{author{__typename} createdAt updatedAt}}
  reviews(last:%d){totalCount nodes{author{__typename} submittedAt updatedAt}}
  headRepository{id nameWithOwner}
  headRef{target{oid}}
  readyForReview:timelineItems(last:1,itemTypes:[READY_FOR_REVIEW_EVENT]){
   nodes{... on ReadyForReviewEvent{createdAt}}
  }
  commits(last:1){nodes{commit{oid statusCheckRollup{state}
   status{context(name:"Gate / gate"){state}}}}}
  reviewThreads(first:100,after:$cursor){
   totalCount pageInfo{hasNextPage endCursor} nodes{id isResolved isOutdated}
  }
 }}
}
"""
QUERY = _QUERY_TEMPLATE.strip() % (ACTIVITY_PAGE, ACTIVITY_PAGE, ACTIVITY_PAGE)


def _snippet(text: str, *, limit: int = 200) -> str:
    collapsed = " ".join((text or "").split())
    return collapsed[:limit]


def _graphql_errors(doc: dict[str, Any]) -> str | None:
    errors = doc.get("errors")
    if not errors:
        return None
    if not isinstance(errors, list):
        return "unknown GraphQL error"
    parts: list[str] = []
    for item in errors:
        if isinstance(item, dict) and item.get("message"):
            parts.append(str(item["message"]))
        elif item is not None:
            parts.append(str(item))
    return "; ".join(parts) or "unknown GraphQL error"


def _graphql_failure_reason(
    res: subprocess.CompletedProcess[str], doc: dict[str, Any] | None
) -> str:
    if doc:
        messages = _graphql_errors(doc)
        if messages:
            return f"review-thread GraphQL errors: {_snippet(messages)}"
    if res.returncode != 0:
        detail = _snippet(res.stderr or res.stdout)
        return f"review-thread GraphQL query failed: {detail or 'non-zero exit'}"
    return "review-thread GraphQL query failed"


def _is_transient_gh_failure(res: subprocess.CompletedProcess[str]) -> bool:
    if res.returncode == 0:
        return False
    return bool(_TRANSIENT_GH_FAILURE.search(f"{res.stderr}\n{res.stdout}"))


def _run_graphql(
    cmd: list[str],
    run_fn,
    *,
    sleep_fn=time.sleep,
) -> subprocess.CompletedProcess[str]:
    last: subprocess.CompletedProcess[str] | None = None
    for attempt in range(_GRAPHQL_RETRY_ATTEMPTS):
        res = run_fn(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            return res
        last = res
        if attempt + 1 >= _GRAPHQL_RETRY_ATTEMPTS or not _is_transient_gh_failure(res):
            return res
        sleep_fn(_GRAPHQL_RETRY_BASE_S * (2**attempt))
    assert last is not None
    return last


def _timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        timestamp = parsed.astimezone(timezone.utc).timestamp()
        return timestamp if math.isfinite(timestamp) else None
    except ValueError:
        return None


def _merge_facts(pr: Any, *, expected_head: str) -> dict[str, Any]:
    if not isinstance(pr, dict):
        raise ValueError("malformed pull request")
    head_repo = pr.get("headRepository")
    head_ref = pr.get("headRef")
    ready = pr.get("readyForReview")
    if (
        not isinstance(head_repo, dict)
        or not isinstance(head_ref, dict)
        or not isinstance(ready, dict)
    ):
        raise ValueError("missing head or timeline evidence")
    try:
        commits = pr["commits"]["nodes"]
        commit = commits[0]["commit"]
        check_state = commit["statusCheckRollup"]["state"]
        gate_state: str | None = None
        status = commit.get("status")
        if isinstance(status, dict):
            context = status.get("context")
            if isinstance(context, dict) and isinstance(context.get("state"), str):
                gate_state = context["state"]
        head_target = head_ref["target"]["oid"]
    except (KeyError, TypeError, IndexError):
        raise ValueError("missing exact-head evidence") from None
    if not isinstance(commits, list) or len(commits) != 1 or not isinstance(commit, dict):
        raise ValueError("malformed exact-head evidence")

    # This PR's own timestamps; the head ref's move joins them in `snapshot`, from the activity log.
    # Never read: the head REPOSITORY's `pushedAt` (a push to any branch) and the timeline
    # connection's `updatedAt` (a reference from any other PR or issue). The PR's own `updatedAt` is
    # read, but anchors only when the activity page is incomplete (see NON_BOT_ACTIVITY).
    timestamps: dict[str, float] = {}
    for key, value in {
        "pr_created_at": pr.get("createdAt"),
        "pr_updated_at": pr.get("updatedAt"),
    }.items():
        parsed = _timestamp(value)
        if parsed is None:
            raise ValueError(f"{key} is unavailable")
        timestamps[key] = parsed
    pr_updated_at = timestamps.pop("pr_updated_at")
    activity = _activity(pr)
    ignored: dict[str, float] = {}
    if activity["complete"]:
        ignored["pr_updated_at"] = pr_updated_at
        if activity["non_bot"] is not None:
            timestamps[NON_BOT_ACTIVITY] = activity["non_bot"]
        if activity["review"] is not None:
            timestamps[REVIEW_SUBMITTED] = activity["review"]
    else:
        timestamps["pr_updated_at"] = pr_updated_at
    if activity["bot"] is not None:
        ignored["latest_bot_activity_at"] = activity["bot"]
    # A PR opened as a draft is first reviewable when it is marked ready, and the bots review it
    # then. No such event is an answer (it never was a draft); an event without a time is unknown.
    ready_nodes = ready.get("nodes")
    if not isinstance(ready_nodes, list) or len(ready_nodes) > 1:
        raise ValueError("ready-for-review evidence is malformed")
    if ready_nodes:
        node = ready_nodes[0]
        parsed = _timestamp(node.get("createdAt")) if isinstance(node, dict) else None
        if parsed is None:
            raise ValueError("ready_for_review_at is unavailable")
        timestamps["ready_for_review_at"] = parsed

    facts = {
        "pr_id": pr.get("id"),
        "state": pr.get("state"),
        "is_draft": pr.get("isDraft"),
        "head": pr.get("headRefOid"),
        "head_target": head_target,
        "head_ref_name": pr.get("headRefName"),
        "head_repository": head_repo.get("nameWithOwner"),
        "head_repository_id": head_repo.get("id"),
        "mergeable": pr.get("mergeable"),
        "merge_state_status": pr.get("mergeStateStatus"),
        "commit_oid": commit.get("oid"),
        "check_state": check_state,
        "gate_state": gate_state,
        "timestamps": timestamps,
        "ignored_timestamps": ignored,
        "activity_window_complete": activity["complete"],
    }
    if (
        not isinstance(facts["pr_id"], str)
        or not isinstance(facts["head_ref_name"], str)
        or not facts["head_ref_name"]
        or not isinstance(facts["head_repository"], str)
        or facts["head_repository"].count("/") != 1
        or not isinstance(facts["head_repository_id"], str)
        or facts["state"] not in {"OPEN", "CLOSED", "MERGED"}
        or not isinstance(facts["is_draft"], bool)
        or not isinstance(facts["mergeable"], str)
        or not isinstance(facts["merge_state_status"], str)
        or not isinstance(facts["check_state"], str)
    ):
        raise ValueError("merge facts are malformed")
    if facts["head"] != expected_head or facts["head_target"] != expected_head:
        raise ValueError("observed head changed")
    if facts["commit_oid"] != expected_head:
        raise ValueError("exact-head commit changed")
    return facts


def _activity(pr: dict[str, Any]) -> dict[str, Any]:
    """The latest non-bot activity, review and bot activity on the PR, and whether pages held all.

    Non-bot: comments and their edits, reviews and their edits, and body edits, by any author whose
    `__typename` is not `Bot` (a deleted author included). Review: the latest `submittedAt` of any
    author; a review still pending has none, which is an answer. Malformed evidence raises.
    """
    latest: dict[str, float | None] = {"non_bot": None, "review": None, "bot": None}
    complete = True

    def note(kind: str, value: Any) -> None:
        parsed = _timestamp(value)
        if parsed is None:
            raise ValueError("PR activity timestamp is malformed")
        current = latest[kind]
        latest[kind] = parsed if current is None else max(current, parsed)

    def is_bot(person: Any) -> bool:
        if person is not None and not isinstance(person, dict):
            raise ValueError("PR activity author is malformed")
        return isinstance(person, dict) and person.get("__typename") == "Bot"

    def page(connection: str) -> list[dict[str, Any]]:
        nonlocal complete
        conn = pr.get(connection)
        if not isinstance(conn, dict):
            raise ValueError(f"PR {connection} are unavailable")
        nodes = conn.get("nodes")
        total = conn.get("totalCount")
        if not isinstance(nodes, list) or isinstance(total, bool) or not isinstance(total, int):
            raise ValueError(f"PR {connection} are malformed")
        if any(not isinstance(node, dict) for node in nodes):
            raise ValueError(f"PR {connection} are malformed")
        if total > len(nodes):
            complete = False
        return nodes

    for node in page("comments"):
        kind = "bot" if is_bot(node.get("author")) else "non_bot"
        note(kind, node.get("createdAt"))
        note(kind, node.get("updatedAt"))
    for node in page("reviews"):
        kind = "bot" if is_bot(node.get("author")) else "non_bot"
        if node.get("submittedAt") is not None:
            note("review", node.get("submittedAt"))
            note(kind, node.get("submittedAt"))
        note(kind, node.get("updatedAt"))
    for node in page("userContentEdits"):
        note("bot" if is_bot(node.get("editor")) else "non_bot", node.get("editedAt"))
    return {**latest, "complete": complete}


def _iso(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def head_ref_moved_at(
    head_repository: str,
    head_ref_name: str,
    *,
    expected_head: str,
    run_fn=subprocess.run,
) -> dict[str, Any]:
    """When this PR's head ref last moved, which must have been to `expected_head`.

    The head repository's activity log, filtered to the head ref, lists every push, force-push,
    branch creation or merge that moved it; the latest one put the current head there. Returns
    `{"at", "activity_type", "timestamp"}`, or `{"blocked_reason"}` when the move is unknown: the
    read failed or is malformed, the log records no move of the ref, or its latest move is to
    another commit. An unknown move blocks the merge and is never read as an old one.
    """
    ref = f"refs/heads/{head_ref_name}"
    cmd = [
        "gh",
        "api",
        "-X",
        "GET",
        f"repos/{head_repository}/activity",
        "-f",
        f"ref={ref}",
        "-f",
        "direction=desc",
        "-F",
        "per_page=1",
    ]
    res = run_fn(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        return {"blocked_reason": f"the head ref's activity could not be read ({ref})"}
    try:
        entries = json.loads(res.stdout or "null")
    except json.JSONDecodeError:
        entries = None
    if not isinstance(entries, list):
        return {"blocked_reason": f"the head ref's activity is malformed ({ref})"}
    if not entries:
        return {
            "blocked_reason": (
                f"the activity log records no move of {ref} to {expected_head[:12]}; "
                "a push to the head records one"
            )
        }
    entry = entries[0]
    moved = _timestamp(entry.get("timestamp")) if isinstance(entry, dict) else None
    if (
        not isinstance(entry, dict)
        or moved is None
        or entry.get("ref") != ref
        or not isinstance(entry.get("after"), str)
        or not isinstance(entry.get("activity_type"), str)
    ):
        return {"blocked_reason": f"the head ref's activity is malformed ({ref})"}
    if entry["after"] != expected_head:
        return {
            "blocked_reason": (
                f"{ref} last moved to {entry['after'][:12]} ({entry['activity_type']} at "
                f"{entry['timestamp']}), not to the expected head {expected_head[:12]}"
            )
        }
    return {"at": moved, "activity_type": entry["activity_type"], "timestamp": entry["timestamp"]}


def _read_gh_json(run_fn, cmd: list[str]) -> tuple[dict[str, Any] | list[Any] | None, str | None]:
    res = run_fn(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        detail = _snippet(res.stderr or res.stdout)
        return None, detail or "non-zero exit"
    try:
        parsed = json.loads(res.stdout or "null")
    except json.JSONDecodeError:
        return None, "malformed JSON"
    if parsed is None:
        return None, "empty response"
    return parsed, None


def _gh_not_found(detail: str | None) -> bool:
    if not detail:
        return False
    return "404" in detail or "Not Found" in detail


def _is_gate_workflow_entry(workflow: dict[str, Any]) -> bool:
    path = workflow.get("path")
    if not isinstance(path, str):
        return False
    return path in {GATE_WORKFLOW, _GATE_WORKFLOW_PATH} or path.endswith(f"/{GATE_WORKFLOW}")


def _collect_paginated_gate_runs(
    repo: str,
    *,
    expected_head: str,
    run_fn,
) -> tuple[list[Any], str]:
    """Read every page of exact-head workflow runs.

    Returns `(runs, status)` where status is `ok`, `not_found`, or a blocking error fragment.
    """
    collected: list[Any] = []
    expected_total: int | None = None
    page = 1
    while page <= _MAX_GATE_RUN_PAGES:
        parsed, err = _read_gh_json(
            run_fn,
            [
                "gh",
                "api",
                "-X",
                "GET",
                f"repos/{repo}/actions/workflows/{GATE_WORKFLOW}/runs",
                "-f",
                f"head_sha={expected_head}",
                "-F",
                f"per_page={_GATE_RUNS_PER_PAGE}",
                "-f",
                f"page={page}",
            ],
        )
        if err is not None:
            if _gh_not_found(err):
                if page == 1:
                    return [], "not_found"
                return collected, "malformed runs pagination"
            return collected, err
        if not isinstance(parsed, dict):
            return collected, "malformed runs response"
        if "total_count" in parsed:
            observed_total = parsed["total_count"]
            if type(observed_total) is not int or observed_total < 0:
                return collected, "malformed runs response"
            if expected_total is None:
                expected_total = observed_total
            elif observed_total != expected_total:
                return collected, "runs count changed during pagination"
        runs = parsed.get("workflow_runs")
        if not isinstance(runs, list):
            return collected, "malformed runs response"
        if any(not isinstance(run, dict) for run in runs):
            return collected, "malformed runs response"
        collected.extend(runs)
        if len(runs) < _GATE_RUNS_PER_PAGE:
            if expected_total is not None and len(collected) != expected_total:
                return collected, "incomplete runs pagination"
            return collected, "ok"
        page += 1
    return collected, "runs pagination exceeded its page limit"


def _workflow_inventory_lists_gate(
    repo: str,
    run_fn,
) -> tuple[bool | None, str | None]:
    """Return whether the Gate workflow is listed, or None when absence cannot be established."""
    expected_total: int | None = None
    collected_count = 0
    page = 1
    while page <= _MAX_WORKFLOW_LIST_PAGES:
        parsed, err = _read_gh_json(
            run_fn,
            [
                "gh",
                "api",
                "-X",
                "GET",
                f"repos/{repo}/actions/workflows",
                "-F",
                f"per_page={_WORKFLOWS_PER_PAGE}",
                "-f",
                f"page={page}",
            ],
        )
        if err is not None:
            return None, err
        if not isinstance(parsed, dict):
            return None, "malformed workflow inventory"
        if "total_count" in parsed:
            observed_total = parsed["total_count"]
            if type(observed_total) is not int or observed_total < 0:
                return None, "malformed workflow inventory"
            if expected_total is None:
                expected_total = observed_total
            elif observed_total != expected_total:
                return None, "workflow inventory count changed during pagination"
        workflows = parsed.get("workflows")
        if not isinstance(workflows, list):
            return None, "malformed workflow inventory"
        for workflow in workflows:
            if (
                not isinstance(workflow, dict)
                or not isinstance(workflow.get("path"), str)
                or not bool(workflow["path"].strip())
            ):
                return None, "malformed workflow inventory"
        for workflow in workflows:
            if _is_gate_workflow_entry(workflow):
                return True, None
        collected_count += len(workflows)
        if len(workflows) < _WORKFLOWS_PER_PAGE:
            if expected_total is not None and collected_count != expected_total:
                return None, "incomplete workflow inventory"
            return False, None
        page += 1
    return None, "workflow inventory pagination exceeded its page limit"


def _resolve_gate_workflow_present(repo: str, run_fn) -> tuple[bool | None, str | None]:
    wf, err = _read_gh_json(
        run_fn,
        ["gh", "api", "-X", "GET", f"repos/{repo}/actions/workflows/{GATE_WORKFLOW}"],
    )
    if err is None:
        if not isinstance(wf, dict) or not wf.get("id"):
            return None, "malformed workflow response"
        return True, None
    if not _gh_not_found(err):
        return None, err
    present, inv_err = _workflow_inventory_lists_gate(repo, run_fn)
    if inv_err is not None:
        return None, inv_err
    return present, None


def _eligible_gate_runs(
    runs: list[Any], *, expected_head: str
) -> tuple[list[dict[str, Any]], str | None]:
    eligible: list[dict[str, Any]] = []
    for run in runs:
        if not isinstance(run, dict):
            return [], "malformed runs response"
        if run.get("head_sha") != expected_head:
            continue
        if run.get("event") != "pull_request":
            continue
        if run.get("conclusion") in {"cancelled", "skipped"}:
            continue
        run_id = run.get("id")
        if type(run_id) is not int:
            return [], "malformed run id"
        eligible.append(run)
    eligible.sort(
        key=lambda item: (
            _timestamp(str(item.get("created_at") or "")) or 0.0,
            item["id"],
        ),
        reverse=True,
    )
    return eligible, None


def _gate_evidence_from_eligible(
    eligible: list[dict[str, Any]], *, expected_head: str
) -> dict[str, Any]:
    newest = eligible[0]
    status = str(newest.get("status") or "")
    conclusion = newest.get("conclusion")
    if status in _GATE_PENDING_RUN_STATUSES or (status != "completed" and conclusion is None):
        return {
            "blocked": True,
            "reason": (
                f"the Gate / gate check is pending on {expected_head[:12]} "
                f"(workflow run {newest.get('id')})"
            ),
        }
    if status == "completed" and conclusion == "success":
        run_id = newest.get("id")
        if type(run_id) is not int:
            return {"blocked": True, "reason": "the Gate could not be read (missing run id)"}
        return {"blocked": False, "gate": f"run {run_id}"}
    if status == "completed":
        return {
            "blocked": True,
            "reason": (
                f"the Gate / gate workflow run {newest.get('id')} on {expected_head[:12]} "
                f"concluded {conclusion!r}"
            ),
        }
    return {
        "blocked": True,
        "reason": (
            f"the Gate / gate check is pending on {expected_head[:12]} "
            f"(workflow run {newest.get('id')})"
        ),
    }


def _gate_run_evidence(
    repo: str,
    *,
    expected_head: str,
    run_fn,
) -> dict[str, Any]:
    """Read pr-00-gate workflow runs on the exact head when the commit status is missing or pending."""
    runs, runs_status = _collect_paginated_gate_runs(
        repo, expected_head=expected_head, run_fn=run_fn
    )
    if runs_status not in {"ok", "not_found"}:
        return {"blocked": True, "reason": f"the Gate could not be read ({runs_status})"}
    eligible, id_err = _eligible_gate_runs(runs, expected_head=expected_head)
    if id_err is not None:
        return {"blocked": True, "reason": f"the Gate could not be read ({id_err})"}
    if eligible:
        return _gate_evidence_from_eligible(eligible, expected_head=expected_head)
    parsed, err = _read_gh_json(
        run_fn,
        ["gh", "api", "-X", "GET", f"repos/{repo}/actions/permissions"],
    )
    if err is not None:
        return {"blocked": True, "reason": f"the Gate could not be read ({err})"}
    if not isinstance(parsed, dict):
        return {
            "blocked": True,
            "reason": "the Gate could not be read (malformed permissions response)",
        }
    enabled = parsed.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        return {
            "blocked": True,
            "reason": "the Gate could not be read (malformed permissions response)",
        }
    if enabled is False:
        return {"blocked": False, "gate": "actions-off"}
    workflow_present, workflow_err = _resolve_gate_workflow_present(repo, run_fn)
    if workflow_err is not None:
        return {"blocked": True, "reason": f"the Gate could not be read ({workflow_err})"}
    if workflow_present is None:
        return {
            "blocked": True,
            "reason": "the Gate could not be read (workflow absence could not be established)",
        }
    if runs_status == "not_found" and workflow_present:
        return {
            "blocked": True,
            "reason": "the Gate could not be read (workflow runs response not found)",
        }
    if not workflow_present:
        return {"blocked": False, "gate": "no-gate-workflow"}
    return {
        "blocked": True,
        "reason": (
            f"the Gate / gate check did not run on exact head {expected_head[:12]} "
            "(no commit status and no qualifying workflow run)"
        ),
    }


def _gate_merge_evidence(
    repo: str,
    *,
    expected_head: str,
    gate_state: str | None,
    run_fn,
) -> dict[str, Any]:
    """Decide whether Gate / gate evidence exists for an otherwise mergeable exact head.

    Latched-gate answers. (1) A green Gate commit status, a successful pr-00-gate workflow run on
    this head, or a push that moves the head off the blocked commit clears the hold while the merge
    is blocked. (2) The hold and its drain name the same commit SHA: finishing the Gate on this
    head, not on another branch. (3) A repository with Actions off or no pr-00-gate workflow never
    enters this hold. (4) A cleared Gate reports `gate` with the evidence used (`status`, `run N`,
    `actions-off`, `no-gate-workflow`) beside an allowed merge.
    """
    if gate_state == "SUCCESS":
        return {"blocked": False, "gate": "status"}
    if gate_state in {"FAILURE", "ERROR"}:
        return {
            "blocked": True,
            "reason": f"the Gate / gate commit status is {gate_state!r}",
        }
    if gate_state in {None, "PENDING"}:
        return _gate_run_evidence(repo, expected_head=expected_head, run_fn=run_fn)
    return {
        "blocked": True,
        "reason": f"the Gate / gate commit status is {gate_state!r}",
    }


def snapshot(
    target: str,
    *,
    expected_head: str,
    run_fn=subprocess.run,
    now_fn=time.time,
    sleep_fn=time.sleep,
    review_floor_seconds: int = REVIEW_FLOOR_SECONDS,
) -> dict[str, Any]:
    """Read every review-thread page and exact-head check/floor facts.

    Unknown, partial, malformed, changing, or incomplete observations block.
    Callers must take a fresh snapshot immediately before mutation.
    """
    repo, number = provision.parse_target(target)
    if number is None or "/" not in repo:
        return {"blocked": True, "reason": "target must be owner/repo#N"}
    owner, name = repo.split("/", 1)
    cursor: str | None = None
    seen: set[str] = set()
    active = 0
    first_facts: dict[str, Any] | None = None
    total_count: int | None = None
    thread_ids: set[str] = set()
    pages = 0

    while True:
        pages += 1
        if pages > MAX_THREAD_PAGES:
            return {"blocked": True, "reason": "review-thread pagination exceeded its page limit"}
        cmd = [
            "gh",
            "api",
            "graphql",
            "-f",
            f"query={QUERY}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-F",
            f"number={number}",
        ]
        if cursor is not None:
            cmd.extend(["-f", f"cursor={cursor}"])
        res = _run_graphql(cmd, run_fn, sleep_fn=sleep_fn)
        try:
            doc = json.loads(res.stdout or "{}")
        except json.JSONDecodeError:
            return {"blocked": True, "reason": _graphql_failure_reason(res, None)}
        if not isinstance(doc, dict):
            return {"blocked": True, "reason": _graphql_failure_reason(res, None)}
        if _graphql_errors(doc):
            return {"blocked": True, "reason": _graphql_failure_reason(res, doc)}
        if res.returncode != 0:
            return {"blocked": True, "reason": _graphql_failure_reason(res, doc)}
        try:
            pr = doc["data"]["repository"]["pullRequest"]
            threads = pr["reviewThreads"]
            nodes = threads["nodes"]
            page = threads["pageInfo"]
            if not isinstance(nodes, list) or not isinstance(page, dict):
                raise ValueError("malformed response")
            facts = _merge_facts(pr, expected_head=expected_head)
        except ValueError as exc:
            if str(exc) in {"observed head changed", "exact-head commit changed"}:
                return {"blocked": True, "reason": "observed head changed"}
            return {"blocked": True, "reason": "review-thread state is unknown or malformed"}
        except (KeyError, TypeError, json.JSONDecodeError):
            return {"blocked": True, "reason": "review-thread state is unknown or malformed"}

        if first_facts is None:
            first_facts = facts
        elif facts != first_facts:
            return {
                "blocked": True,
                "reason": "merge facts changed during review-thread pagination",
            }

        observed_total = threads.get("totalCount")
        if isinstance(observed_total, bool) or not isinstance(observed_total, int):
            return {"blocked": True, "reason": "review-thread state is unknown or malformed"}
        if total_count is None:
            total_count = observed_total
        elif observed_total != total_count:
            return {"blocked": True, "reason": "review-thread count changed during pagination"}
        for thread in nodes:
            if (
                not isinstance(thread, dict)
                or not isinstance(thread.get("id"), str)
                or not isinstance(thread.get("isResolved"), bool)
                or not isinstance(thread.get("isOutdated"), bool)
            ):
                return {"blocked": True, "reason": "review-thread state is unknown or malformed"}
            if thread["id"] in thread_ids:
                return {"blocked": True, "reason": "review-thread pagination returned a duplicate"}
            thread_ids.add(thread["id"])
            active += int(not thread["isResolved"] and not thread["isOutdated"])

        has_next = page.get("hasNextPage")
        if not isinstance(has_next, bool):
            return {"blocked": True, "reason": "review-thread pagination is malformed"}
        if not has_next:
            break
        next_cursor = page.get("endCursor")
        if not isinstance(next_cursor, str) or not next_cursor or next_cursor in seen:
            return {"blocked": True, "reason": "review-thread pagination is incomplete"}
        seen.add(next_cursor)
        cursor = next_cursor

    assert first_facts is not None and total_count is not None
    if len(thread_ids) != total_count:
        return {"blocked": True, "reason": "review-thread pagination is incomplete"}
    if first_facts["state"] != "OPEN" or first_facts["is_draft"] is not False:
        return {"blocked": True, "reason": "PR is not open and ready"}
    if active:
        return {
            "blocked": True,
            "reason": f"{active} active non-outdated review thread(s) remain",
            "active_threads": active,
        }
    if first_facts["mergeable"] != "MERGEABLE" or first_facts["merge_state_status"] != "CLEAN":
        return {"blocked": True, "reason": "PR is not cleanly mergeable"}
    now = float(now_fn())
    if not math.isfinite(now):
        return {"blocked": True, "reason": "current time is invalid"}
    moved = head_ref_moved_at(
        first_facts["head_repository"],
        first_facts["head_ref_name"],
        expected_head=expected_head,
        run_fn=run_fn,
    )
    if "at" not in moved:
        return {"blocked": True, "reason": moved["blocked_reason"]}
    # The head move first, so a tie (a push that also bumps the PR's updatedAt) names the push.
    anchors = {HEAD_REF_MOVED: moved["at"], **first_facts["timestamps"]}
    anchor = max(anchors, key=lambda key: anchors[key])
    review_not_before = anchors[anchor]
    if review_not_before > now:
        return {"blocked": True, "reason": "review-floor timestamp is in the future"}
    age = now - review_not_before
    # The blocking quantity, the anchor that set it, and every candidate anchor, on every answer
    # from here on: "N s remaining" alone cannot say whether this PR or something else reset it.
    floor = {
        "review_floor_remaining_seconds": max(0.0, review_floor_seconds - age),
        "review_age_seconds": age,
        "review_not_before": review_not_before,
        "review_anchor": anchor,
        "review_anchor_at": _iso(review_not_before),
        "review_anchors": {key: _iso(value) for key, value in anchors.items()},
        "review_ignored": {
            key: _iso(value) for key, value in first_facts["ignored_timestamps"].items()
        },
        "activity_window_complete": first_facts["activity_window_complete"],
        "head_ref_activity": moved["activity_type"],
    }
    if age < review_floor_seconds:
        return {
            "blocked": True,
            "reason": (
                f"exact-head review floor has {review_floor_seconds - age:.0f}s remaining "
                f"(reset by {anchor} at {floor['review_anchor_at']})"
            ),
            **floor,
        }
    if first_facts["check_state"] != "SUCCESS":
        return {
            "blocked": True,
            "reason": f"exact-head required checks are {first_facts['check_state']!r}",
            **floor,
        }
    gate_facts = _gate_merge_evidence(
        f"{owner}/{name}",
        expected_head=expected_head,
        gate_state=first_facts.get("gate_state"),
        run_fn=run_fn,
    )
    if gate_facts.get("blocked"):
        return {**gate_facts, **floor}
    return {
        "blocked": False,
        "reason": None,
        "head": expected_head,
        "active_threads": 0,
        "check_state": first_facts["check_state"],
        "gate": gate_facts["gate"],
        **floor,
    }
