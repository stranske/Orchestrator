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
import pass_followups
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
