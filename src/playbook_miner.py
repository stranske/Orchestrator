#!/usr/bin/env python3
"""playbook_miner.py - mine repo-playbook CANDIDATE rules from recurring failures on agent PRs.

Owner decision 2026-12-12 (repo-playbook, option A "Keep, mine rules"): the playbook's content stops
being a hand-written seed and becomes rules mined from the fleet's own recurring, repo-specific
failures, each tied to the FAILURE SIGNATURE (a machine check) it targets, so a rule can be scored
and expired by machine with no human approval.

This module is Gate 0 of that restart, and it is read-only: it reads GitHub (agent PRs, their
commits, check runs and review comments) and closer-core's outcome log, and writes only a candidate
file. It never edits the playbook registry, dispatches, or activates anything (CLAUDE.md §2: a
compiler emits candidates with provenance, counterexamples, a TTL and a tombstone path).

Sources, one machine check each (a signature is (repo, check)):
  S1 autofix  - a bot commit on the PR whose headline names autofix (the repo's autofix workflow had
                to repair the agent's push).
  S2 ci       - a check run that FAILED on one commit of the PR and PASSED on a later commit (the
                agent caused the failure and paid a round to repair it).
  S3 review   - CHANGES_REQUESTED review bodies and review-thread opening comments that carry a
                repo_knowledge signal word, clustered per repo by repo_knowledge's token similarity.
  S4 closer   - closer-core followup/parked reasons on the PR, clustered per repo the same way.

Dedup (2026-12-12): repo_knowledge.suggest_from_* cluster comment TEXT but have no caller and no
per-PR recurrence count; pattern_miner mines successful completion episodes and explicitly emits no
playbooks; capability_compiler compiles a playbook candidate only from durable-SUCCESS subjects.
None reads failure signatures, so this module is new and reuses repo_knowledge's text helpers.

    python3 src/playbook_miner.py run --days 90           # fetch, mine, write candidates
    python3 src/playbook_miner.py gate0 [--candidates P]  # the Gate 0 reading from a written file
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import feedback

ORCH_STATE = Path(os.environ.get("ORCH_STATE_DIR", str(feedback.LOCAL_RUNTIME)))
OUT_DIR = ORCH_STATE / "playbook-miner"
CANDIDATES_PATH = OUT_DIR / "candidates.json"
# The rule set a trial arm reads. A trial freezes its own copy here, so a later miner run cannot
# change the treatment half-way through (unset: the latest candidates).
ARM_CANDIDATES = os.environ.get("PLAYBOOK_MINER_ARM_CANDIDATES", "")
CLOSER_OUTCOMES = Path(
    os.environ.get(
        "ORCH_CLOSER_OUTCOMES",
        str(Path.home() / ".codex" / "orchestrator" / "closer-core" / "outcomes.jsonl"),
    )
)
SCHEMA = "orchestrator.playbook-miner-candidates"
VERSION = 1
DAY = 86400

# The pre-registered Gate 0 rule (2026-12-12, CHECKPOINT-restart-playbook.md), as constants so the
# reading and the candidate admission cannot drift apart.
MIN_PRS = 3
MIN_SPAN_DAYS = 3
GATE0_MIN_SIGNATURES = 5
ADMISSION_WINDOW_DAYS = 30
CANDIDATE_TTL_DAYS = 60

AGENT_BRANCH_PREFIXES = (
    "codex/",
    "claude/",
    "gemini/",
    "cursor/",
    "vibe/",
    "aider/",
    "copilot/",
    "agent/",
    "agents/",
    "opencode/",
    "qwen/",
    "kimi/",
    "mistral/",
)
NOT_AGENT_LABELS = frozenset({"workflow:source-sync", "dependencies"})
AUTOFIX_HEADLINE = re.compile(r"\bautofix\b|\bauto-fix\b|\bautoformat", re.I)
BOT_SUFFIX = "[bot]"
TEST_JOB = re.compile(
    r"test|pytest|python ci /? ?python 3|coverage|unit|smoke|e2e|acceptance", re.I
)
CONVENTION_JOB = re.compile(
    r"lint|format|black|ruff|isort|mypy|pyright|type|style|doc|actionlint|zizmor|pre-commit|"
    r"prettier|eslint|markdown|yaml|shellcheck|floor|schema|validate",
    re.I,
)
# Aggregate checks restate other checks' failures; counting them would double one failure.
AGGREGATE_JOB = re.compile(
    r"^(gate|summary|gate-summary|ci|required|all checks)\b|/ ?summary$", re.I
)


def is_agent_pr(pr: dict) -> bool:
    labels = {str(n.get("name") or "") for n in (pr.get("labels") or {}).get("nodes") or []}
    if labels & NOT_AGENT_LABELS:
        return False
    head = str(pr.get("headRefName") or "")
    return head.startswith(AGENT_BRANCH_PREFIXES) or any(x.startswith("agent:") for x in labels)


def _ts(value: str | None) -> int:
    if not value:
        return 0
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def job_class(name: str) -> str:
    """'aggregate' (not counted at all), 'test' (reported, not counted) or 'convention'."""
    if AGGREGATE_JOB.search(name.strip()):
        return "aggregate"
    if CONVENTION_JOB.search(name) and not TEST_JOB.search(name):
        return "convention"
    if TEST_JOB.search(name):
        return "test"
    return "other"


# ---- occurrences from one PR -------------------------------------------------------------------


def _commits(pr: dict) -> list[dict]:
    nodes = (pr.get("commits") or {}).get("nodes") or []
    return [n["commit"] for n in nodes if isinstance(n, dict) and isinstance(n.get("commit"), dict)]


def _check_states(commit: dict) -> dict[str, str]:
    rollup = commit.get("statusCheckRollup") or {}
    out: dict[str, str] = {}
    for node in (rollup.get("contexts") or {}).get("nodes") or []:
        if isinstance(node, dict) and node.get("name") and node.get("conclusion"):
            out[str(node["name"])] = str(node["conclusion"])
    return out


def pr_occurrences(repo: str, pr: dict) -> list[dict]:
    """S1 and S2 occurrences on one agent PR (at most one per signature per PR)."""
    ref = f"{repo}#{pr.get('number')}"
    created = _ts(pr.get("createdAt"))
    out: dict[str, dict] = {}
    commits = _commits(pr)
    for commit in commits:
        author = commit.get("author") or {}
        login = str((author.get("user") or {}).get("login") or author.get("name") or "")
        headline = str(commit.get("messageHeadline") or "")
        if (
            login.endswith(BOT_SUFFIX)
            and AUTOFIX_HEADLINE.search(headline)
            and "bootstrap" not in headline.lower()
        ):
            key = f"autofix:{repo}"
            out.setdefault(
                key,
                {
                    "signature": key,
                    "repo": repo,
                    "source": "autofix",
                    "klass": "convention",
                    "check": "a bot autofix commit lands on the agent's PR",
                    "pr": ref,
                    "ts": _ts(commit.get("committedDate")) or created,
                    "evidence": f"{ref}@{str(commit.get('oid') or '')[:12]}: {headline[:120]}",
                },
            )
    failed_at: dict[str, tuple[int, str]] = {}
    for index, commit in enumerate(commits):
        for name, conclusion in _check_states(commit).items():
            if conclusion == "FAILURE":
                failed_at.setdefault(name, (index, str(commit.get("oid") or "")[:12]))
            elif conclusion == "SUCCESS" and name in failed_at and failed_at[name][0] < index:
                klass = job_class(name)
                if klass == "aggregate":
                    continue
                key = f"ci:{repo}:{name}"
                out.setdefault(
                    key,
                    {
                        "signature": key,
                        "repo": repo,
                        "source": "ci",
                        "klass": klass,
                        "check": f"check run `{name}` fails on an agent commit",
                        "pr": ref,
                        "ts": _ts(commit.get("committedDate")) or created,
                        "evidence": (
                            f"{ref}: `{name}` failed at {failed_at[name][1]}, passed at "
                            f"{str(commit.get('oid') or '')[:12]}"
                        ),
                    },
                )
    return list(out.values())


def review_texts(pr: dict) -> list[tuple[str, str, int]]:
    """(text, author, event_ts) for CHANGES_REQUESTED bodies and review-thread opening comments."""
    texts: list[tuple[str, str, int]] = []
    for node in (pr.get("reviews") or {}).get("nodes") or []:
        if not isinstance(node, dict) or not str(node.get("body") or "").strip():
            continue
        # Windows cached before 2026-12-12 17:24Z carry no event time: fall back to the PR's.
        ts = _ts(node.get("submittedAt")) or _ts(pr.get("createdAt"))
        if ts <= 0:
            continue
        texts.append((str(node["body"]), str((node.get("author") or {}).get("login") or ""), ts))
    for thread in (pr.get("reviewThreads") or {}).get("nodes") or []:
        for node in ((thread or {}).get("comments") or {}).get("nodes") or []:
            if not isinstance(node, dict) or not str(node.get("body") or "").strip():
                continue
            ts = _ts(node.get("createdAt")) or _ts(pr.get("createdAt"))
            if ts <= 0:
                continue
            texts.append(
                (str(node["body"]), str((node.get("author") or {}).get("login") or ""), ts)
            )
    return texts


# ---- text clustering (S3, S4): repo_knowledge's own similarity, per repo -------------------------


def _strip_markup(text: str) -> str:
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"https?://\S+", " ", text)
    return " ".join(text.split())


def cluster_texts(
    items: Iterable[dict], *, similarity: Callable[[str, str], float], threshold: float
) -> list[list[dict]]:
    """Greedy single-pass clustering: an item joins the first cluster whose seed it matches."""
    clusters: list[list[dict]] = []
    for item in items:
        for cluster in clusters:
            if similarity(item["text"], cluster[0]["text"]) >= threshold:
                cluster.append(item)
                break
        else:
            clusters.append([item])
    return clusters


def text_occurrences(source: str, repo: str, items: list[dict]) -> list[dict]:
    """S3/S4: one occurrence per (cluster, PR); the cluster's seed text is the candidate text."""
    import repo_knowledge

    kept = [
        i
        for i in items
        if len(i["text"]) >= 20
        and (source == "closer" or repo_knowledge._note_has_signal(i["text"]))
    ]
    out: list[dict] = []
    clusters = cluster_texts(
        kept,
        similarity=repo_knowledge._token_similarity,
        threshold=repo_knowledge.FUZZY_DUPLICATE_THRESHOLD,
    )
    for cluster in clusters:
        seed = cluster[0]["text"]
        key = f"{source}:{repo}:{repo_knowledge._cluster_key(seed)}:{_digest(seed)[:8]}"
        seen: set[str] = set()
        for item in cluster:
            if item["pr"] in seen:
                continue
            seen.add(item["pr"])
            out.append(
                {
                    "signature": key,
                    "repo": repo,
                    "source": source,
                    "klass": "convention",
                    "check": f"{source} text matches this cluster's seed at similarity >= "
                    f"{repo_knowledge.FUZZY_DUPLICATE_THRESHOLD}",
                    "pr": item["pr"],
                    "ts": item["ts"],
                    "evidence": f"{item['pr']}: {item['text'][:200]}",
                    "seed_text": seed[:600],
                }
            )
    return out


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def closer_items(path: Path, agent_prs: dict[str, dict], since: int) -> dict[str, list[dict]]:
    """closer-core followup/parked reasons, per repo, for agent PRs in the population."""
    by_repo: dict[str, list[dict]] = defaultdict(list)
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return by_repo
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if row.get("disposition") not in ("followup", "parked") or not row.get("pr"):
            continue
        repo = str(row.get("issue") or "").split("#", 1)[0]
        ref = f"{repo}#{row['pr']}"
        ts = int(float(row.get("ts") or 0))
        if ref not in agent_prs or ts < since:
            continue
        by_repo[repo].append(
            {"text": _strip_markup(str(row.get("rule") or "")), "pr": ref, "ts": ts}
        )
    return by_repo


