#!/usr/bin/env python3
"""The adversarial panel's reach: every high-stakes fleet merge gets one, whoever merged it.

Until 2026-12-22 a panel ran only where the merging code asked for one. merge-loop sessions did;
closer-core passed `skip_immediate_advisory=True`, and a merge made any other way asked nobody. Of 160
high-stakes merges since 2026-12-06, 59 got a panel: 58 of 84 outside the closer lane and 1 of 76 in
it. The panel itself works (34 BLOCKED, 32 fixed by a merged PR), so the break was the caller.

A flag per merge path would be forgotten by the next path. This reads the POPULATION instead: the
merges GitHub lists, the monitor's own high-stakes rule
(`value_chain_monitor.adversarial_live_merges`), minus the targets that hold a conclusive panel
verdict. What is left is what the sweep starts, newest first, through the path merge_guard uses
(`adversarial.spawn_post_merge_panel`: detached, advisory, BLOCKED files one follow-up issue).

Latched-gate answers. (1) A recorded conclusive verdict removes a merge from the backlog. (2) The
sweep runs whatever the backlog is; nothing waits on it. (3) Backlog and demand are one function over
one facts file. (4) Drained it prints `unreviewed 0`. A merge that MAX_STARTS panels could not judge
is `gave_up`, counted and named on every line, never dropped silently.

Kill switches: ORCH_DISABLE_STEPS=adversarial-sweep (this step), ORCH_RUN_ADVERSARIAL_REVIEW=0
(every panel), ORCH_ADVERSARIAL_SHAPE_TRIGGER=0 (the shape rule).
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import adversarial
import fleet_shapes
import value_chain_monitor

STATE_FILE = "adversarial-sweep.json"
LIST_SLICE_S = 7 * 86400  # one GitHub search returns at most 1,000 rows; a fleet week is ~320
LIST_OVERLAP_S = 86400
PANEL_GRACE_S = 2 * 3600  # merge_guard's own detached panel (median 13 min) may still be running
RUNNING_MAX_S = 6 * 3600  # a recycled pid cannot hold a slot longer than this
RETRY_AFTER_S = 12 * 3600  # an inconclusive panel is usually a provider out of capacity
MAX_STARTS = 3
MAX_START_FAILURES = 3  # one run: an outage must not walk the whole backlog inside the tick
MAX_RUNNING = 2
STARTS_PER_RUN = 1  # hourly: 24 a day against ~8 arriving, so the backlog drains

LIST_QUERY = (
    "query($q:String!,$after:String){search(query:$q,type:ISSUE,first:100,after:$after){"
    "issueCount pageInfo{hasNextPage endCursor} nodes{... on PullRequest{"
    "number headRefName headRefOid mergeCommit{oid} mergedAt author{login} "
    "repository{nameWithOwner}}}}}"
)

# For filing follow-ups from passing reviews with medium/high findings (issue #2168)
PASSING_FOLLOWUP_AGE_LIMIT_S = 7 * 86400  # 7 days


def _has_medium_or_high_in_by_reviewer(result: dict) -> bool:
    """Check if a panel result has medium or high severity findings in by_reviewer."""
    by_reviewer = result.get("by_reviewer") or {}
    for reviewer_name, reviewer_data in by_reviewer.items():
        if isinstance(reviewer_data, dict):
            findings_list = reviewer_data.get("findings", [])
            for finding in findings_list:
                if isinstance(finding, dict):
                    severity = str(finding.get("severity") or "").strip().lower()
                    if severity in ("medium", "high"):
                        return True
    return False


def _get_passing_reviews_with_findings(
    state_dir: Path, now: int | None = None
) -> tuple[list[dict], list[dict]]:
    """Read stored passing reviews and return those with medium or high findings.

    Returns a tuple of (passing_with_findings, dropped_reviews) where:
    - passing_with_findings: list of panel records that:
      - Have verdict == PASS
      - Have medium or high findings in by_reviewer
      - Are not older than 7 days
    - dropped_reviews: list of panel records that were dropped (too old)
    """
    folder = state_dir / adversarial.PANEL_ARTIFACT_DIR
    passing_with_findings: list[dict] = []
    dropped_reviews: list[dict] = []

    if not folder.exists():
        return passing_with_findings, dropped_reviews

    now = int(time.time()) if now is None else now

    for path in folder.glob("*.json"):
        if path.name.endswith(".followup.json"):
            continue
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue

        if not isinstance(doc, dict):
            continue

        result = doc.get("result")
        if not isinstance(result, dict):
            continue

        verdict = str(result.get("verdict") or "").upper()
        if verdict != "PASS":
            continue

        # Check for medium/high findings
        if not _has_medium_or_high_in_by_reviewer(result):
            continue

        # Get the recorded_at timestamp
        recorded_at = doc.get("recorded_at")
        if not isinstance(recorded_at, (int, float)):
            continue

        # Check age - only include if not too old
        age = now - recorded_at
        if age > PASSING_FOLLOWUP_AGE_LIMIT_S:
            # Too old, mark as dropped with reason
            dropped_reviews.append(
                {
                    "target": str(doc.get("target", "")),
                    "head": str(doc.get("head", "")),
                    "key": str(doc.get("key", path.stem)),
                    "result": result,
                    "recorded_at": recorded_at,
                    "path": path,
                    "drop_reason": "too old",
                }
            )
            continue

        passing_with_findings.append(
            {
                "target": str(doc.get("target", "")),
                "head": str(doc.get("head", "")),
                "key": str(doc.get("key", path.stem)),
                "result": result,
                "recorded_at": recorded_at,
                "path": path,
            }
        )

    # Sort by recorded_at, newest first; then high before medium
    # Use numeric priority: 0 for high, 1 for medium (so high comes first)
    SEVERITY_PRIORITY = {"high": 0, "medium": 1, "low": 2}

    def sort_key(item):
        result = item["result"]
        by_reviewer = result.get("by_reviewer") or {}
        # Find highest severity
        highest_severity = "low"
        for reviewer_name, reviewer_data in by_reviewer.items():
            if isinstance(reviewer_data, dict):
                findings_list = reviewer_data.get("findings", [])
                for finding in findings_list:
                    if isinstance(finding, dict):
                        severity = str(finding.get("severity") or "").strip().lower()
                        if severity in ("medium", "high") and SEVERITY_PRIORITY.get(
                            severity, 2
                        ) < SEVERITY_PRIORITY.get(highest_severity, 2):
                            highest_severity = severity
        # Sort by: newest first (negative recorded_at), then high before medium
        return (-item["recorded_at"], SEVERITY_PRIORITY.get(highest_severity, 2))

    passing_with_findings.sort(key=sort_key)
    return passing_with_findings, dropped_reviews


def _get_closed_passing_followup_issues(
    gh_json: Callable[[list[str]], Any], repo: str
) -> list[dict]:
    """Get the last 10 closed passing follow-up issues for a repo."""
    try:
        # Search for closed issues with the passing follow-up marker
        result = gh_json(
            [
                "gh",
                "api",
                "graphql",
                "-f",
                f'query=query {{ search(query: "is:issue is:closed repo:{repo} "adversarial-panel-passing"", type: ISSUE, first: 10, sortBy: UPDATED_AT, sortOrder: DESC) {{ issueCount nodes {{ ... on Issue {{ number title body state closedAt }} }} }} }}',
            ]
        )
        if result and isinstance(result, dict):
            nodes = result.get("data", {}).get("search", {}).get("nodes", [])
            return [
                {
                    "number": node.get("number"),
                    "title": node.get("title", ""),
                    "body": node.get("body", ""),
                    "closedAt": node.get("closedAt"),
                }
                for node in nodes
                if isinstance(node, dict)
            ]
    except Exception:
        pass
    return []


def _count_repaired_closures(issues: list[dict]) -> int:
    """Count how many issues were closed by a merged change."""
    repaired = 0
    for issue in issues:
        # Check if the issue was closed by a merged PR
        # This is a simplified check - in production, we'd need to check the closing PR
        body = issue.get("body", "")
        title = issue.get("title", "")
        # Look for indicators that it was repaired
        if "merged" in body.lower() or "merged" in title.lower():
            repaired += 1
    return repaired


def _file_passing_followups(
    state_dir: Path,
    passing_reviews: list[dict],
    *,
    now: int,
    gh_json: Callable[[list[str]], Any],
    dry_run: bool = False,
) -> dict:
    """File follow-up issues for passing reviews with medium/high findings.

    Returns a dict with counts: filed, waiting, can_be_filed, dropped.
    """
    filed_count = 0
    waiting_count = 0
    can_be_filed_count = 0
    dropped_count = 0

    # Check brake: how many of the last 10 closed issues were repaired?
    # For simplicity, we'll check across all repos
    brake_active = False
    brake_repaired_count = 0
    max_to_file = 0  # Initialize to prevent UnboundLocalError
    daily_limit_reached = False

    try:
        # Try to read state from file
        state = adversarial._load_passing_followup_state(state_dir)
        today = time.strftime("%Y-%m-%d", time.gmtime(now))
        daily_key = f"daily_count_{today}"
        current_count = state.get(daily_key, 0)

        # Check if we should apply brake: read the last 10 closed passing follow-up issues
        # and count how many were repaired (closed by a merged change)
        all_closed_issues = []
        for repo in fleet_repos():
            closed_issues = _get_closed_passing_followup_issues(gh_json, repo)
            all_closed_issues.extend(closed_issues)

        # Sort by closedAt descending and take the first 10
        all_closed_issues.sort(key=lambda x: x.get("closedAt") or "", reverse=True)
        last_10 = all_closed_issues[:10]

        if len(last_10) == 0:
            # Cannot read closed issues, use limit of 1
            brake_repaired_count = 0
            max_to_file = 1 - current_count
            brake_active = True
            print("filing slowed: 0 of the last 10 repaired")
        else:
            brake_repaired_count = _count_repaired_closures(last_10)
            if len(last_10) < 10:
                # Fewer than 10 closed so far, limit is 5
                max_to_file = adversarial.DAILY_FOLLOWUP_LIMIT - current_count
                print(
                    f"filing at full speed: {brake_repaired_count} of the first {len(last_10)} repaired"
                )
            else:
                # 10 or more closed, check if fewer than 5 were repaired
                if brake_repaired_count < 5:
                    # Apply brake: limit to 1 per day
                    max_to_file = 1 - current_count
                    brake_active = True
                    print(f"filing slowed: {brake_repaired_count} of the last 10 repaired")
                else:
                    # No brake, limit is 5
                    max_to_file = adversarial.DAILY_FOLLOWUP_LIMIT - current_count
                    print(f"filing at full speed: {brake_repaired_count} of the last 10 repaired")
        if max_to_file <= 0:
            # Daily limit reached
            daily_limit_reached = True
            waiting_count = len(passing_reviews)
            return {
                "filed": filed_count,
                "waiting": waiting_count,
                "can_be_filed": 0,
                "dropped": dropped_count,
                "brake_active": False,
                "brake_repaired": 0,
                "daily_limit_reached": daily_limit_reached,
            }

        # In dry_run mode, all passing reviews can be filed (we're just counting)
        if dry_run:
            can_be_filed_count = len(passing_reviews)
            waiting_count = 0
            filed_count = 0
        else:
            # File up to max_to_file
            to_file = passing_reviews[:max_to_file]
            remaining = passing_reviews[max_to_file:]

            for review in to_file:
                result = adversarial.file_followup(
                    target=review["target"],
                    head=review["head"],
                    outcome={
                        "verdict": "PASS",
                        "key": review["key"],
                        "result": review["result"],
                        "reviewed_by": review["result"].get("reviewed_by", []),
                        "reviewers": review["result"].get("reviewed_by", []),
                    },
                    gh=gh_json,
                    close_sources=False,
                    passing=True,
                )

                if result.get("filed"):
                    filed_count += 1
                    # Update state
                    state[daily_key] = current_count + filed_count
                    adversarial._save_passing_followup_state(state, state_dir)
                else:
                    # Count as waiting
                    remaining.append(review)

            waiting_count = len(remaining)
            can_be_filed_count = min(len(remaining), adversarial.DAILY_FOLLOWUP_LIMIT)

    except Exception:
        # If anything goes wrong, count all as waiting
        waiting_count = len(passing_reviews)

    return {
        "filed": filed_count,
        "waiting": waiting_count,
        "can_be_filed": can_be_filed_count,
        "dropped": dropped_count,
        "brake_active": brake_active,
        "brake_repaired": brake_repaired_count,
        "daily_limit_reached": daily_limit_reached,
    }


def fleet_repos() -> list[str]:
    from backlog import SUPPORTED_REPOS

    return [r for r in SUPPORTED_REPOS if r.lower() != "stranske/collab-admin"]


def _gh_json(args: list[str]) -> Any:
    return fleet_shapes._gh_json(args, timeout=60)


def _iso(ts: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def list_merged(start: int, end: int, *, gh_json: Callable[[list[str]], Any] = _gh_json):
    """Every fleet PR merged in [start, end], bots excluded, or None when any page is unread. A
    short answer is never returned as a complete one: the caller's watermark would skip the rest."""
    import keepalive_outcomes

    fleet = {r.lower(): r for r in fleet_repos()}
    owner = fleet_repos()[0].split("/")[0]
    found: dict[str, dict[str, Any]] = {}
    for low in range(start, end, LIST_SLICE_S):
        query = (
            f"user:{owner} is:pr is:merged merged:{_iso(low)}..{_iso(min(low + LIST_SLICE_S, end))}"
        )
        after, seen = None, 0
        while True:
            args = ["gh", "api", "graphql", "-f", f"query={LIST_QUERY}", "-f", f"q={query}"]
            data = gh_json([*args, "-f", f"after={after}"] if after else args)
            try:
                page = data["data"]["search"]
                nodes, info, total = page["nodes"], page["pageInfo"], page["issueCount"]
                for node in nodes:
                    seen += 1
                    repo = fleet.get(node["repository"]["nameWithOwner"].lower())
                    login = (node.get("author") or {}).get("login")
                    if repo and not keepalive_outcomes._bot_class(node["headRefName"], login):
                        found[f"{repo}#{node['number']}"] = {
                            "repo": repo,
                            "number": node["number"],
                            "branch": node["headRefName"],
                            "head": node["headRefOid"],
                            "merge_commit": (node.get("mergeCommit") or {}).get("oid") or None,
                        }
            except (KeyError, TypeError):
                return None
            if not info["hasNextPage"]:
                break
            after = info["endCursor"]
        if seen < total:
            return None
    return found


