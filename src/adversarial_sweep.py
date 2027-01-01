#!/usr/bin/env python3
"""Drain the high-stakes merge review backlog across all fleet merge paths.

Until 2026-12-22 a panel ran only where the merging code asked for one. merge-loop sessions did;
closer-core passed `skip_immediate_advisory=True`, and a merge made any other way asked nobody. Of 160
high-stakes merges since 2026-12-06, 59 got a panel: 58 of 84 outside the closer lane and 1 of 76 in
it. The panel itself works (34 BLOCKED, 32 fixed by a merged PR), so the break was the caller.

A flag per merge path would be forgotten by the next path. This reads the POPULATION instead: the
merges GitHub lists, the monitor's own high-stakes rule
(`value_chain_monitor.adversarial_live_merges`), minus the targets that hold a conclusive panel
verdict. The sweep starts with the largest product changes, through the path merge_guard uses
(`adversarial.spawn_post_merge_panel`: detached, advisory, BLOCKED files one follow-up issue).

Latched-gate answers. (1) A recorded conclusive verdict removes a merge from the backlog. (2) The
sweep runs whatever the backlog is; nothing waits on it. (3) Backlog and demand are one function over
one facts file. (4) Drained it prints `waiting 0`. Merges that MAX_STARTS panels could not judge
are `gave_up`. Merges that expire before a first start are `not_read`. Both still count as unreviewed.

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
import pass_followups
import value_chain_monitor
from partitioned_review import diff_file_priority

STATE_FILE = "adversarial-sweep.json"
LIST_SLICE_S = 7 * 86400  # one GitHub search returns at most 1,000 rows; a fleet week is ~320
LIST_OVERLAP_S = 86400
PANEL_GRACE_S = 2 * 3600  # merge_guard's own detached panel (median 13 min) may still be running
RUNNING_MAX_S = 6 * 3600  # a recycled pid cannot hold a slot longer than this
RETRY_AFTER_S = 12 * 3600  # an inconclusive panel is usually a provider out of capacity
MAX_STARTS = 3
MAX_START_FAILURES = 3  # one run: an outage must not walk the whole backlog inside the tick
# 2026-12-31: 77 merges arrived and 48 reviews started, so 336 waited and the line could only grow. A
# review takes 1.5 minutes (90% under 2.7), so the 8 of one pass are over before the next pass.
MAX_RUNNING = 8
DAY_S = 86400
MAX_STARTS_PER_DAY = 112  # the 14 passes a day (measured 2026-12-30) times MAX_RUNNING
FIRST_START_WINDOW_S = 3 * DAY_S
FOLLOWUP_LIMIT = 30
FOLLOWUP_PREFIX = adversarial.FOLLOWUP_TITLE.partition(":")[0]

LIST_QUERY = (
    "query($q:String!,$after:String){search(query:$q,type:ISSUE,first:100,after:$after){"
    "issueCount pageInfo{hasNextPage endCursor} nodes{... on PullRequest{"
    "number headRefName headRefOid mergeCommit{oid} mergedAt author{login} "
    "repository{nameWithOwner}}}}}"
)
FOLLOWUP_QUERY = (
    "query($q:String!){search(query:$q,type:ISSUE,first:100){"
    "issueCount nodes{... on Issue{title}}}}"
)


def fleet_repos() -> list[str]:
    from backlog import SUPPORTED_REPOS

    return [r for r in SUPPORTED_REPOS if r.lower() != "stranske/collab-admin"]


def _gh_json(args: list[str]) -> Any:
    return fleet_shapes._gh_json(args, timeout=60)


def _iso(ts: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def open_followups(gh_json: Callable[[list[str]], Any]) -> int | None:
    """Count exact title prefixes from one search, or mark an incomplete result unread."""
    repos = " ".join(f"repo:{repo}" for repo in fleet_repos())
    query = f'is:issue is:open in:title "{FOLLOWUP_PREFIX}" {repos}'
    data = gh_json(["gh", "api", "graphql", "-f", f"query={FOLLOWUP_QUERY}", "-f", f"q={query}"])
    try:
        if data.get("errors"):
            return None
        search = data["data"]["search"]
        nodes = search["nodes"]
        if len(nodes) == search["issueCount"]:
            return sum(node["title"].startswith(FOLLOWUP_PREFIX) for node in nodes)
    except (AttributeError, KeyError, TypeError):
        pass
    return None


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


def panel_review_times(
    state_dir: Path,
    heads: Mapping[str, str],
    excludes: Mapping[str, set[str] | frozenset[str]] | None = None,
) -> dict[str, int | None]:
    """Earliest conclusive review per target, at its merged commit and outside its excluded authors: a
    pre-merge PR-head verdict or an author-reviewed verdict says nothing about the merged commit,
    and an unknown merge commit matches none (a panel at a commit already judged reuses the
    verdict, so that costs nothing). An unlistable folder or a torn record raises: an unread panel
    must not read as an unreviewed merge."""
    out: dict[str, int | None] = {}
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
        if str(result.get("verdict") or "").upper() in adversarial.CONCLUSIVE_VERDICTS:
            previous = out.setdefault(target, None)
            timestamp = doc.get("recorded_at")
            if type(timestamp) is int and (previous is None or timestamp < previous):
                out[target] = timestamp
    return out


def _alive(pid: Any) -> bool:
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        return False
    return True


def product_lines(fact: Mapping[str, Any]) -> int:
    """Rank by file-level product churn when all files fit in the GitHub facts response."""
    changes = fact.get("file_changes")
    total = fact.get("files_total")
    if (
        type(total) is not int
        or total > 100
        or not isinstance(changes, dict)
        or total != len(changes)
    ):
        return (fact.get("additions") or 0) + (fact.get("deletions") or 0)
    return sum(
        lines
        for path, lines in changes.items()
        if diff_file_priority(path) == 0
        and fleet_shapes.path_class(path) not in {"tests", "docs", "bookkeeping"}
    )


def classify(
    merges: Mapping[str, Mapping[str, Any]],
    reviews: Mapping[str, int | None],
    starts: Mapping[str, list[dict[str, Any]]],
    not_read: Mapping[str, int],
    *,
    now: int,
    alive: Callable[[Any], bool] = _alive,
) -> dict[str, list[str]]:
    """Each high-stakes merge in exactly one class, with eligible starts ranked by product churn."""
    out: dict[str, list[str]] = {
        k: [] for k in ("reviewed", "running", "waiting", "gave_up", "not_read", "drainable")
    }
    for ref, fact in merges.items():
        tried = starts.get(ref) or []
        last = tried[-1] if tried else {}
        age = now - int(last.get("ts") or 0)
        if ref in reviews:
            out["reviewed"].append(ref)
        elif ref in not_read:
            out["not_read"].append(ref)
        elif tried and age < RUNNING_MAX_S and alive(last.get("pid")):
            out["running"].append(ref)
        elif len(tried) >= MAX_STARTS:
            out["gave_up"].append(ref)
        elif now - fact["merged_ts"] < PANEL_GRACE_S or (tried and age < RETRY_AFTER_S):
            out["waiting"].append(ref)
        else:
            out["drainable"].append(ref)
    out["drainable"].sort(
        key=lambda ref: (-product_lines(merges[ref]), -merges[ref]["merged_ts"], ref)
    )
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
    followups = report["open_followups"]
    day = report["last_24h"]
    line = (
        f"adversarial sweep: high-stakes merges since "
        f"{_iso(value_chain_monitor.ADVERSARIAL_TRIGGER_LIVE)[:10]}: {total}; reviewed "
        f"{counts['reviewed']}; unreviewed {unreviewed} (drainable {counts['drainable']}, running "
        f"{counts['running']}, grace or retry {counts['waiting']}, gave up {counts['gave_up']}, "
        f"not read {counts['not_read']}); started {len(report['started'])}; "
        f"waiting {report['waiting']}, can start now {report['can_start_now']}, "
        f"open follow-ups {followups if followups is not None else 'unread'} (limit {FOLLOWUP_LIMIT}); "
        f"last 24h: arrived {day['arrived']}, started for the first time {day['first_starts']}, "
        f"reviewed without a sweep start {day['reviewed_elsewhere']}, dropped as not read {day['dropped']}"
    )
    if report["failed_starts"]:
        line += f"; could not start {', '.join(report['failed_starts'])}"
    if report["gave_up"]:
        line += f"; gave up on {', '.join(report['gave_up'])}"
    if report["merge_list"] != "complete":
        line += f"; merge list {report['merge_list']}, so the total is a lower bound"
    if report.get("passed"):
        line += f"\n{pass_followups.line(report['passed'])}"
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
    followup_gh=None,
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
        reviews = panel_review_times(state_dir, merge_commits, excludes)
        first_seen = {
            ref: ts
            for ref, ts in (state.get("first_seen") or {}).items()
            if ref in merges or now - ts <= value_chain_monitor.WINDOW_DAYS * DAY_S
        }
        not_read = {
            ref: ts for ref, ts in (state.get("not_read") or {}).items() if ref in first_seen
        }
        for ref in merges:
            first_seen.setdefault(ref, now)
            if (
                ref not in reviews
                and not starts.get(ref)
                and now - first_seen[ref] >= FIRST_START_WINDOW_S
            ):
                not_read.setdefault(ref, now)
        classes = classify(merges, reviews, starts, not_read, now=now, alive=alive)
        started: list[dict[str, Any]] = []
        # A merge whose start failed lately goes behind the others, so three that always fail cannot
        # hold the front of the queue.
        failures = {
            ref: f
            for ref, f in (state.get("start_failures") or {}).items()
            if ref in merges and now - f["ts"] < RETRY_AFTER_S
        }
        failed: list[str] = []
        followups = open_followups(gh_json)
        recent = now - DAY_S
        recent_starts = sum(
            recent < entry["ts"] <= now for entries in starts.values() for entry in entries
        )
        per_pass = 1 if followups is None or followups > FOLLOWUP_LIMIT else MAX_RUNNING
        room = max(
            0,
            min(
                per_pass, MAX_RUNNING - len(classes["running"]), MAX_STARTS_PER_DAY - recent_starts
            ),
        )
        waiting = sum(
            not starts.get(ref) for key in ("waiting", "drainable") for ref in classes[key]
        )
        first_started = 0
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
            first_started += not starts.get(ref)
            starts[ref] = [*(starts.get(ref) or []), {"ts": now, "pid": out.get("pid")}]
        last_24h = {
            "arrived": sum(recent < first_seen[ref] <= now for ref in merges),
            "first_starts": sum(
                recent < entries[0]["ts"] <= now for entries in starts.values() if entries
            ),
            "reviewed_elsewhere": sum(
                # Already-reviewed arrivals enter and leave the waiting population on the same pass.
                recent < max(first_seen[ref], timestamp) <= now
                for ref, timestamp in reviews.items()
                if timestamp is not None and not starts.get(ref) and ref not in not_read
            ),
            "dropped": sum(recent < ts <= now for ts in not_read.values()),
        }
        report = {
            "status": "ok",
            "generated_at": now,
            "counts": {k: len(v) for k, v in classes.items()},
            "drainable": classes["drainable"],
            "gave_up": classes["gave_up"],
            "waiting": waiting - first_started,
            "can_start_now": min(room, len(classes["drainable"])),
            "open_followups": followups,
            "last_24h": last_24h,
            "started": started,
            "failed_starts": failed,
            "merge_list": (
                "unread"
                if unread is None
                else f"missing {unread} PRs' facts" if unread else "complete"
            ),
        }
        if not dry_run:
            fleet_shapes.write_json_atomic(
                path,
                {
                    **report,
                    "start_failures": failures,
                    "merge_commits": merge_commits,
                    "branches": branches,
                    "starts": {
                        ref: entries
                        for ref, entries in starts.items()
                        if ref in first_seen or any(recent < entry["ts"] for entry in entries)
                    },
                    "first_seen": first_seen,
                    "not_read": not_read,
                    "listed_through": now if unread == 0 else listed_through,
                },
            )
        # After the sweep's own state is stored, so that a fault here cannot forget a started panel.
        report["passed"] = pass_followups.step(state_dir, now=now, gh=followup_gh, dry_run=dry_run)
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