# ---- aggregation -------------------------------------------------------------------------------


def rule_text(source: str, repo: str, occurrences: list[dict]) -> str:
    n = len({o["pr"] for o in occurrences})
    if source == "autofix":
        return (
            f"Format and lint with this repo's own configuration before pushing: {n} agent PRs in "
            f"{repo} needed a bot autofix commit after the agent's push."
        )
    if source == "ci":
        name = occurrences[0]["signature"].split(":", 2)[2]
        return (
            f"Before pushing, run locally what the CI check `{name}` runs: it failed on an agent "
            f"commit and had to be repaired on {n} agent PRs in {repo}."
        )
    return " ".join(str(occurrences[0].get("seed_text") or "").split())[:600]


def aggregate(occurrences: list[dict], agent_prs: dict[str, dict], *, now: int) -> list[dict]:
    """One candidate per signature, with provenance, counterexamples, TTL and tombstone."""
    by_sig: dict[str, list[dict]] = defaultdict(list)
    for occ in occurrences:
        by_sig[occ["signature"]].append(occ)
    prs_by_repo: dict[str, list[str]] = defaultdict(list)
    for ref, pr in agent_prs.items():
        prs_by_repo[ref.split("#", 1)[0]].append(ref)
    candidates = []
    for sig, occs in sorted(by_sig.items()):
        first: dict[str, dict] = {}
        for occ in sorted(occs, key=lambda o: o["ts"]):
            first.setdefault(occ["pr"], occ)
        hits = list(first.values())
        stamps = [o["ts"] for o in hits]
        span = (max(stamps) - min(stamps)) / DAY if stamps else 0.0
        recent = {o["pr"] for o in hits if o["ts"] >= now - ADMISSION_WINDOW_DAYS * DAY}
        repo = hits[0]["repo"]
        hit_refs = {o["pr"] for o in hits}
        without = sorted(r for r in prs_by_repo.get(repo, []) if r not in hit_refs)
        independent = len(hits) >= MIN_PRS and span >= MIN_SPAN_DAYS
        candidates.append(
            {
                "rule_id": "pbm-" + _digest(sig)[:16],
                "signature": sig,
                "repo": repo,
                "source": hits[0]["source"],
                "klass": hits[0]["klass"],
                "check": hits[0]["check"],
                "candidate_text": rule_text(hits[0]["source"], repo, hits),
                "prs": len(hits),
                "span_days": round(span, 1),
                "prs_last_30d": len(recent),
                "independent": independent,
                "counted_for_gate0": independent and hits[0]["klass"] == "convention",
                "admissible_30d": len(recent) >= MIN_PRS,
                "first_seen": min(stamps),
                "last_seen": max(stamps),
                "provenance": [
                    {"pr": o["pr"], "ts": o["ts"], "evidence": o["evidence"]}
                    for o in sorted(hits, key=lambda o: o["ts"])
                ][:25],
                # Agent PRs in the same repo and window where the signature did NOT occur.
                "counterexamples": {"count": len(without), "sample": without[-5:]},
                "status": "candidate",
                "expires_at": max(stamps) + CANDIDATE_TTL_DAYS * DAY,
                "tombstone": "candidate only: nothing installed; delete this entry or let it "
                "expire (expires_at); the registry is untouched",
            }
        )
    return candidates