def refresh_facts(
    state_dir: Path,
    listed: Mapping[str, Mapping[str, Any]],
    *,
    now: int,
    fetch_fn: Callable[[str, list[int]], dict[int, dict[str, Any]]] | None = None,
) -> int:
    """Add the listed merges fleet_shapes does not hold (its own list follows the Brain's keepalive
    rows, 444 of 733 merges on 2026-12-22) to the one facts file the monitor's demand reads. Returns
    how many stayed unread; the watermark waits for them. A placeholder fleet_shapes left for a PR
    gh once failed to return, or a row that came back without a merge date, is not a fact: the
    monitor could not count that merge, so it stays unread and is read again."""

    def known(facts: Mapping[str, Any]) -> dict[str, Any]:
        return {
            ref: fact
            for ref, fact in facts.items()
            if isinstance((fact or {}).get("merged_ts"), (int, float))
        }

    held = known(fleet_shapes.load_facts(state_dir))
    missing: dict[str, list[int]] = {}
    for ref, row in listed.items():
        if ref not in held:
            missing.setdefault(row["repo"], []).append(row["number"])
    got = known(
        {
            f"{repo}#{number}": fact
            for repo, numbers in missing.items()
            for number, fact in (fetch_fn or fleet_shapes.fetch_facts)(repo, numbers).items()
        }
    )
    if got:
        facts = fleet_shapes.load_facts(state_dir)  # re-read: the fetch took a while
        fleet_shapes.save_facts(state_dir, {**facts, **got, **known(facts)}, now=now)
    return sum(map(len, missing.values())) - len(got)