def gate0_reading(candidates: list[dict], meta: dict) -> dict:
    counted = [c for c in candidates if c.get("counted_for_gate0")]
    test_class = [c for c in candidates if c.get("independent") and c.get("klass") != "convention"]
    by_source: dict[str, int] = defaultdict(int)
    for c in counted:
        by_source[c["source"]] += 1
    verdict = "PASS" if len(counted) >= GATE0_MIN_SIGNATURES else "FAIL"
    # Signatures are per repo, so an unread repo can only ADD to the count: a PASS on a partial read
    # stands, a FAIL does not. Never print FAIL for "could not read" (one sentinel, two meanings).
    if verdict == "FAIL" and meta.get("errors"):
        verdict = "INCOMPLETE"
    if verdict == "INCOMPLETE":
        broke = f"{len(meta['errors'])} repos unread; re-run (the cache keeps finished windows)"
    elif not meta.get("agent_prs"):
        broke = "no agent PRs read"
    elif not candidates:
        broke = "no failure signature on any agent PR"
    elif not counted and test_class:
        broke = "recurrence only in test-class or other non-convention checks"
    elif not counted:
        broke = "no signature recurs on >=3 PRs over >=3 days"
    else:
        broke = None
    return {
        "verdict": verdict,
        "rule": f">= {GATE0_MIN_SIGNATURES} convention-class signatures, each on >= {MIN_PRS} "
        f"distinct agent PRs spanning >= {MIN_SPAN_DAYS} days",
        "counted": len(counted),
        "counted_by_source": dict(sorted(by_source.items())),
        "counted_repos": sorted({c["repo"] for c in counted}),
        "admissible_30d": sum(bool(c.get("admissible_30d")) for c in counted),
        "independent_not_counted": len(test_class),
        "signatures_seen": len(candidates),
        "first_break": None if verdict == "PASS" else broke,
        **{k: meta[k] for k in ("agent_prs", "prs_read", "repos", "days", "errors") if k in meta},
    }


# ---- the trial arm (2026-12-12): the mined rules as a brief block ---------------------------------
# The signature-scored trial compares this block against no rule, on replayed issues of repos that
# have counted rules. It reads the candidate file only; production injection is unchanged until a
# rule passes that trial (owner decision 2026-12-12: delivery stays the prompt block during the test).
MINED_HEADER = "MINED REPO RULES ("
MINED_MAX_RULES = 5


def load_candidates(path: Path | None = None) -> list[dict]:
    try:
        chosen = path or (Path(ARM_CANDIDATES) if ARM_CANDIDATES else CANDIDATES_PATH)
        return list(json.loads(chosen.read_text()).get("candidates") or [])
    except (OSError, ValueError):
        return []


def mined_block(context: dict, *, path: Path | None = None, now: int | None = None) -> str | None:
    """The counted, unexpired rules for the target's repo, or None where it has none."""
    repo = str(context.get("target") or "").split("#", 1)[0]
    if not repo:
        return None
    current = int(time.time()) if now is None else now
    rules = [
        c
        for c in load_candidates(path)
        if c.get("repo") == repo
        and c.get("counted_for_gate0")
        and int(c.get("expires_at") or 0) > current
    ]
    if not rules:
        return None
    rules.sort(key=lambda c: (-int(c.get("prs") or 0), str(c.get("signature"))))
    lines = [f"{MINED_HEADER}{repo}) - failures agents here have repeatedly caused:"]
    lines += [f"- {' '.join(str(c['candidate_text']).split())}" for c in rules[:MINED_MAX_RULES]]
    return "\n".join(lines)