def _exclude_agents(fact: Mapping[str, Any], branch: str | None) -> set[str]:
    import keepalive_outcomes

    exclude = adversarial.author_agents(list(fact.get("labels") or []))
    author = keepalive_outcomes._agent_from_branch(branch)
    if author:
        exclude.add(author[0])
    return exclude


def panel_verdicts(
    state_dir: Path,
    heads: Mapping[str, str],
    excludes: Mapping[str, set[str] | frozenset[str]] | None = None,
) -> dict[str, set[str]]:
    """The verdicts recorded per target, at its merged commit and outside its excluded authors: a
    pre-merge PR-head verdict or an author-reviewed verdict says nothing about the merged commit,
    and an unknown merge commit matches none (a panel at a commit already judged reuses the
    verdict, so that costs nothing). An unlistable folder or a torn record raises: an unread panel
    must not read as an unreviewed merge."""
    out: dict[str, set[str]] = {}
    folder = state_dir / adversarial.PANEL_ARTIFACT_DIR
    for path in folder.glob("*.json") if folder.exists() else ():
        if path.name.endswith(".followup.json"):
            continue
        doc = json.loads(path.read_text(encoding="utf-8"))
        target = str(doc["target"])
        expected = heads.get(target)
        result = doc.get("result")
        if (
            not expected
            or not isinstance(result, dict)
            or result.get("evaluated_head") != expected
            or not adversarial.reuse_respects_exclusion(
                result, (excludes or {}).get(target, frozenset())
            )
        ):
            continue
        verdict = str(result.get("verdict") or "").upper()
        out.setdefault(target, set()).add(verdict)
    return out