# ---- GitHub fetch ------------------------------------------------------------------------------

PR_QUERY = """
query($q:String!,$after:String){rateLimit{cost remaining resetAt}
 search(query:$q,type:ISSUE,first:5,after:$after){
 pageInfo{hasNextPage endCursor} nodes{... on PullRequest{number createdAt headRefName
 labels(first:20){nodes{name}}
 commits(first:100){nodes{commit{id oid committedDate messageHeadline author{name user{login}}
  statusCheckRollup{contexts(first:60){totalCount pageInfo{hasNextPage endCursor}
   nodes{... on CheckRun{name conclusion}}}}}}}
 reviews(states:CHANGES_REQUESTED,first:20){nodes{body submittedAt author{login}}}
 reviewThreads(first:40){nodes{comments(first:1){nodes{body createdAt author{login}}}}}}}}}
"""

CHECK_CONTEXTS_QUERY = """
query($id:ID!,$after:String!){rateLimit{cost remaining resetAt}
 node(id:$id){... on Commit{oid
  statusCheckRollup{contexts(first:60,after:$after){totalCount pageInfo{hasNextPage endCursor}
   nodes{... on CheckRun{name conclusion}}}}}}}
"""

RATE_LIMIT_QUERY = "query{rateLimit{cost remaining resetAt}}"
LEGACY_CHECK_CONTEXT_LIMIT = 60


RETRIES = 6
# The account's GraphQL budget (5,000 points an hour) is shared with every lane, merge guard and
# session in the fleet. 2026-12-12: this miner's first full read (100 commits x 60 checks per PR)
# drained it to 0 for ~33 minutes and a merge guard failed on it. The fetch stops while at least
# this many points remain; an unfetched window is named unread, never mined as empty.
BUDGET_FLOOR = int(os.environ.get("PLAYBOOK_MINER_BUDGET_FLOOR", "2500"))
# A heavy PR page (100 commits x up to 60 checks) costs on the order of hundreds of points; stop
# while floor + this allowance remains so merge guard and lanes keep headroom.
PAGE_COST_ALLOWANCE = int(os.environ.get("PLAYBOOK_MINER_PAGE_COST_ALLOWANCE", "200"))

_GRAPHQL_LOCK = threading.Lock()
_SHARED_BUDGET: dict[str, Any] | None = None
_FLEET_STOP_MSG: str | None = None


class BudgetStop(RuntimeError):
    """The shared GraphQL budget reached BUDGET_FLOOR; the rest of the read waits for its reset."""


class NotCached(RuntimeError):
    """Offline mining met a window the cache does not hold."""


def reset_fleet_fetch_state() -> None:
    """Tests and each live run start from a clean shared budget (offline runs do not call this)."""
    global _SHARED_BUDGET, _FLEET_STOP_MSG
    with _GRAPHQL_LOCK:
        _SHARED_BUDGET = None
        _FLEET_STOP_MSG = None


def _budget_stop_message(budget: dict[str, Any]) -> str:
    return (
        f"GraphQL budget at {budget.get('remaining')} (floor {BUDGET_FLOOR}); "
        f"resets {budget.get('resetAt')}"
    )


def _remaining_covers_page(remaining: int) -> bool:
    return remaining > BUDGET_FLOOR + PAGE_COST_ALLOWANCE


def _apply_shared_budget(budget: dict[str, Any]) -> None:
    """Record the balance and latch the live stop while holding _GRAPHQL_LOCK."""
    global _SHARED_BUDGET, _FLEET_STOP_MSG
    remaining = int(budget.get("remaining", 0))
    _SHARED_BUDGET = {"remaining": remaining, "resetAt": budget.get("resetAt")}
    if not _remaining_covers_page(remaining):
        _FLEET_STOP_MSG = _budget_stop_message(_SHARED_BUDGET)


def _gh_graphql(
    query: str,
    variables: dict,
    runner=subprocess.run,
    sleep: Callable[[float], Any] = time.sleep,
) -> dict:
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is not None:
            args += ["-F", f"{key}={value}"]
    for attempt in range(RETRIES):
        res = runner(args, capture_output=True, text=True, check=False)
        if res.returncode == 0:
            data = json.loads(res.stdout)
            if not data.get("errors"):
                return data["data"]
        if attempt + 1 < RETRIES:
            # GitHub's secondary rate limit asks for minutes, not seconds; a 504 is a heavy page.
            limited = "secondary rate limit" in (res.stderr or res.stdout or "")
            sleep(min(300, (60 if limited else 10) * (attempt + 1)))
    raise RuntimeError(f"gh graphql failed: {(res.stderr or res.stdout or '')[:300]}")


def _budgeted_graphql(query: str, variables: dict, runner, sleep: Callable[[float], Any]) -> dict:
    # Admission, the request, and the new balance are one operation across workers.
    with _GRAPHQL_LOCK:
        if _SHARED_BUDGET is None:
            budget_data = _gh_graphql(RATE_LIMIT_QUERY, {}, runner, sleep)
            _apply_shared_budget(budget_data.get("rateLimit") or {})
        if _FLEET_STOP_MSG:
            raise BudgetStop(_FLEET_STOP_MSG)
        data = _gh_graphql(query, variables, runner, sleep)
        _apply_shared_budget(data.get("rateLimit") or {})
        return data


def _complete_check_contexts(commit: dict, runner, sleep: Callable[[float], Any]) -> None:
    rollup = commit.get("statusCheckRollup")
    if rollup is None:
        return
    contexts = rollup["contexts"]
    total = contexts.get("totalCount")
    page = contexts
    nodes: list = []
    seen_cursors: set[str] = set()
    oid = commit["oid"]
    if type(total) is not int or total < 0:
        raise RuntimeError(f"invalid check context count for commit {oid}")
    while True:
        page_nodes = page.get("nodes")
        page_info = page.get("pageInfo") or {}
        has_next = page_info.get("hasNextPage")
        if not isinstance(page_nodes, list) or not isinstance(has_next, bool):
            raise RuntimeError(f"invalid check context page for commit {oid}")
        if page.get("totalCount") != total:
            raise RuntimeError(f"check context count changed during pagination for commit {oid}")
        nodes.extend(page_nodes)
        if len(nodes) > total or (not has_next and len(nodes) != total):
            raise RuntimeError(f"retrieved {len(nodes)} of {total} check contexts for commit {oid}")
        if not has_next:
            contexts.update(nodes=nodes, pageInfo=page_info)
            return

        cursor = page_info.get("endCursor")
        if not page_nodes or not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
            raise RuntimeError(f"invalid check context cursor for commit {oid}")
        seen_cursors.add(cursor)
        data = _budgeted_graphql(
            CHECK_CONTEXTS_QUERY, {"id": commit["id"], "after": cursor}, runner, sleep
        )
        node = data.get("node") or {}
        if node.get("oid") != oid or node.get("statusCheckRollup") is None:
            raise RuntimeError(f"check context continuation unavailable for commit {oid}")
        page = node["statusCheckRollup"]["contexts"]