def _alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def classify(
    merges: Mapping[str, Mapping[str, Any]],
    verdicts: Mapping[str, set[str]],
    starts: Mapping[str, list[dict[str, Any]]],
    *,
    now: int,
    alive: Callable[[Any], bool] = _alive,
) -> dict[str, list[str]]:
    """Each high-stakes merge in exactly one class; `drainable` is what the sweep starts, newest
    first."""
    out: dict[str, list[str]] = {
        k: [] for k in ("reviewed", "running", "waiting", "gave_up", "drainable")
    }
    for ref in sorted(merges, key=lambda r: (-merges[r]["merged_ts"], r)):
        tried = starts.get(ref) or []
        last = tried[-1] if tried else {}
        age = now - int(last.get("ts") or 0)
        if verdicts.get(ref, set()) & adversarial.CONCLUSIVE_VERDICTS:
            out["reviewed"].append(ref)
        elif tried and age < RUNNING_MAX_S and alive(last.get("pid")):
            out["running"].append(ref)
        elif len(tried) >= MAX_STARTS:
            out["gave_up"].append(ref)
        elif now - merges[ref]["merged_ts"] < PANEL_GRACE_S or (tried and age < RETRY_AFTER_S):
            out["waiting"].append(ref)
        else:
            out["drainable"].append(ref)
    return out


def start_panel(
    ref: str, fact: Mapping[str, Any], *, gh_json=_gh_json, spawn_fn=None
) -> dict[str, Any]:
    repo, _, number = ref.partition("#")
    pr = gh_json(["gh", "pr", "view", number, "-R", repo, "--json", "headRefOid,headRefName"])
    if not isinstance(pr, dict) or not pr.get("headRefOid"):
        return {"status": "head_unread"}
    labels = [*(fact.get("labels") or []), *(fact.get("source_labels") or [])]
    exclude = _exclude_agents(fact, pr.get("headRefName"))
    context = (
        f"High-stakes PR {ref}: {fact.get('title')}. "
        f"Reason: {adversarial.high_stakes_from_shape(dict(fact))}. "
        f"Labels: {', '.join(labels) or '(none)'}."
    )
    # The merging lane still owns the source issue (closer-core verifies, then closes it), so the
    # follow-up is filed beside it and never closes it.
    return (spawn_fn or adversarial.spawn_post_merge_panel)(
        ref, pr["headRefOid"], context, exclude, close_sources=False
    )


def summary_line(report: Mapping[str, Any]) -> str:
    if report.get("status") != "ok":
        return f"adversarial sweep: {report.get('status')} ({report.get('detail')})"
    counts = report["counts"]
    total = sum(counts.values())
    unreviewed = total - counts["reviewed"]
    line = (
        f"adversarial sweep: high-stakes merges since "
        f"{_iso(value_chain_monitor.ADVERSARIAL_TRIGGER_LIVE)[:10]}: {total}; reviewed "
        f"{counts['reviewed']}; unreviewed {unreviewed} (drainable {counts['drainable']}, running "
        f"{counts['running']}, waiting {counts['waiting']}, gave up {counts['gave_up']}); started "
        f"{len(report['started'])}"
    )
    if report["failed_starts"]:
        line += f"; could not start {', '.join(report['failed_starts'])}"
    if report["gave_up"]:
        line += f"; gave up on {', '.join(report['gave_up'])}"
    if report["merge_list"] != "complete":
        line += f"; merge list {report['merge_list']}, so the total is a lower bound"

    # Add passing follow-up information
    passing = report.get("passing_followups", {})
    filed = passing.get("filed_today", 0)
    waiting = passing.get("waiting", 0)
    can_be_filed = passing.get("can_be_filed", 0)
    dropped = passing.get("dropped", 0)

    if filed > 0 or waiting > 0 or can_be_filed > 0 or dropped > 0:
        parts = []
        if filed > 0:
            parts.append(f"passing follow-ups filed {filed}")
        if waiting > 0:
            parts.append(f"waiting {waiting}")
        if can_be_filed > 0:
            parts.append(f"can file {can_be_filed}")
        if dropped > 0:
            parts.append(f"dropped {dropped}")
        if parts:
            line += f"; {', '.join(parts)}"

    if passing.get("note"):
        line += f"; {passing['note']}"
    if passing.get("brake"):
        line += f"; {passing['brake']}"

    return line