def _cached_checks_complete(prs: list[dict]) -> bool:
    for pr in prs:
        for commit in _commits(pr):
            rollup = commit.get("statusCheckRollup")
            if rollup is None:
                continue
            contexts = rollup.get("contexts") or {}
            nodes = contexts.get("nodes")
            if not isinstance(nodes, list):
                return False
            if "totalCount" in contexts and contexts["totalCount"] != len(nodes):
                return False
            info = contexts.get("pageInfo")
            if info is None:
                # Older caches did not record the cursor. A full first page may be truncated.
                if len(nodes) >= LEGACY_CHECK_CONTEXT_LIMIT:
                    return False
            elif info.get("hasNextPage") is not False:
                return False
    return True


def fetch_repo_prs(
    repo: str,
    since: int,
    until: int,
    *,
    window_days: int = 10,
    runner=subprocess.run,
    cache: Path | None = None,
    sleep: Callable[[float], Any] = time.sleep,
    offline: bool = False,
) -> list[dict]:
    """Every PR created in [since, until), in windows (search returns at most 1,000). With a cache
    directory, each finished window is kept, so a run stopped by GitHub resumes where it stopped."""
    prs: list[dict] = []
    start = since
    while start < until:
        end = min(start + window_days * DAY, until)
        span = (
            f"{datetime.fromtimestamp(start, timezone.utc):%Y-%m-%dT%H:%M:%SZ}.."
            f"{datetime.fromtimestamp(end - 1, timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
        )
        kept = cache / f"{repo.replace('/', '__')}.{start}-{end}.json" if cache else None
        if kept and kept.exists():
            cached = json.loads(kept.read_text())
            if _cached_checks_complete(cached):
                prs.extend(cached)
                start = end
                continue
            if offline:
                raise NotCached(f"window {span} has incomplete cached check contexts")
        if offline:
            raise NotCached(f"window {span} not cached")
        window: list[dict] = []
        after = None
        while True:
            data = _budgeted_graphql(
                PR_QUERY,
                {"q": f"repo:{repo} is:pr created:{span}", "after": after},
                runner,
                sleep,
            )
            page = data["search"]
            for pr in filter(None, page["nodes"]):
                for commit in _commits(pr):
                    _complete_check_contexts(commit, runner, sleep)
                window.append(pr)
            if not page["pageInfo"]["hasNextPage"]:
                break
            after = page["pageInfo"]["endCursor"]
        if kept:
            _write_atomic(kept, window)
        prs.extend(window)
        start = end
    return prs


def fleet_repos() -> list[str]:
    import lane_hooks

    return [f"stranske/{name}" for name in lane_hooks.FLEET_REPOS]