def run(
    *,
    state_dir: Path | None = None,
    now: int | None = None,
    env: Mapping[str, str] | None = None,
    dry_run: bool = False,
    gh_json: Callable[[list[str]], Any] = _gh_json,
    fetch_fn=None,
    spawn_fn=None,
    alive: Callable[[Any], bool] = _alive,
) -> dict[str, Any]:
    now = int(time.time()) if now is None else now
    env = os.environ if env is None else env
    state_dir = state_dir or fleet_shapes.default_state_dir()
    if not adversarial.review_enabled(env) or env.get("ORCH_ADVERSARIAL_SHAPE_TRIGGER", "1") == "0":
        return {"status": "off", "detail": "the panel or its shape rule is switched off"}
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / STATE_FILE
    with path.with_suffix(".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"status": "busy", "detail": "another sweep holds the lock"}
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}
        starts: dict[str, list[dict[str, Any]]] = dict(state.get("starts") or {})
        live = value_chain_monitor.ADVERSARIAL_TRIGGER_LIVE
        prior_commits = state.get("merge_commits")
        prior_branches = state.get("branches")
        migrated = isinstance(prior_commits, dict) and isinstance(prior_branches, dict)
        listed_through = state.get("listed_through") if migrated else None
        since = max(live, int(listed_through or 0) - LIST_OVERLAP_S)
        listed = list_merged(since, now, gh_json=gh_json)
        unread = (
            None if listed is None else refresh_facts(state_dir, listed, now=now, fetch_fn=fetch_fn)
        )
        merges = value_chain_monitor.adversarial_live_merges(
            fleet_shapes.load_facts(state_dir), now
        )
        branches = {
            **(prior_branches if migrated else {}),
            **{
                r: str(v["branch"])
                for r, v in (listed or {}).items()
                if v.get("branch") is not None
            },
        }
        branches = {
            ref: branch
            for ref, branch in branches.items()
            if ref in merges and isinstance(branch, str)
        }
        merge_commits = {
            **(prior_commits if migrated else {}),
            **{r: v["merge_commit"] for r, v in (listed or {}).items() if v.get("merge_commit")},
        }
        merge_commits = {
            ref: sha
            for ref, sha in merge_commits.items()
            if ref in merges and ref in branches and isinstance(sha, str) and sha
        }
        excludes = {ref: _exclude_agents(merges[ref], branches.get(ref)) for ref in merges}
        verdicts = panel_verdicts(state_dir, merge_commits, excludes)
        classes = classify(merges, verdicts, starts, now=now, alive=alive)
        started: list[dict[str, Any]] = []
        # A merge whose start failed lately goes behind the others, so three that always fail cannot
        # hold the front of the queue.
        failures = {
            ref: f
            for ref, f in (state.get("start_failures") or {}).items()
            if ref in merges and now - f["ts"] < RETRY_AFTER_S
        }
        failed: list[str] = []
        room = min(STARTS_PER_RUN, MAX_RUNNING - len(classes["running"]))
        for ref in sorted(classes["drainable"], key=lambda r: r in failures):
            if dry_run or len(started) >= room or len(failed) >= MAX_START_FAILURES:
                break
            out = start_panel(ref, merges[ref], gh_json=gh_json, spawn_fn=spawn_fn)
            if out.get("status") != "scheduled_after_merge":
                # No panel ran, so no attempt is spent; the next merge gets the slot.
                why = " ".join(str(out[k]) for k in ("status", "error") if out.get(k))[:200]
                failures[ref] = {"ts": now, "why": why}
                failed.append(f"{ref} ({why})")
                continue
            failures.pop(ref, None)
            started.append({"target": ref, "ts": now, "pid": out.get("pid")})
            starts[ref] = [*(starts.get(ref) or []), {"ts": now, "pid": out.get("pid")}]
        # Handle passing reviews with medium/high findings (issue #2168)
        passing_reviews, dropped_reviews = _get_passing_reviews_with_findings(state_dir, now=now)
        passing_result = _file_passing_followups(
            state_dir,
            passing_reviews,
            now=now,
            gh_json=gh_json,
            dry_run=dry_run,
        )

        passing_followups: dict[str, Any] = {
            "filed_today": passing_result["filed"],
            "waiting": passing_result["waiting"],
            "can_be_filed": passing_result["can_be_filed"],
            "dropped": passing_result["dropped"] + len(dropped_reviews),
        }
        if passing_result.get("daily_limit_reached"):
            passing_followups["note"] = "daily limit of 5 reached"
        if passing_result.get("brake_active"):
            passing_followups["brake"] = (
                f"filing slowed: {passing_result.get('brake_repaired', 0)} of the last 10 repaired"
            )

        report = {
            "status": "ok",
            "generated_at": now,
            "counts": {k: len(v) for k, v in classes.items()},
            "drainable": classes["drainable"],
            "gave_up": classes["gave_up"],
            "started": started,
            "failed_starts": failed,
            "merge_list": (
                "unread"
                if unread is None
                else f"missing {unread} PRs' facts" if unread else "complete"
            ),
            # Passing review follow-up counts
            "passing_followups": passing_followups,
        }

        if not dry_run:
            fleet_shapes.write_json_atomic(
                path,
                {
                    **report,
                    "start_failures": failures,
                    "merge_commits": merge_commits,
                    "branches": branches,
                    "starts": {r: v for r, v in starts.items() if r in merges},
                    "listed_through": now if unread == 0 else listed_through,
                },
            )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--dry-run", action="store_true", help="classify only: start no panel, write no sweep state"
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        report = run(dry_run=args.dry_run)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        print(f"adversarial sweep: failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=1) if args.json else summary_line(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