def mine(
    prs_by_repo: dict[str, list[dict]], *, now: int, days: int, closer_path: Path = CLOSER_OUTCOMES
) -> dict:
    since = now - days * DAY
    agent_prs: dict[str, dict] = {}
    occurrences: list[dict] = []
    review_by_repo: dict[str, list[dict]] = defaultdict(list)
    prs_read = 0
    for repo, prs in prs_by_repo.items():
        for pr in prs:
            prs_read += 1
            if not is_agent_pr(pr) or _ts(pr.get("createdAt")) < since:
                continue
            ref = f"{repo}#{pr['number']}"
            agent_prs[ref] = pr
            occurrences.extend(pr_occurrences(repo, pr))
            for text, _author, event_ts in review_texts(pr):
                review_by_repo[repo].append(
                    {"text": _strip_markup(text), "pr": ref, "ts": event_ts}
                )
    for repo, items in review_by_repo.items():
        occurrences.extend(text_occurrences("review", repo, items))
    for repo, items in closer_items(closer_path, agent_prs, since).items():
        occurrences.extend(text_occurrences("closer", repo, items))
    candidates = aggregate(occurrences, agent_prs, now=now)
    meta = {
        "agent_prs": len(agent_prs),
        "prs_read": prs_read,
        "repos": len(prs_by_repo),
        "days": days,
    }
    return {
        "schema": SCHEMA,
        "version": VERSION,
        "generated_at": now,
        "meta": meta,
        "gate0": gate0_reading(candidates, meta),
        "candidates": sorted(candidates, key=lambda c: (-c["prs"], c["signature"])),
    }


def _write_atomic(path: Path, payload: dict | list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=1, sort_keys=True) + "\n")
    os.replace(tmp, path)


def format_reading(reading: dict) -> list[str]:
    lines = [
        f"playbook-miner Gate 0: {reading['verdict']} - {reading['counted']} counted signatures "
        f"(rule: {reading['rule']})",
        f"  agent PRs {reading.get('agent_prs')} of {reading.get('prs_read')} PRs read in "
        f"{reading.get('repos')} repos over {reading.get('days')} days; signatures seen "
        f"{reading['signatures_seen']}; independent but not convention-class "
        f"{reading['independent_not_counted']}",
        f"  counted by source {reading['counted_by_source']}; repos {reading['counted_repos']}; "
        f"meeting the 30-day admission rule {reading['admissible_30d']}",
    ]
    if reading.get("first_break"):
        lines.append(f"  first break: {reading['first_break']}")
    if reading.get("errors"):
        lines.append(f"  read errors: {reading['errors']}")
    return lines


def run(
    *,
    days: int,
    out: Path,
    cache: Path | None,
    now: int | None = None,
    workers: int = 1,
    offline: bool = False,
    runner=subprocess.run,
) -> dict:
    now = int(time.time()) if now is None else now
    since = now - days * DAY
    repos = fleet_repos()
    prs_by_repo: dict[str, list[dict]] = {}
    errors: dict[str, str] = {}

    reset_fleet_fetch_state()

    def one(repo: str) -> tuple[str, list[dict]]:
        return repo, fetch_repo_prs(repo, since, now, cache=cache, offline=offline, runner=runner)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(one, r): r for r in repos}
        for fut in concurrent.futures.as_completed(futures):
            try:
                repo, prs = fut.result()
                prs_by_repo[repo] = prs
            except Exception as exc:  # noqa: BLE001 - an unread repo is named, never zero
                errors[futures[fut]] = f"{type(exc).__name__}: {str(exc)[:160]}"
    result = mine(prs_by_repo, now=now, days=days)
    if errors:
        result["meta"]["errors"] = errors
        result["gate0"] = gate0_reading(result["candidates"], result["meta"])
    _write_atomic(out, result)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    run_cmd = sub.add_parser("run")
    run_cmd.add_argument("--days", type=int, default=90)
    run_cmd.add_argument("--out", type=Path, default=CANDIDATES_PATH)
    run_cmd.add_argument("--cache", type=Path, default=OUT_DIR / "cache")
    run_cmd.add_argument("--now", type=int, default=None, help="epoch end of the window (resume)")
    run_cmd.add_argument(
        "--offline", action="store_true", help="mine the cache only; uncached repos are unread"
    )
    gate = sub.add_parser("gate0")
    gate.add_argument("--candidates", type=Path, default=CANDIDATES_PATH)
    args = parser.parse_args(argv)
    if args.cmd == "run":
        result = run(
            days=args.days, out=args.out, cache=args.cache, now=args.now, offline=args.offline
        )
    else:
        try:
            result = json.loads(args.candidates.read_text())
        except (OSError, ValueError) as exc:
            print(f"playbook-miner: no candidate file at {args.candidates} ({exc})")
            return 2
    print("\n".join(format_reading(result["gate0"])))
    return 0 if result["gate0"]["verdict"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
