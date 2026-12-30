#!/usr/bin/env python3
"""Ingest keepalive-driven PR outcomes into the feedback Brain.

This complements outcomes.py: orchestrator-delegated remote runs already have
run rows. Keepalive can also drive agent PRs without an orchestrator decision,
so this records source-tagged, decision-light evidence under stable run ids.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, TypedDict, cast

import durability_sweep
import feedback
import outcomes
import route_weights_export
import verifier_evidence

# Source-of-truth registry lives in Dropbox, but launchd/cron CANNOT read CloudStorage
# paths (EPERM "Operation not permitted") — so under the scheduled tick we must read a
# LOCAL-DISK copy that orch-sync-mirror.sh places next to the mirror. Resolution order:
# env override -> mirror copy -> runtime copy -> Dropbox source (interactive fallback).
DROPBOX_REGISTRY_PATH = (
    Path.home()
    / "Library/CloudStorage/Dropbox/Learning/Code/Workflows/config/repo_review_registry.json"
)
_LOCAL_REGISTRY_CANDIDATES = (
    Path.home() / ".codex/orchestrator-mirror/repo_review_registry.json",
    Path.home() / ".codex/orchestrator/repo_review_registry.json",
)
# Back-compat module-level default (resolution happens lazily in _active_repos).
REGISTRY_PATH = DROPBOX_REGISTRY_PATH
REMOTE_RUN_SQL = "(source='orchestrator_remote' OR mode='remote' OR run_id LIKE 'remote:%')"
_REMOTE_RUN_ID_RE = re.compile(r"^remote:(?P<repo>.+)#(?P<num>\d+):(?P<agent>[^:]+)$")
_ISSUE_KEYED_DUPLICATE_NOTE = "backfilled: opener issue-keyed remote run holds delivery credit"


def _resolve_registry_path() -> Path:
    """Pick the first readable registry, preferring local-disk copies (launchd-safe)."""
    env = os.environ.get("ORCH_REPO_REVIEW_REGISTRY")
    candidates = ([Path(env).expanduser()] if env else []) + [
        *_LOCAL_REGISTRY_CANDIDATES,
        DROPBOX_REGISTRY_PATH,
    ]
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue  # EPERM probing a CloudStorage path under launchd — try the next
    return DROPBOX_REGISTRY_PATH


# NO `commits` HERE. `gh pr list --json ...,commits --limit 300` fails as a whole — GitHub answers
# "requesting up to 1,000,000 possible nodes which exceeds the maximum limit of 500,000" — and
# _run_json turned that failure into an empty list, so from the 2026-09-18 mirror sync until
# 2026-09-20 every tick reported `prs_seen: 0` across all repos while the fleet merged dozens of
# PRs. Commit identities are fetched separately, 40 PRs per GraphQL query, and only for PRs the
# cheaper resolvers could not attribute (`_attach_commit_identities`).
PR_LIST_FIELDS = (
    "number,state,title,labels,createdAt,updatedAt,mergedAt,closedAt,"
    "headRefName,headRefOid,baseRefName,mergeCommit,author,body,url"
)
PR_CONTEXT_FIELDS = "body,comments"
PROCESS_WORK_TYPES = {"renovate", "sync", "tooling", "docs"}
PROCESS_IGNORE_DUPLICATE_OR_SUPERSEDED = "duplicate_or_superseded"
PROCESS_IGNORE_MARKER = f"process_ignore={PROCESS_IGNORE_DUPLICATE_OR_SUPERSEDED}"
PROCESS_IGNORE_RE = re.compile(r"\bprocess_ignore=([a-z0-9_:-]+)\b", re.IGNORECASE)
PROCESS_DUPLICATE_CLOSURE_RE = re.compile(
    r"\b("
    r"closing as (?:a )?duplicate|"
    r"closed as (?:a )?duplicate|"
    r"duplicate opener|"
    r"superseded(?: by)?|"
    r"already materialized|"
    r"canonical opener|"
    r"concurrent(?:ly)? for the same source issue|"
    r"keeping #\d+ as (?:the )?(?:active|canonical)"
    r")\b",
    re.IGNORECASE,
)


INGEST_STATUSES = frozenset({"active", "paused"})


def _active_repos(registry_path: Path | None = None) -> list[str]:
    """Repos whose PR outcomes are evidence. `paused` pauses the weekly REPO REVIEW, not the fleet:
    keepalive keeps merging PRs there, and until 2026-09-20 this read only `active`, so Doc-Lineage,
    Deliverable-Render and Manager-Mosaic (74 merged PRs in 60 days, 41 agent-labelled) had zero
    Brain rows and 23 audit findings closed there could not inherit durability. `ignored` stays out.
    """
    path = registry_path or _resolve_registry_path()
    try:
        data = json.loads(path.expanduser().read_text())
    except OSError as exc:
        raise RuntimeError(
            f"repo_review_registry unreadable at {path} ({exc}); under launchd this is "
            "usually EPERM on a CloudStorage path — run orch-sync-mirror.sh to place a "
            "local copy (~/.codex/orchestrator-mirror/repo_review_registry.json)"
        ) from exc
    repos = []
    for item in data.get("repos", []):
        if item.get("status") in INGEST_STATUSES and item.get("repo"):
            repos.append(item["repo"])
    return repos


def _run_json(args: list[str], *, timeout: int = 30) -> object | None:
    try:
        r = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout)
    except Exception:
        return None


def _since_date(lookback_days: int, now: int | None = None) -> str:
    now = int(now or time.time())
    dt = _dt.datetime.fromtimestamp(now - lookback_days * 86400, _dt.timezone.utc)
    return dt.strftime("%Y-%m-%d")


def _fetch_prs(repo: str, lookback_days: int, *, now: int | None = None) -> list[dict] | None:
    """Live GitHub fetch: broad PR metadata, filtered locally by agent labels. Returns None when
    `gh pr list` failed, so a failed fetch can never read as an empty repo."""
    since = _since_date(lookback_days, now=now)
    arr = _run_json(
        [
            "gh",
            "pr",
            "list",
            "-R",
            repo,
            "--state",
            "all",
            "--search",
            f"updated:>={since}",
            "--limit",
            "300",
            "--json",
            PR_LIST_FIELDS,
        ]
    )
    return arr if isinstance(arr, list) else None


def _attach_commit_identities(repo: str, prs: list[dict], *, evidence_fn=None) -> int:
    """For PRs the cheap resolvers leave unattributed, fetch commit identities in batches of 40
    (one GraphQL query each, per-PR retry inside) and stash them on the row as
    `_commit_identities`. Returns how many PRs were enriched."""
    fetch = evidence_fn or _backfill_evidence_batch
    pending: list[int] = []
    for pr in prs:
        if pr.get("number") is None:
            continue
        agent, source = derive_attribution(
            _label_names(pr),
            author=_author_login(pr),
            summary=str(pr.get("body") or ""),
            head_ref=str(pr.get("headRefName") or ""),
            commit_identities=_commit_identities(pr),
            repo=repo,
            created_ts=_created_epoch(pr),
        )
        if agent == NON_AGENT and source == ATTRIBUTION_UNRESOLVED:
            pending.append(int(pr["number"]))
    if not pending:
        return 0
    evidence = fetch(repo, pending)
    enriched = 0
    for pr in prs:
        ev = evidence.get(int(pr["number"])) if pr.get("number") is not None else None
        if isinstance(ev, dict) and ev.get("commit_identities"):
            pr["_commit_identities"] = list(ev["commit_identities"])
            enriched += 1
    return enriched


def _fetch_pr_context(repo: str, pr_number: int) -> str:
    obj = _run_json(
        ["gh", "pr", "view", str(pr_number), "--repo", repo, "--json", PR_CONTEXT_FIELDS]
    )
    if not isinstance(obj, dict):
        return ""
    parts = []
    if obj.get("body"):
        parts.append(str(obj["body"]))
    comments = obj.get("comments") or []
    if isinstance(comments, list):
        for comment in comments:
            if isinstance(comment, dict) and comment.get("body"):
                parts.append(str(comment["body"]))
            elif isinstance(comment, str):
                parts.append(comment)
    return "\n".join(parts)


def process_suppression_reason(text: str | None) -> str | None:
    haystack = text or ""
    marker = PROCESS_IGNORE_RE.search(haystack)
    if marker:
        return marker.group(1).lower()
    if PROCESS_DUPLICATE_CLOSURE_RE.search(haystack):
        return PROCESS_IGNORE_DUPLICATE_OR_SUPERSEDED
    return None


def _with_process_ignore_note(oc: dict, reason: str) -> dict:
    marker = f"process_ignore={reason}"
    notes = oc.get("notes") or ""
    if marker in notes:
        return oc
    tagged = dict(oc)
    tagged["notes"] = f"{notes}; {marker}" if notes else marker
    return tagged


def _maybe_mark_process_ignore(
    repo: str,
    pr: dict,
    work_type: str,
    oc: dict | None,
    closure_context_fn,
) -> dict | None:
    if (
        oc is None
        or oc.get("durability") != "abandoned"
        or work_type not in PROCESS_WORK_TYPES
        or str(pr.get("state") or "").upper() != "CLOSED"
        or pr.get("number") is None
    ):
        return oc
    try:
        pr_number = int(pr["number"])
    except (TypeError, ValueError):
        return oc
    _gh_throttle("core")
    reason = process_suppression_reason(closure_context_fn(repo, pr_number))
    if not reason:
        return oc
    return _with_process_ignore_note(oc, reason)


def _label_names(pr: dict) -> list[str]:
    names = []
    for item in pr.get("labels") or []:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, dict) and item.get("name"):
            names.append(str(item["name"]))
    return names


def _author_login(pr: dict) -> str | None:
    author = pr.get("author")
    if isinstance(author, dict) and author.get("login"):
        return str(author["login"])
    if isinstance(author, str):
        return author
    return None


# Real implementer agents only. `agent:auto` (delegation-policy auto-switch), `agent:rate-limited`, and any
# other `agent:*` CONTROL labels are NOT agents — counting them would pollute the learner with bogus agents.
KNOWN_AGENTS = {"codex", "claude", "cursor", "gemini", "vibe", "aider", "copilot"}
NON_AGENT = "none"
ATTRIBUTION_UNRESOLVED = "unresolved"
AUTHOR_AGENT_MAP = {
    "chatgpt-codex-connector": "codex",
    "chatgpt-codex-connector[bot]": "codex",
    "cursor": "cursor",
    "cursor[bot]": "cursor",
    "copilot": "copilot",
    "copilot[bot]": "copilot",
}
SUMMARY_AGENT_RE = re.compile(
    r"(?:^|\n)\s*(?:[-*]\s*)?(?:\*{1,2})?agent(?:\s+type)?(?:\*{1,2})?\s*:\s*"
    r"(?:\*{1,2})?(codex|claude|cursor|gemini|vibe|aider|copilot)(?:\*{1,2})?\b",
    re.IGNORECASE,
)


# Evidence that names the implementer once the keepalive labels are gone. The lanes open PRs from
# the owner's own GitHub identity and never label them `agent:*`, so on 2026-09-15 3,576 keepalive
# rows sat at agent=none — 567 of them merged since 08-15 — while the branch name, the commit
# identity, or THIS MACHINE'S OWN DISPATCH ROWS named the agent nearly every time. Measured on those
# 567: 48% real agents, 48% bots (template sync, release-please, deps sync, renovate), 3% the owner's
# own hand-made PRs, 3% unresolved. Explicit fleet labels still win; these come after them.
BRANCH_AGENT_RE = re.compile(r"^(codex|claude|cursor|gemini|vibe|aider|copilot)/", re.IGNORECASE)
LANE_ISSUE_BRANCH_RE = re.compile(r"^orchestrator/issue-(\d+)", re.IGNORECASE)
# Non-agent PR classes. The agent column stays NON_AGENT, exactly as for an unresolved row, but the
# attribution_source NAMES the class, so a consumer can exclude bots and the owner's own work from
# agent metrics instead of averaging them into an "unattributed" bucket (that bucket was 517 of 774
# merged outcomes since 08-15, and it mixed Maint 71 deliveries, release-please, and the owner).
BOT_BRANCH_CLASSES = (
    ("sync/workflows", "bot:template-sync"),
    ("renovate/", "bot:renovate"),
    ("release-please", "bot:release"),
    ("deps/", "bot:deps-sync"),
    ("verifier-corpus-harvest/", "bot:verifier-corpus"),
)
BOT_AUTHOR_CLASSES = {
    "renovate[bot]": "bot:renovate",
    "renovate": "bot:renovate",
    "agents-workflows-bot": "bot:release",
    "agents-workflows-bot[bot]": "bot:release",
    "app/agents-workflows-bot": "bot:release",
}
# Substrings of a lowercased commit author name / login / email or a Co-authored-by trailer. Cursor
# commits as `cursoragent <cursoragent@cursor.com>`, Claude Code as author `claude` or with a
# `Co-Authored-By: Claude ...` trailer; codex commits under the owner's identity and leaves no mark,
# so codex resolves through labels, the branch prefix, or the local dispatch join instead.
COMMIT_IDENTITY_AGENTS = (
    ("cursor", "cursor"),
    ("claude", "claude"),
    ("codex", "codex"),
    ("gemini", "gemini"),
    ("aider", "aider"),
)
# Automation identities in the commit log. A PR whose commits are ALL by these (and none by an agent)
# is process evidence, not agent work: the Workflows app pushes dev-version syncs to `sync/*` branches
# under the owner's PR, and GitHub Actions commits the deps syncs.
BOT_COMMIT_IDENTITIES = (
    ("agents-workflows-bot", "bot:workflows-app"),
    ("github-actions[bot]", "bot:actions"),
    ("renovate", "bot:renovate"),
)
HUMAN_COMMIT_IDENTITIES = {"tim stranske"}
ATTRIBUTION_HUMAN = "human"


# One budget spans all repositories and includes failed provisioning attempts.
MAX_RUNTIME_AC_SHADOW_EXECUTIONS = 3


class IngestSummary(TypedDict):
    repos: int
    prs_seen: int
    runs_recorded: int
    outcomes_recorded: int
    skipped_existing: int
    non_agent_prs_seen: int
    non_agent_runs_recorded: int
    by_source: dict[str, int]
    attribution: dict[str, object]
    fetch_failed_repos: list[str]
    commit_identity_enriched: int
    verifier_verdicts_seen: int
    runtime_ac_specs_authored: int
    runtime_ac_shadow_errors: list[str]
    runtime_ac_checkout_failures: int
    runtime_ac_checkout_errors: list[str]
    runtime_ac_shadow_slots: dict[str, int]
    runtime_ac_hollow_tasks: dict[str, int]
    replacements: dict[str, Any]


def _fetch_issue_body(repo: str, number: int) -> str | None:
    detached = Path.home() / ".codex/bin/detached-net.sh"
    args = ([str(detached)] if detached.exists() else []) + [
        "gh",
        "issue",
        "view",
        str(number),
        "--repo",
        repo,
        "--json",
        "body",
    ]
    issue = _run_json(args)
    body = issue.get("body") if isinstance(issue, dict) else None
    # A malformed response must remain retryable. Coercing it to text would
    # publish a once-authored spec that can never recover the real issue's ACs.
    return body if isinstance(body, str) and body.strip() else None


def _fetch_pr_files(repo: str, number: int) -> list[str] | None:
    """The paths a PR changes (REST, paginated), or None when GitHub did not answer: a derived
    deliberate break is decided from them before a shadow slot is spent (ORCH-ANCHOR:
    shadow-derived-break). GitHub lists at most 3000 files; a PR that large is decided on those."""
    rows = _run_json(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/pulls/{int(number)}/files?per_page=100",
        ],
        timeout=60,
    )
    if not isinstance(rows, list):
        return None
    pages = rows if all(isinstance(page, list) for page in rows) else [rows]
    return [
        str(item["filename"])
        for page in pages
        for item in page
        if isinstance(item, dict) and item.get("filename")
    ]


def _agent_from_labels(labels: list[str]) -> tuple[str, str] | None:
    agents = []
    for label in labels:
        if label.strip().lower().startswith("agent:"):
            agent = label.split(":", 1)[1].strip()
            if agent.lower() in KNOWN_AGENTS and agent.lower() not in agents:
                agents.append(agent.lower())
    return (agents[0], "agent_label") if len(agents) == 1 else None


def _agent_from_tried_labels(labels: list[str]) -> tuple[str, str] | None:
    agents = []
    for label in labels:
        low = label.strip().lower()
        if low.startswith("agents:tried-"):
            agent = low.removeprefix("agents:tried-").strip()
            if agent in KNOWN_AGENTS and agent not in agents:
                agents.append(agent)
    return (agents[0], "tried_label") if len(agents) == 1 else None


def _agent_from_job_names(job_names: list[str]) -> tuple[str, str] | None:
    agents = []
    for name in job_names:
        low = str(name).strip().lower()
        for agent in KNOWN_AGENTS:
            if low == f"run-{agent}" or re.search(
                rf"\bkeepalive\s+next\s+task\s*\(\s*{re.escape(agent)}\s*\)", low
            ):
                if agent not in agents:
                    agents.append(agent)
    return (agents[0], "keepalive_job") if len(agents) == 1 else None


def _agent_from_author(author: str | None) -> tuple[str, str] | None:
    agent = AUTHOR_AGENT_MAP.get((author or "").strip().lower())
    return (agent, "author_login") if agent else None


def _agent_from_summary(summary: str | None) -> tuple[str, str] | None:
    if "automated status summary" not in (summary or "").lower():
        return None
    match = SUMMARY_AGENT_RE.search((summary or "").replace("*", ""))
    return (match.group(1).lower(), "automated_status_summary") if match else None


def _agent_from_branch(head_ref: str | None) -> tuple[str, str] | None:
    match = BRANCH_AGENT_RE.match((head_ref or "").strip())
    return (match.group(1).lower(), "branch_prefix") if match else None


def _bot_class(head_ref: str | None, author: str | None) -> tuple[str, str] | None:
    branch = (head_ref or "").strip().lower()
    for prefix, cls in BOT_BRANCH_CLASSES:
        if branch.startswith(prefix):
            return NON_AGENT, cls
    author_cls = BOT_AUTHOR_CLASSES.get((author or "").strip().lower())
    return (NON_AGENT, author_cls) if author_cls else None


def _agent_from_commit_identities(identities: list[str] | None) -> tuple[str, str] | None:
    ids = {str(i).strip().lower() for i in (identities or []) if i}
    found: list[str] = []
    for needle, agent in COMMIT_IDENTITY_AGENTS:
        if any(needle in i for i in ids) and agent not in found:
            found.append(agent)
    return (found[0], "commit_identity") if len(found) == 1 else None


def _agent_from_local_dispatch(
    repo: str | None, head_ref: str | None, created_ts: int | None
) -> tuple[str, str] | None:
    """The opener lane names its branch `orchestrator/issue-N`, and this machine's Brain already
    holds the dispatch row for repo#N with the agent that ran it. Joined on the issue number, bounded
    to dispatches made before the PR existed (plus a day of clock slack), newest first."""
    match = LANE_ISSUE_BRANCH_RE.match((head_ref or "").strip())
    if not (match and repo):
        return None
    limit = int(created_ts or time.time()) + 86400
    with feedback._conn() as c:
        row = c.execute(
            "SELECT agent FROM runs WHERE target=? AND agent!=? AND source!='keepalive' "
            "AND ts<=? ORDER BY ts DESC LIMIT 1",
            (f"{repo}#{match.group(1)}", NON_AGENT, limit),
        ).fetchone()
    if row and str(row[0]).strip().lower() in KNOWN_AGENTS:
        return str(row[0]).strip().lower(), "local_dispatch_join"
    return None


def _bot_commit_class(identities: list[str] | None) -> tuple[str, str] | None:
    ids = {str(i).strip().lower() for i in (identities or []) if i and "@" not in str(i)}
    if not ids or _agent_from_commit_identities(list(ids)):
        return None
    for needle, cls in BOT_COMMIT_IDENTITIES:
        if any(needle in i for i in ids):
            return NON_AGENT, cls
    return None


def _human_class(identities: list[str] | None) -> tuple[str, str] | None:
    """The owner's own hand-made PRs: every commit identity is the owner's, and at least one is the
    human git identity rather than the login the lanes and codex commit under."""
    # Names and logins only: an email or a Co-authored-by trailer says who, never that it was by hand.
    ids = {
        str(i).strip().lower()
        for i in (identities or [])
        if i and "@" not in str(i) and "o-authored-by" not in str(i).lower()
    }
    if ids & HUMAN_COMMIT_IDENTITIES and ids <= HUMAN_COMMIT_IDENTITIES | {"stranske"}:
        return NON_AGENT, ATTRIBUTION_HUMAN
    return None


def _commit_identities(pr: dict) -> list[str]:
    """Author names, logins, emails and Co-authored-by trailers from either `gh pr list --json
    commits` (authors[] + messageBody) or a GraphQL `commits.nodes[].commit` shape."""
    out: list[str] = []
    commits = pr.get("commits")
    nodes = commits.get("nodes") if isinstance(commits, dict) else commits
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        raw_commit = node.get("commit")
        commit: dict = raw_commit if isinstance(raw_commit, dict) else node
        author = commit.get("author")
        authors: list = (
            author if isinstance(author, list) else [author] if isinstance(author, dict) else []
        )
        for a in commit.get("authors") or authors:
            if isinstance(a, dict):
                raw_user = a.get("user")
                user: dict = raw_user if isinstance(raw_user, dict) else {}
                for key in (a.get("name"), a.get("login"), a.get("email"), user.get("login")):
                    if key:
                        out.append(str(key).lower())
        message = str(commit.get("message") or commit.get("messageBody") or "")
        for line in message.splitlines():
            if "o-authored-by" in line.lower():
                out.append(line.strip().lower())
    return out


def _created_epoch(pr: dict) -> int | None:
    raw = str(pr.get("createdAt") or "").strip()
    if not raw:
        return None
    try:
        return int(
            _dt.datetime.strptime(raw, "%Y-%m-%dT%H:%M:%SZ")
            .replace(tzinfo=_dt.timezone.utc)
            .timestamp()
        )
    except ValueError:
        return None


def derive_attribution(
    labels: list[str],
    *,
    job_names: list[str] | None = None,
    author: str | None = None,
    summary: str | None = None,
    head_ref: str | None = None,
    commit_identities: list[str] | None = None,
    repo: str | None = None,
    created_ts: int | None = None,
) -> tuple[str, str]:
    """Resolve only explicit evidence, in the documented priority order: the fleet's own labels and
    job names, then the PR author, then the branch prefix, then the bot classes, then commit
    identities, then this machine's dispatch rows, then the status summary, then the owner's own
    hand-made PRs. Anything else stays unresolved, never guessed."""
    for resolved in (
        _agent_from_labels(labels),
        _agent_from_tried_labels(labels),
        _agent_from_job_names(job_names or []),
        _agent_from_author(author),
        _agent_from_branch(head_ref),
        _bot_class(head_ref, author),
        _agent_from_commit_identities(commit_identities),
        _agent_from_local_dispatch(repo, head_ref, created_ts),
        _agent_from_summary(summary),
        _bot_commit_class(commit_identities),
        _human_class(commit_identities),
    ):
        if resolved:
            return resolved
    return NON_AGENT, ATTRIBUTION_UNRESOLVED


def _task_type_from_labels(labels: list[str]) -> str:
    lowered = {lab.lower() for lab in labels}
    for label in labels:
        low = label.lower()
        for prefix in ("task:", "type:"):
            if low.startswith(prefix):
                val = label.split(":", 1)[1].strip()
                if val:
                    return val
    if lowered & {"bug", "fix", "bugfix"}:
        return "fix"
    if lowered & {"docs", "documentation"}:
        return "docs"
    if lowered & {"test", "tests", "testing"}:
        return "test"
    if lowered & {"review", "verification", "verify"}:
        return "review"
    return "implement"


def _work_type(labels: list[str], title: str, author: str | None = None) -> str:
    lowered = {label.strip().lower() for label in labels}
    title_text = title or ""
    title_low = title_text.lower()
    author_low = (author or "").strip().lower()

    if (
        author_low in {"renovate[bot]", "dependabot[bot]", "renovate", "dependabot"}
        or lowered & {"renovate", "dependencies", "dependency", "deps"}
        or re.search(r"\b(?:chore|build)\s*\(\s*deps\s*\)", title_low)
        or "⬆" in title_text
        or re.search(r"\bupdate\b.*\bdependenc", title_low)
    ):
        return "renovate"
    if lowered & {"sync", "template-sync", "consumer-sync", "consumer-hygiene"} or any(
        term in title_low
        for term in ("sync", "template sync", "consumer hygiene", "mirror", "drift")
    ):
        return "sync"
    if (
        lowered & {"ci", "build", "tooling", "workflow", "infra", "automation", "agents"}
        or re.search(r"\b(?:ci|build)\s*(?::|\()", title_low)
        or re.search(r"\bchore\s*\(\s*(?:ci|workflow)\s*\)", title_low)
    ):
        return "tooling"
    if lowered & {"docs", "documentation"} or re.search(r"\bdocs\s*(?::|\()", title_low):
        return "docs"
    return "issue"


def _parse_gh_ts(value: str | None) -> int | None:
    return durability_sweep._parse_gh_ts(value)


def _run_ts(pr: dict) -> int:
    return _parse_gh_ts(pr.get("mergedAt") or pr.get("createdAt")) or int(time.time())


def _fetch_dispatch_times(repo: str, pr_number: int, agent: str) -> list[int] | None:
    """Read every trusted runner marker; PR creation/merge time is not dispatch time."""
    _gh_throttle("core")
    pages = _run_json(
        [
            "gh",
            "api",
            "--paginate",
            "--slurp",
            f"repos/{repo}/issues/{pr_number}/comments?per_page=100",
        ],
        timeout=120,
    )
    if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
        return None
    records = outcomes.runner_records(
        [comment for page in pages for comment in page], provider=agent, pr_number=pr_number
    )
    times = [outcomes.utc_epoch.from_iso(record.get("started_at")) for record in records]
    if any(timestamp is None for timestamp in times):
        return None  # An undated round could belong to a different policy.
    return sorted({timestamp for timestamp in times if timestamp is not None})


def _export_policy_at(dispatch_ts: int) -> dict | None:
    """Resolve the published export commit in force at dispatch, never today's local shadow."""
    until = _dt.datetime.fromtimestamp(dispatch_ts, _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _gh_throttle("core")
    commits = _run_json(
        [
            "gh",
            "api",
            f"repos/stranske/Orchestrator/commits?sha={route_weights_export.EXPORT_BRANCH}"
            f"&path={route_weights_export.EXPORT_PATH.as_posix()}&until={until}&per_page=1",
        ]
    )
    if not isinstance(commits, list) or not commits or not isinstance(commits[0], dict):
        return None
    sha = commits[0].get("sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[a-f0-9]{40}", sha):
        return None
    _gh_throttle("core")
    document = _run_json(
        [
            "gh",
            "api",
            "-H",
            "Accept: application/vnd.github.raw+json",
            f"repos/stranske/Orchestrator/contents/{route_weights_export.EXPORT_PATH.as_posix()}"
            f"?ref={sha}",
        ]
    )
    # Require a string schema before equality: a list/object value must fail open
    # (retain no policy), never raise when compared or membership-tested.
    schema = document.get("schema") if isinstance(document, dict) else None
    if (
        not isinstance(document, dict)
        or not isinstance(schema, str)
        or schema != route_weights_export.SCHEMA
    ):
        return None

    exploration = document.get("exploration")
    if not isinstance(exploration, dict):
        return None
    version = exploration.get("policy_version")
    mode = exploration.get("mode")
    if (
        not isinstance(version, str)
        or not version
        or mode not in ("epsilon-greedy", "thompson-hybrid")
    ):
        return None
    return {
        "policy_version": version,
        "exploration_mode": mode,
        "route_weights_version": document.get("source_version"),
        "route_weights_commit": sha,
    }


def _dispatch_policy_metadata(dispatch_times: list[int] | None, policy_fn) -> dict:
    """Keep PRs spanning different policy arms explicit instead of crediting one arm."""
    if not dispatch_times:
        return {}
    policies = []
    for timestamp in sorted(set(dispatch_times)):
        policy = policy_fn(timestamp)
        if policy is None:
            return {}  # Incomplete history cannot identify the PR's policy.
        policies.append({**policy, "dispatch_ts": timestamp})
    metadata: dict[str, Any] = {"dispatch_policies": policies}
    if len({policy["policy_version"] for policy in policies}) == 1:
        metadata.update(policies[0])
    return metadata


def _stamp_existing_dispatch_policy(
    run_id: str,
    repo: str,
    number: int,
    agent: str,
    times_fn,
    policy_fn,
    *,
    settled_ts: int | None = None,
) -> None:
    """Retry missing provenance and refresh a settled PR's rounds without replacing its run."""
    with feedback._conn() as c:
        row = c.execute(
            "SELECT routing_metadata FROM runs WHERE run_id=? AND "
            + REMOTE_RUN_SQL
            + " AND agent=?",
            (run_id, agent),
        ).fetchone()
    if row is None:
        return
    metadata = feedback._routing_metadata_dict(row[0])
    has_policy = bool(metadata.get("policy_version") or metadata.get("dispatch_policies"))
    if has_policy and (settled_ts is None or metadata.get("policy_settled_ts") == settled_ts):
        return
    policy = _dispatch_policy_metadata(times_fn(repo, number, agent), policy_fn)
    if not policy and not has_policy:
        return
    if policy and settled_ts is not None:
        policy["policy_settled_ts"] = settled_ts
    with feedback._conn() as c:
        # Merge against the current row so attribution added during the API read is retained.
        current = c.execute(
            "SELECT routing_metadata FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if current is not None:
            metadata = feedback._routing_metadata_dict(current[0])
            # A PR first ingested while open may cross a policy boundary before it settles.
            # An unreadable final history must also clear that provisional single-arm tag.
            for key in (
                "policy_version",
                "exploration_mode",
                "route_weights_version",
                "route_weights_commit",
                "dispatch_ts",
                "dispatch_policies",
                "policy_settled_ts",
            ):
                metadata.pop(key, None)
            metadata.update(policy)
            c.execute(
                "UPDATE runs SET routing_metadata=? WHERE run_id=?",
                (json.dumps(metadata, sort_keys=True), run_id),
            )


def _stable_run_id(repo: str, pr_number: int, agent: str) -> str:
    return f"keepalive:{repo}#{pr_number}:{agent}"


def _stable_non_agent_run_id(repo: str, pr_number: int) -> str:
    return _stable_run_id(repo, pr_number, NON_AGENT)


def _run_exists(run_id: str) -> bool:
    with feedback._conn() as c:
        row = c.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone()
    return row is not None


def _existing_outcome(run_id: str) -> dict | None:
    with feedback._conn() as c:
        row = c.execute(
            "SELECT merged, adjudicated_verdict, durability, notes, verifier_verdict "
            "FROM outcomes WHERE run_id=?",
            (run_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "merged": row[0],
        "adjudicated_verdict": row[1],
        "durability": row[2],
        "notes": row[3],
        "verifier_verdict": row[4],
    }


def _closing_issue_numbers_from_pr(pr: dict) -> list[int]:
    numbers: list[int] = []
    seen: set[int] = set()
    refs = pr.get("closingIssuesReferences")
    nodes: list = []
    if isinstance(refs, dict):
        raw = refs.get("nodes")
        if isinstance(raw, list):
            nodes = raw
    elif isinstance(refs, list):
        nodes = refs
    for ref in nodes:
        if not isinstance(ref, dict) or ref.get("number") is None:
            continue
        try:
            issue_number = int(ref["number"])
        except (TypeError, ValueError):
            continue
        if issue_number not in seen:
            seen.add(issue_number)
            numbers.append(issue_number)
    if numbers:
        return numbers
    body = str(pr.get("body") or "")
    for match in re.finditer(r"(?i)(?:close[sd]?|fix(?:e[sd])?)\s+#(\d+)", body):
        issue_number = int(match.group(1))
        if issue_number not in seen:
            seen.add(issue_number)
            numbers.append(issue_number)
    return numbers


def _existing_remote_for_pr(
    repo: str,
    pr_number: int,
    *,
    agent: str | None = None,
    closing_issue_numbers: list[int] | None = None,
) -> str | None:
    target = f"{repo}#{pr_number}"
    target_like = f"{repo}#{pr_number}"
    remote_prefix = f"remote:{repo}#{pr_number}:"
    with feedback._conn() as c:
        row = c.execute(
            "SELECT run_id FROM runs WHERE "
            "(run_id LIKE ? OR target=? OR (pr_number=? AND target=?)) "
            "AND " + REMOTE_RUN_SQL + " "
            "ORDER BY ts DESC LIMIT 1",
            (remote_prefix + "%", target_like, pr_number, target),
        ).fetchone()
    if row:
        return row[0]
    if not agent:
        return None
    for issue_number in closing_issue_numbers or ():
        issue_target = f"{repo}#{issue_number}"
        issue_prefix = f"remote:{repo}#{issue_number}:"
        with feedback._conn() as c:
            row = c.execute(
                "SELECT run_id FROM runs WHERE "
                "(run_id LIKE ? OR target=? OR (pr_number=? AND target=?)) "
                "AND agent=? AND " + REMOTE_RUN_SQL + " "
                "ORDER BY ts DESC LIMIT 1",
                (issue_prefix + "%", issue_target, issue_number, issue_target, agent),
            ).fetchone()
        if row:
            return row[0]
    return None


def _outcome_scores_for_learning(
    *,
    merged,
    adjudicated_verdict,
    durability,
    failure_class,
    verifier_verdict,
) -> bool:
    return feedback._has_outcome_evidence(
        durability,
        adjudicated_verdict,
        verifier_verdict,
        failure_class=failure_class,
    )


def _closing_pr_for_issue(repo: str, issue_number: int, *, agent: str | None = None) -> int | None:
    closing = outcomes._judge_closing_prs(repo, issue_number)
    # The shared judge uses bare #N only for PRs in the issue's own repository.
    candidates = [
        int(ref[1:])
        for ref in closing.get("closing_prs", ())
        if ref.startswith("#") and ref != f"#{issue_number}"
    ]
    if agent and len(candidates) > 1:
        for pr_number in candidates:
            if _run_exists(_stable_run_id(repo, pr_number, agent)):
                return pr_number
    return candidates[0] if candidates else None


def count_issue_keyed_double_scored_pairs(*, _closing_pr_fn=None) -> int:
    """How many issue-keyed remote / keepalive pairs both train route learners today."""
    remote_sql = REMOTE_RUN_SQL.replace("run_id", "r.run_id")
    count = 0
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT r.run_id, r.agent, r.target, o.merged, o.adjudicated_verdict, "
            "o.durability, o.failure_class, o.verifier_verdict "
            "FROM runs r JOIN outcomes o ON r.run_id=o.run_id "
            "WHERE r.run_id LIKE 'remote:%' AND " + remote_sql
        ).fetchall()
    for (
        run_id,
        agent,
        target,
        merged,
        adjudicated_verdict,
        durability,
        failure_class,
        verifier_verdict,
    ) in rows:
        match = _REMOTE_RUN_ID_RE.match(run_id)
        if not match or agent != match.group("agent"):
            continue
        repo = match.group("repo")
        issue_number = int(match.group("num"))
        if (target or f"{repo}#{issue_number}") != f"{repo}#{issue_number}":
            continue
        if not _outcome_scores_for_learning(
            merged=merged,
            adjudicated_verdict=adjudicated_verdict,
            durability=durability,
            failure_class=failure_class,
            verifier_verdict=verifier_verdict,
        ):
            continue
        pr_number = (
            _closing_pr_fn(repo, issue_number)
            if _closing_pr_fn
            else _closing_pr_for_issue(repo, issue_number, agent=agent)
        )
        if pr_number is None or pr_number == issue_number:
            continue
        keepalive_id = _stable_run_id(repo, pr_number, agent)
        with feedback._conn() as c:
            keep = c.execute(
                "SELECT o.merged, o.adjudicated_verdict, o.durability, o.failure_class, "
                "o.verifier_verdict FROM outcomes o WHERE o.run_id=?",
                (keepalive_id,),
            ).fetchone()
        if not keep:
            continue
        if not _outcome_scores_for_learning(
            merged=keep[0],
            adjudicated_verdict=keep[1],
            durability=keep[2],
            failure_class=keep[3],
            verifier_verdict=keep[4],
        ):
            continue
        count += 1
    return count


def backfill_issue_keyed_remote_duplicate_pairs(
    *, apply: bool = False, _closing_pr_fn=None
) -> dict[str, int]:
    """Mark keepalive rows excluded when the opener's issue-keyed remote row already scored."""
    remote_sql = REMOTE_RUN_SQL.replace("run_id", "r.run_id")
    pairs_found = 0
    pairs_changed = 0
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT r.run_id, r.agent, r.target, o.merged, o.adjudicated_verdict, "
            "o.durability, o.failure_class, o.verifier_verdict, COALESCE(o.notes,'') "
            "FROM runs r JOIN outcomes o ON r.run_id=o.run_id "
            "WHERE r.run_id LIKE 'remote:%' AND " + remote_sql
        ).fetchall()
    for (
        run_id,
        agent,
        target,
        merged,
        adjudicated_verdict,
        durability,
        failure_class,
        verifier_verdict,
        _remote_notes,
    ) in rows:
        match = _REMOTE_RUN_ID_RE.match(run_id)
        if not match or agent != match.group("agent"):
            continue
        repo = match.group("repo")
        issue_number = int(match.group("num"))
        if (target or f"{repo}#{issue_number}") != f"{repo}#{issue_number}":
            continue
        if not _outcome_scores_for_learning(
            merged=merged,
            adjudicated_verdict=adjudicated_verdict,
            durability=durability,
            failure_class=failure_class,
            verifier_verdict=verifier_verdict,
        ):
            continue
        pr_number = (
            _closing_pr_fn(repo, issue_number)
            if _closing_pr_fn
            else _closing_pr_for_issue(repo, issue_number, agent=agent)
        )
        if pr_number is None or pr_number == issue_number:
            continue
        keepalive_id = _stable_run_id(repo, pr_number, agent)
        with feedback._conn() as c:
            keep = c.execute(
                "SELECT o.merged, o.adjudicated_verdict, o.durability, o.failure_class, "
                "o.verifier_verdict, COALESCE(o.notes,'') "
                "FROM outcomes o WHERE o.run_id=?",
                (keepalive_id,),
            ).fetchone()
        if not keep:
            continue
        keep_failure = str(keep[3] or "").strip()
        if keep_failure in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES:
            continue
        if not _outcome_scores_for_learning(
            merged=keep[0],
            adjudicated_verdict=keep[1],
            durability=keep[2],
            failure_class=keep[3],
            verifier_verdict=keep[4],
        ):
            continue
        pairs_found += 1
        if keep_failure == feedback.CARRIED_BY_OTHER_PR:
            continue
        if apply:
            keep_notes = keep[5]
            note = (
                keep_notes
                if _ISSUE_KEYED_DUPLICATE_NOTE in keep_notes
                else (
                    f"{keep_notes}; {_ISSUE_KEYED_DUPLICATE_NOTE}"
                    if keep_notes
                    else _ISSUE_KEYED_DUPLICATE_NOTE
                )
            )
            with feedback._conn() as c:
                cur = c.execute(
                    "UPDATE outcomes SET merged=0, adjudicated_verdict=NULL, "
                    "durability='abandoned', failure_class=?, notes=? "
                    "WHERE run_id=? AND COALESCE(failure_class,'')=''",
                    (feedback.CARRIED_BY_OTHER_PR, note, keepalive_id),
                )
            if cur.rowcount:
                pairs_changed += 1
    still_double_scored = count_issue_keyed_double_scored_pairs(_closing_pr_fn=_closing_pr_fn)
    summary = {
        "pairs_found": pairs_found,
        "pairs_changed": pairs_changed,
        "pairs_both_scored_after": still_double_scored,
        "applied": int(apply),
    }
    print(
        "backfill_issue_keyed_duplicates: "
        f"pairs_found={pairs_found} pairs_changed={pairs_changed} "
        f"pairs_both_scored_after={still_double_scored}" + (" (dry-run)" if not apply else ""),
        file=sys.stderr,
    )
    return summary


def _source_counts() -> dict[str, int]:
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT COALESCE(source,'NULL'), COUNT(*) FROM runs GROUP BY COALESCE(source,'NULL')"
        ).fetchall()
    return {source: count for source, count in rows}


def _record_attribution(summary: IngestSummary, source: str) -> None:
    attribution = summary["attribution"]
    key = "blocked" if source == ATTRIBUTION_UNRESOLVED else "let_through"
    attribution[key] = cast(int, attribution[key]) + 1
    by_source = cast(dict[str, int], attribution["by_source"])
    by_source[source] = int(by_source.get(source, 0)) + 1


def _update_attribution(run_id: str, agent: str, source: str) -> None:
    """Change only attribution fields: historical run IDs stay immutable."""
    with feedback._conn() as c:
        row = c.execute("SELECT routing_metadata FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if not row:
            return
        metadata = feedback._routing_metadata_dict(row[0])
        metadata["attribution_source"] = source
        c.execute(
            "UPDATE runs SET agent=?, routing_metadata=? WHERE run_id=?",
            (agent, json.dumps(metadata, sort_keys=True), run_id),
        )


def _gh_api_json(path: str) -> object | None:
    """Read-only GitHub API reader, reserved for the explicit historical backfill."""
    return _run_json(["gh", "api", path])


def _backfill_evidence(repo: str, pr_number: int) -> dict:
    """Return evidence readable now; this is the only new live-GitHub access path."""
    pr = _gh_api_json(f"repos/{repo}/pulls/{pr_number}")
    if not isinstance(pr, dict):
        return {}
    labels = _label_names(pr)
    job_names: list[str] = []
    runs = _gh_api_json(
        f"repos/{repo}/actions/workflows/agents-keepalive-loop.yml/runs?event=pull_request&per_page=100"
    )
    if isinstance(runs, dict):
        matching = [
            run
            for run in runs.get("workflow_runs") or []
            if any(str(p.get("number")) == str(pr_number) for p in run.get("pull_requests") or [])
        ]
        if matching:
            newest = max(matching, key=lambda run: int(run.get("id") or 0))
            jobs = _gh_api_json(f"repos/{repo}/actions/runs/{newest['id']}/jobs?per_page=100")
            if isinstance(jobs, dict):
                job_names = [str(job.get("name") or "") for job in jobs.get("jobs") or []]
    return {
        "labels": labels,
        "job_names": job_names,
        "author": _author_login(pr),
        "summary": str(pr.get("body") or ""),
    }


def _backfill_evidence_batch(repo: str, numbers: list[int]) -> dict[int, dict]:
    """One GraphQL query per 40 PRs: branch, author, labels, commit identities, body, createdAt.
    Replaces three REST calls per PR; a failed chunk simply leaves its PRs to the per-PR fallback.
    """
    owner, _, name = repo.partition("/")
    out: dict[int, dict] = {}
    for i in range(0, len(numbers), 40):
        chunk = numbers[i : i + 40]
        fields = " ".join(
            f"p{n}: pullRequest(number:{n}){{ number headRefName createdAt author{{login}} "
            f"labels(first:30){{nodes{{name}}}} commits(last:30){{nodes{{commit{{author{{name email "
            f"user{{login}}}} message}}}}}} body }}"
            for n in chunk
        )
        query = f'query {{ repository(owner:"{owner}", name:"{name}") {{ {fields} }} }}'
        data = _run_json(["gh", "api", "graphql", "-f", f"query={query}"], timeout=120)
        payload = data.get("data") if isinstance(data, dict) else None
        repo_data = payload.get("repository") if isinstance(payload, dict) else None
        if repo_data is None and len(chunk) > 1:
            # One deleted or inaccessible PR fails the whole query (gh exits non-zero on any GraphQL
            # error, and _run_json drops the partial data). Ask for each PR alone so the others keep
            # their branch and commit evidence instead of falling back to the label-only REST path —
            # the 2026-09-15 apply left 126 rows unresolved for exactly this reason.
            for n in chunk:
                out.update(_backfill_evidence_batch(repo, [n]))
            continue
        for pr in (repo_data or {}).values():
            if not isinstance(pr, dict) or pr.get("number") is None:
                continue
            raw_labels = pr.get("labels")
            labels_node: dict = raw_labels if isinstance(raw_labels, dict) else {}
            labels = [
                str(n.get("name"))
                for n in labels_node.get("nodes") or []
                if isinstance(n, dict) and n.get("name")
            ]
            raw_author = pr.get("author")
            author_node: dict = raw_author if isinstance(raw_author, dict) else {}
            out[int(pr["number"])] = {
                "labels": labels,
                "job_names": [],
                "author": author_node.get("login"),
                "summary": str(pr.get("body") or ""),
                "head_ref": str(pr.get("headRefName") or ""),
                "commit_identities": _commit_identities(pr),
                "created_ts": _created_epoch(pr),
            }
    return out


BACKFILL_LIMIT_DEFAULT = 200


def backfill_attribution(
    *,
    apply: bool = False,
    backfill_limit: int = BACKFILL_LIMIT_DEFAULT,
    _evidence_fetch_fn=None,
) -> dict:
    """Re-derive existing keepalive:none rows without changing their stable run IDs."""
    fetch_evidence = _evidence_fetch_fn or _backfill_evidence
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT run_id, target, routing_metadata FROM runs WHERE source='keepalive' AND agent=? "
            "ORDER BY run_id DESC",
            (NON_AGENT,),
        ).fetchall()
    pending: list[tuple[str, str]] = []
    for run_id, target, routing_metadata_raw in rows:
        metadata = feedback._routing_metadata_dict(routing_metadata_raw)
        existing_source = metadata.get("attribution_source")
        if existing_source and existing_source != ATTRIBUTION_UNRESOLVED:
            continue
        pending.append((str(run_id), str(target or "")))
    before = len(pending)
    summary: dict[str, Any] = {
        "before_none": before,
        "after_none": before,
        "let_through": 0,
        "blocked": 0,
        "by_source": {},
        "examined": 0,
        "resolved": 0,
        "unresolved": 0,
        "remaining": before,
        "backfill_limit": backfill_limit,
    }
    # Prefetch in batches: the rows this call will examine, grouped by repository.
    batch: dict[tuple[str, int], dict] = {}
    if _evidence_fetch_fn is None:
        by_repo: dict[str, list[int]] = {}
        for _run_id, target in pending[:backfill_limit]:
            match = re.fullmatch(r"([^#]+)#(\d+)", target)
            if match:
                by_repo.setdefault(match.group(1), []).append(int(match.group(2)))
        for repo, numbers in by_repo.items():
            for number, evidence in _backfill_evidence_batch(repo, numbers).items():
                batch[(repo, number)] = evidence
    examined = 0
    for run_id, target in pending:
        if examined >= backfill_limit:
            break
        examined += 1
        if examined % 25 == 0:
            print(
                f"backfill_attribution: examined {examined}/{min(backfill_limit, before)} "
                f"(resolved={summary['resolved']} unresolved={summary['unresolved']})",
                file=sys.stderr,
            )
        match = re.fullmatch(r"([^#]+)#(\d+)", target)
        if not match:
            summary["blocked"] += 1
            summary["unresolved"] += 1
            summary["by_source"][ATTRIBUTION_UNRESOLVED] = (
                summary["by_source"].get(ATTRIBUTION_UNRESOLVED, 0) + 1
            )
            continue
        repo, number = match.group(1), int(match.group(2))
        evidence = batch.get((repo, number)) or fetch_evidence(repo, number) or {}
        agent, source = derive_attribution(
            list(evidence.get("labels") or []),
            job_names=list(evidence.get("job_names") or []),
            author=evidence.get("author"),
            summary=evidence.get("summary"),
            head_ref=evidence.get("head_ref"),
            commit_identities=list(evidence.get("commit_identities") or []),
            repo=repo,
            created_ts=evidence.get("created_ts"),
        )
        summary["by_source"][source] = summary["by_source"].get(source, 0) + 1
        if source == ATTRIBUTION_UNRESOLVED:
            summary["blocked"] += 1
            summary["unresolved"] += 1
            continue
        summary["let_through"] += 1
        summary["resolved"] += 1
        if apply:
            _update_attribution(run_id, agent, source)
    summary["examined"] = examined
    summary["remaining"] = max(0, before - examined)
    summary["after_none"] = before - summary["let_through"] if apply else before
    summary["applied"] = apply
    print(
        "backfill_attribution: "
        f"examined={examined} resolved={summary['resolved']} "
        f"unresolved={summary['unresolved']} remaining={summary['remaining']}",
        file=sys.stderr,
    )
    return summary


def _gh_throttle(resource: str) -> None:
    """Pace/defer against the shared GitHub rate budget (gh_capacity) when ORCH_GH_THROTTLE=1;
    no-op + fail-open otherwise so the ingest never breaks on a missing/erroring module."""
    try:
        import gh_capacity

        gh_capacity.throttle_if_enabled(resource)
    except Exception:
        pass


def _outcome_for_pr(
    repo: str,
    pr: dict,
    run: dict,
    *,
    now: int | None = None,
    _revert_fn=None,
    revert_cache: dict | None = None,
    _fix_fn=None,
    fix_cache: dict | None = None,
    fix_since: dict | None = None,
) -> dict | None:
    oc = outcomes.state_to_outcome(pr)
    if not oc:
        return None
    decision = pr.get("_verifier_decision")
    if (
        isinstance(decision, dict)
        and decision.get("verdict") in {"PASS", "NON_PASS"}
        and isinstance(pr.get("number"), int)
        and durability_sweep.verifier_candidate_run_ids(
            repo, pr["number"], prospective_run_id=run["run_id"]
        )
        == {run["run_id"]}
    ):
        oc["verifier_verdict"] = decision["verdict"]
    if oc.get("merged"):
        pr_for_durability = dict(pr)
        pr_for_durability.setdefault("repo", repo)
        pr_for_durability.setdefault("number", pr.get("number"))
        verdict = durability_sweep.classify_durability(
            run,
            pr_for_durability,
            now=now,
            _revert_fn=_revert_fn,
            revert_cache=revert_cache,
            _fix_fn=_fix_fn,
            fix_cache=fix_cache,
            fix_since=fix_since,
        )
        if verdict.get("durability"):
            oc["durability"] = verdict["durability"]
            oc["notes"] = verdict.get("notes")
    return oc


def _with_replacement_read(
    repo: str,
    pr: dict,
    oc: dict | None,
    existing: dict | None,
    read,
    now: int,
    counts: dict,
) -> dict | None:
    """A PR closed unmerged is read before its FIRST outcome: does a PR linked to its issue carry its
    head (`outcomes.attach_keepalive_replacement`)? The answer replaces the FAIL `oc` holds, or, when
    GitHub did not answer, leaves no outcome, so the run is asked again (here while the PR is in the
    lookback, and by the remote ingest, which selects every keepalive row without an outcome). A
    decided row is never re-read here; the re-judge owns those. `read` None (injected PRs) reads
    nothing and keeps the FAIL, as before the read existed."""
    if (
        read is None
        or oc is None
        or existing is not None
        or str(pr.get("state") or "").upper() != "CLOSED"
        or pr.get("mergedAt")
        or pr.get("number") is None
    ):
        return oc
    _gh_throttle("graphql")
    judged = outcomes.attach_keepalive_replacement(
        dict(pr), repo, int(pr["number"]), now=now, read=read
    )
    outcomes.count_keepalive_replacement(counts, judged)
    return outcomes.state_to_outcome(judged)


def _should_record_outcome(existing: dict | None, oc: dict | None) -> bool:
    if oc is None:
        return False
    if existing is None:
        return True
    if oc.get("verifier_verdict") and oc["verifier_verdict"] != existing.get("verifier_verdict"):
        return True
    existing_durability = existing.get("durability")
    new_durability = oc.get("durability")
    if existing_durability in (None, "pending") and new_durability not in (None, "pending"):
        return True
    if process_suppression_reason(oc.get("notes")) and not process_suppression_reason(
        existing.get("notes")
    ):
        return True
    return False


def ingest_keepalive_outcomes(
    repos: list[str] | None = None,
    *,
    lookback_days: int = 30,
    dry_run: bool = False,
    _pr_fetch_fn=None,
    _now: int | None = None,
    _revert_fn=None,
    include_non_agent: bool = False,
    _closure_context_fn=None,
    _evidence_fetch_fn=None,
    _verifier_fetch_fn=None,
    _fix_fn=None,
    _dispatch_times_fn=None,
    _policy_at_dispatch_fn=None,
    _issue_fetch_fn=None,
    _spec_dir=None,
    _replacement_fn=None,
    _pr_files_fn=None,
    _hollow_body_fns=None,
    shadow_budget: int | None = None,
) -> IngestSummary:
    repos = repos or _active_repos()
    pr_fetch_fn = _pr_fetch_fn or _fetch_prs
    closure_context_fn = _closure_context_fn or _fetch_pr_context
    # Injected PRs mean an offline run, which makes no live read (the verifier's rule below).
    replacement_fn = _replacement_fn or (
        outcomes.keepalive_replacement if _pr_fetch_fn is None else None
    )
    read_now = int(_now or time.time())
    verifier_fetch_fn = _verifier_fetch_fn or (
        verifier_evidence.fetch_lifecycle if _pr_fetch_fn is None else lambda _repo, _nums: {}
    )
    dispatch_times_fn = _dispatch_times_fn or (
        _fetch_dispatch_times if _pr_fetch_fn is None else lambda _repo, _number, _agent: None
    )
    policy_at_dispatch_fn = _policy_at_dispatch_fn or _export_policy_at
    # Injected PRs mean an offline run: no live file read, so no derived break (counted unread).
    pr_files_fn = _pr_files_fn or (
        _fetch_pr_files if _pr_fetch_fn is None else lambda _repo, _number: None
    )
    policy_cache: dict[int, dict | None] = {}

    def cached_policy(timestamp: int) -> dict | None:
        if timestamp not in policy_cache:
            policy_cache[timestamp] = policy_at_dispatch_fn(timestamp)
        return policy_cache[timestamp]

    revert_fn = _revert_fn
    if dry_run and revert_fn is None:

        def revert_fn(_pr):
            return (None, "dry-run skips live revert scan")

    # The fix-PR read follows the verifier's rule above: injected PRs mean an offline run, which
    # reads no fix PR (every one read, none names a change), and a dry run skips the live read.
    fix_fn = _fix_fn
    if fix_fn is None and _pr_fetch_fn is not None:

        def fix_fn(_repo, _since, _until=None):
            return [], True

    if fix_fn is None and dry_run:

        def fix_fn(_repo, _since, _until=None):
            return None, False

    revert_cache: dict = {}  # repo -> cached revert search; 1 search/repo across the ingest
    fix_cache: dict = {}  # repo -> its one fix-PR read across the ingest (read_fix_window)
    summary: IngestSummary = {
        "repos": len(repos),
        "prs_seen": 0,
        "runs_recorded": 0,
        "outcomes_recorded": 0,
        "skipped_existing": 0,
        "non_agent_prs_seen": 0,
        "non_agent_runs_recorded": 0,
        "by_source": {},
        "attribution": {"let_through": 0, "blocked": 0, "by_source": {}},
        "fetch_failed_repos": [],
        "commit_identity_enriched": 0,
        "verifier_verdicts_seen": 0,
        "runtime_ac_specs_authored": 0,
        "runtime_ac_shadow_errors": [],
        "runtime_ac_checkout_failures": 0,
        "runtime_ac_checkout_errors": [],
        "runtime_ac_shadow_slots": {},
        "runtime_ac_hollow_tasks": {},
        # What the read before each closed PR's first outcome answered; `waiting` is the blocking
        # number of its one wait, and every one drains on an answer or at the horizon.
        "replacements": outcomes.keepalive_replacement_counts(),
    }

    shadow_execution_attempts = 0
    # One budget spans all repositories; the flag orchestrate.sh exports raises it above the
    # constant, and an explicit argument (the one-off backfill) wins over both.
    import runtime_ac_gate as _runtime_ac_gate

    shadow_budget_limit = (
        max(0, int(shadow_budget))
        if shadow_budget is not None
        else _runtime_ac_gate.execution_budget(default=MAX_RUNTIME_AC_SHADOW_EXECUTIONS)
    )

    # How the budget was spent, blocking and drainable side by side (ORCH-ANCHOR:
    # shadow-execution-slot): `refused_for_budget` is what the budget held back; the two skips are
    # heads that never needed a slot. All five are counts, and 0 is a real reading.
    slots = {
        "limit": shadow_budget_limit,
        "used": 0,
        "refused_for_budget": 0,
        "head_already_executed": 0,
        "no_executable_check": 0,
        # ORCH-ANCHOR: shadow-derived-break. `derived` is the part of `used` spent deriving a
        # break from the PR's own changed tests; `derive_files_unread` the no-executable-check
        # specs whose PR file list GitHub did not answer (retried by the next ingest).
        "derived": 0,
        "derive_files_unread": 0,
    }
    summary["runtime_ac_shadow_slots"] = slots
    import runtime_ac_hollow as _runtime_ac_hollow

    # ORCH-ANCHOR: shadow-hollow-route. Every outcome of routing a current head's hollow finding
    # to the agent working the PR; all keys present, 0 a real reading, and the counts sum to the
    # route calls (an outcome not listed is still counted, under its own name).
    hollow_routes = {key: 0 for key in _runtime_ac_hollow.ROUTE_OUTCOMES}
    summary["runtime_ac_hollow_tasks"] = hollow_routes
    # Injected PRs mean an offline run: no live PR body is read or written (counted body_unread).
    hollow_read, hollow_write = _hollow_body_fns or (
        (_runtime_ac_hollow.live_body, _runtime_ac_hollow.patch_body)
        if _pr_fetch_fn is None
        else (lambda _repo, _number: None, lambda _repo, _number, _body: False)
    )
    # ORCH-ANCHOR: shadow-open-first. Closed PRs' observations wait until every open PR has had
    # its turn at the slots: a finding can reach an agent only while its PR is open, and on
    # 2026-12-17 the first FAIL of 57 of 63 PRs with a hollow-or-failed break was observed after
    # the merge. Closed PRs are still observed, after.
    deferred_shadow: list[tuple] = []
    executed_index: dict = {}

    def executed_heads():
        # Read once per ingest, and only when a slot is about to be decided.
        if "heads" not in executed_index:
            executed_index["heads"] = _runtime_ac_gate.shadow_executed_heads()
        return executed_index["heads"]

    def route_hollow(repo, pr, evidence):
        if not _runtime_ac_hollow.enabled():
            hollow_routes["switched_off"] += 1
            return
        route_kw: dict = {"read_body": hollow_read, "write_body": hollow_write}
        # Injected PR fetches mean an offline run: the list snapshot is the live target too.
        if _pr_fetch_fn is not None:
            route_kw["read_target"] = lambda _repo, _number, snap=pr: snap
        try:
            outcome = _runtime_ac_hollow.route(repo, pr, evidence, **route_kw)
        except Exception as exc:  # noqa: BLE001 - routing never stops the ingest
            summary["runtime_ac_shadow_errors"].append(
                f"{repo}#{pr.get('number')}: hollow route: {type(exc).__name__}: {str(exc)[:160]}"
            )
            hollow_routes["error"] += 1
            return
        hollow_routes[str(outcome)] = hollow_routes.get(str(outcome), 0) + 1

    def observe_shadow(repo, pr, run_id, *, deferred=False):
        nonlocal shadow_execution_attempts
        if _runtime_ac_gate.retired():
            return  # no spec is authored, observed or run for a retired check
        target = f"{repo}#{int(pr['number'])}"
        if not deferred and str(pr.get("state") or "").upper() != "OPEN":
            deferred_shadow.append((repo, pr, run_id))
            return

        if not dry_run:
            # The older issue names keepalive_ingest.py; this is the deployed ingest edge.
            # Source authoring/observation cannot alter the PR outcome or the hard merge gate.
            import runtime_ac_gate

            try:
                authored = runtime_ac_gate.author_keepalive_spec(
                    repo,
                    pr,
                    run_id,
                    spec_dir=_spec_dir,
                    issue_fetch_fn=_issue_fetch_fn
                    or (_fetch_issue_body if _pr_fetch_fn is None else lambda _r, _n: None),
                )
                if authored.get("spec_authored"):
                    summary["runtime_ac_specs_authored"] += 1
                if authored.get("status") in {"authored", "existing"}:
                    observation = {"spec_dir": _spec_dir, "head_sha": pr.get("headRefOid")}
                    skip = None
                    if runtime_ac_gate.env_flag(os.environ, "ORCH_RUN_RUNTIME_AC"):
                        skip = runtime_ac_gate.shadow_execution_skip(
                            target,
                            pr.get("headRefOid"),
                            spec_dir=_spec_dir,
                            executed_heads=executed_heads(),
                        )
                    derive = False
                    if (
                        skip == runtime_ac_gate.SHADOW_NO_EXECUTABLE_CHECK
                        and runtime_ac_gate.derived_break_enabled()
                    ):
                        files = pr_files_fn(repo, int(pr["number"]))
                        if files is None:
                            slots["derive_files_unread"] += 1
                        skip = runtime_ac_gate.shadow_derived_slot(
                            target,
                            pr.get("headRefOid"),
                            files=files,
                            executed_heads=executed_heads(),
                        )
                        derive = skip is None
                    if not runtime_ac_gate.env_flag(os.environ, "ORCH_RUN_RUNTIME_AC"):
                        runtime_ac_gate.observe_shadow_spec(target, run_id, **observation)
                    elif skip == runtime_ac_gate.SHADOW_HEAD_ALREADY_EXECUTED:
                        # Same head, same once-authored spec: its executed event stands, so no new
                        # observation is written and no slot is spent.
                        slots["head_already_executed"] += 1
                        # Its stored evidence still routes: a lost body edit is re-routed here.
                        route_hollow(
                            repo,
                            pr,
                            (executed_heads() or {}).get(
                                (target.lower(), str(pr.get("headRefOid") or ""))
                            ),
                        )
                    elif skip == runtime_ac_gate.SHADOW_NO_EXECUTABLE_CHECK:
                        slots["no_executable_check"] += 1
                        runtime_ac_gate.observe_shadow_spec(
                            target, run_id, **observation, unavailable_reason=skip
                        )
                    elif shadow_execution_attempts >= shadow_budget_limit:
                        slots["refused_for_budget"] += 1
                        runtime_ac_gate.observe_shadow_spec(
                            target,
                            run_id,
                            **observation,
                            unavailable_reason="shadow_execution_budget",
                        )
                    else:
                        import provision

                        shadow_execution_attempts += 1
                        slots["used"] += 1
                        if derive:
                            slots["derived"] += 1
                            observation["derive_break"] = True
                        observed = False
                        try:
                            with provision.temporary_exact_head_worktree(
                                target, pr.get("headRefOid")
                            ) as checkout:
                                # Keep verifier errors distinct from checkout/cleanup failures.
                                try:
                                    shadow = runtime_ac_gate.observe_shadow_spec(
                                        target,
                                        run_id,
                                        **observation,
                                        worktree=checkout,
                                    )
                                    if (shadow or {}).get("environment_error"):
                                        summary["runtime_ac_shadow_errors"].append(
                                            f"{target}: environment: {shadow['environment_error']}"
                                        )
                                    route_hollow(repo, pr, (shadow or {}).get("audit_evidence"))
                                except Exception as exc:
                                    summary["runtime_ac_shadow_errors"].append(f"{target}: {exc}")
                                observed = True
                        except Exception as exc:
                            summary["runtime_ac_checkout_failures"] += 1
                            summary["runtime_ac_checkout_errors"].append(f"{target}: {exc}")
                            if not observed:
                                runtime_ac_gate.observe_shadow_spec(
                                    target,
                                    run_id,
                                    **observation,
                                    unavailable_reason="shadow_checkout_failed",
                                )
                elif authored.get("error"):
                    summary["runtime_ac_shadow_errors"].append(f"{target}: {authored['error']}")
            except Exception as exc:
                summary["runtime_ac_shadow_errors"].append(f"{target}: {exc}")

    for repo in repos:
        _gh_throttle("core")  # `gh pr list` per repo = CORE (5000/hr)
        prs = pr_fetch_fn(repo, lookback_days)
        if prs is None:
            # A failed `gh pr list` is NOT an empty repo. Name it in the summary and on stderr so
            # `prs_seen: 0` can never again pass for three days as "nothing merged".
            summary["fetch_failed_repos"].append(repo)
            print(
                f"keepalive_outcomes: gh pr list FAILED for {repo} — its PRs were not ingested "
                "this run (a fetch failure, not an empty repo)",
                file=sys.stderr,
            )
            continue
        if not isinstance(prs, list):
            prs = []
        # ONE fix-PR read for this repo, from its oldest merge past grace, never one per PR.
        fix_since = durability_sweep.fix_search_plan(
            (
                (repo, durability_sweep._parse_gh_ts(pr.get("mergedAt")))
                for pr in prs
                if str(pr.get("state") or "").upper() == "MERGED"
            ),
            now=int(_now or time.time()),
        )
        verifier_numbers = [
            int(pr["number"])
            for pr in prs
            if pr.get("number") is not None and str(pr.get("state") or "").upper() == "MERGED"
        ]
        verifier_decisions = verifier_fetch_fn(repo, verifier_numbers) if verifier_numbers else {}
        for pr in prs:
            number = pr.get("number")
            decision = verifier_decisions.get(int(number)) if number is not None else None
            if decision:
                pr["_verifier_decision"] = decision
                if decision.get("verdict") in {"PASS", "NON_PASS"}:
                    summary["verifier_verdicts_seen"] += 1
        summary["commit_identity_enriched"] += _attach_commit_identities(
            repo, prs, evidence_fn=_evidence_fetch_fn
        )
        for pr in prs:
            labels = _label_names(pr)
            agent, attribution_source = derive_attribution(
                labels,
                author=_author_login(pr),
                summary=str(pr.get("body") or ""),
                head_ref=str(pr.get("headRefName") or ""),
                commit_identities=pr.get("_commit_identities") or _commit_identities(pr),
                repo=repo,
                created_ts=_created_epoch(pr),
            )
            pr_number = pr.get("number")
            if pr_number is None:
                continue
            pr_number = int(pr_number)
            if agent == NON_AGENT:
                if not include_non_agent:
                    continue
                target = f"{repo}#{pr_number}"
                run_id = _stable_non_agent_run_id(repo, pr_number)
                run = {
                    "run_id": run_id,
                    "target": target,
                    "mode": "remote",
                    "pr_number": pr_number,
                }
                oc = _outcome_for_pr(
                    repo,
                    pr,
                    run,
                    now=_now,
                    _revert_fn=revert_fn,
                    revert_cache=revert_cache,
                    _fix_fn=fix_fn,
                    fix_cache=fix_cache,
                    fix_since=fix_since,
                )
                # Non-agent rows are process evidence, not active assignments; skip open PRs until
                # they become terminal so the Brain does not accumulate unlabeled in-flight noise.
                if oc is None:
                    continue
                summary["prs_seen"] += 1
                summary["non_agent_prs_seen"] += 1
                _record_attribution(summary, attribution_source)
                if _existing_remote_for_pr(repo, pr_number):
                    summary["skipped_existing"] += 1
                    continue

                task_type = _task_type_from_labels(labels)
                work_type = _work_type(labels, str(pr.get("title") or ""), _author_login(pr))
                run_already_exists = _run_exists(run_id)
                existing_oc = _existing_outcome(run_id)
                # The run is recorded below even when the read leaves no outcome: a terminal PR's
                # row is what the remote ingest retries from once the PR leaves the lookback.
                oc = _with_replacement_read(
                    repo, pr, oc, existing_oc, replacement_fn, read_now, summary["replacements"]
                )
                oc = _maybe_mark_process_ignore(repo, pr, work_type, oc, closure_context_fn)

                if run_already_exists:
                    summary["skipped_existing"] += 1
                elif not dry_run:
                    feedback.record_run(
                        run_id,
                        target,
                        task_type,
                        NON_AGENT,
                        mode="remote",
                        rationale="keepalive-discovered non-agent PR",
                        pr_number=pr_number,
                        ts=_run_ts(pr),
                        model=None,
                        source="keepalive",
                        assignment=NON_AGENT,
                        work_type=work_type,
                        routing_metadata={"attribution_source": attribution_source},
                    )
                    summary["runs_recorded"] += 1
                    summary["non_agent_runs_recorded"] += 1
                elif dry_run:
                    summary["runs_recorded"] += 1
                    summary["non_agent_runs_recorded"] += 1

                if oc is not None and _should_record_outcome(existing_oc, oc):
                    if not dry_run:
                        feedback.record_outcome(run_id, **oc)
                    summary["outcomes_recorded"] += 1
                continue

            summary["prs_seen"] += 1
            _record_attribution(summary, attribution_source)
            existing_run_id = _existing_remote_for_pr(
                repo,
                pr_number,
                agent=agent,
                closing_issue_numbers=_closing_issue_numbers_from_pr(pr),
            )
            if existing_run_id:
                decision = pr.get("_verifier_decision")
                if isinstance(decision, dict) and durability_sweep.verifier_candidate_run_ids(
                    repo, pr_number
                ) == {existing_run_id}:
                    if not dry_run:
                        verifier_evidence.record_decision(
                            existing_run_id, repo, pr_number, decision
                        )
                observe_shadow(repo, pr, existing_run_id)
                if not dry_run:
                    _stamp_existing_dispatch_policy(
                        existing_run_id,
                        repo,
                        pr_number,
                        agent,
                        dispatch_times_fn,
                        cached_policy,
                        settled_ts=_parse_gh_ts(pr.get("mergedAt") or pr.get("closedAt")),
                    )
                summary["skipped_existing"] += 1
                continue

            task_type = _task_type_from_labels(labels)
            work_type = _work_type(labels, str(pr.get("title") or ""), _author_login(pr))
            target = f"{repo}#{pr_number}"
            run_id = _stable_run_id(repo, pr_number, agent)
            run = {"run_id": run_id, "target": target, "mode": "remote", "pr_number": pr_number}
            run_already_exists = _run_exists(run_id)
            existing_oc = _existing_outcome(run_id)
            oc = _outcome_for_pr(
                repo,
                pr,
                run,
                now=_now,
                _revert_fn=revert_fn,
                revert_cache=revert_cache,
                _fix_fn=fix_fn,
                fix_cache=fix_cache,
                fix_since=fix_since,
            )
            oc = _with_replacement_read(
                repo, pr, oc, existing_oc, replacement_fn, read_now, summary["replacements"]
            )
            oc = _maybe_mark_process_ignore(repo, pr, work_type, oc, closure_context_fn)

            if run_already_exists:
                summary["skipped_existing"] += 1
            elif not dry_run:
                routing_metadata: dict[str, Any] = {"attribution_source": attribution_source}
                routing_metadata.update(
                    _dispatch_policy_metadata(
                        dispatch_times_fn(repo, pr_number, agent), cached_policy
                    )
                )
                settled_ts = _parse_gh_ts(pr.get("mergedAt") or pr.get("closedAt"))
                if routing_metadata.get("dispatch_policies") and settled_ts is not None:
                    routing_metadata["policy_settled_ts"] = settled_ts
                feedback.record_run(
                    run_id,
                    target,
                    task_type,
                    agent,
                    mode="remote",
                    rationale="keepalive-discovered agent PR",
                    pr_number=pr_number,
                    ts=_run_ts(pr),
                    model=None,
                    source="keepalive",
                    assignment="assigned",
                    work_type=work_type,
                    routing_metadata=routing_metadata,
                )
                summary["runs_recorded"] += 1
            elif dry_run:
                summary["runs_recorded"] += 1

            observe_shadow(repo, pr, run_id)

            if oc is not None and _should_record_outcome(existing_oc, oc):
                if not dry_run:
                    feedback.record_outcome(run_id, **oc)
                summary["outcomes_recorded"] += 1

    # ORCH-ANCHOR: shadow-open-first. Closed PRs take what slots the open ones left.
    for repo, pr, run_id in deferred_shadow:
        observe_shadow(repo, pr, run_id, deferred=True)

    summary["by_source"] = _source_counts()
    return summary


def _iso_days_ago(now: int, days: int) -> str:
    dt = _dt.datetime.fromtimestamp(now - days * 86400, _dt.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _selftest_dispatch_policy(now: int) -> None:
    """Offline regression: late ingestion must join the export active at the runner's start."""
    from unittest import mock

    earlier, boundary = now - 3600, now - 1800
    old_sha, new_sha = "a" * 40, "b" * 40

    def document(version, mode):
        return {
            "schema": route_weights_export.SCHEMA,
            "source_version": version,
            "exploration": {"policy_version": f"policy-{version}", "mode": mode},
        }

    documents = {
        old_sha: document(1, "epsilon-greedy"),
        new_sha: document(2, "thompson-hybrid"),
    }

    def runner_comment(number, timestamp, *, login="github-actions[bot]", provider="codex"):
        return outcomes._runner_comment(
            "runner-reservation",
            provider,
            number,
            {
                "provider": provider,
                "pr_number": number,
                "reservation_id": f"{number}:{timestamp}",
                "started_at": outcomes._iso(timestamp),
            },
            login,
        )

    prs = [
        {
            "number": number,
            "state": "MERGED",
            "labels": [{"name": "agent:codex"}],
            "createdAt": outcomes._iso(earlier - 7200),
            "mergedAt": outcomes._iso(now),
            "title": "Dispatch policy fixture",
        }
        for number in (101, 102)
    ]

    def fake_json(args, **kwargs):
        endpoint = args[-1]
        if "comments?" in endpoint:
            number = int(endpoint.split("/issues/")[1].split("/")[0])
            started = earlier if number == 101 else boundary
            # Complete pagination, with untrusted and wrong-provider timestamps excluded.
            return [
                [runner_comment(number, started)],
                [
                    runner_comment(number, now, login="mallory"),
                    runner_comment(number, now, provider="gemini"),
                ],
            ]
        if "/commits?" in endpoint:
            until = endpoint.split("&until=")[1].split("&")[0]
            timestamp = outcomes.utc_epoch.from_iso(until)
            assert timestamp is not None
            return [{"sha": old_sha if timestamp < boundary else new_sha}]
        assert "/contents/config/route-weights.json?ref=" in endpoint, endpoint
        return documents[endpoint.split("?ref=")[1]]

    with mock.patch(__name__ + "._run_json", side_effect=fake_json) as fetch:
        result = ingest_keepalive_outcomes(
            ["policy/fixture"],
            _pr_fetch_fn=lambda _repo, _days: prs,
            _dispatch_times_fn=_fetch_dispatch_times,
            _revert_fn=lambda _pr: (False, "not reverted"),
            _now=now,
        )
        assert result["runs_recorded"] == 2, result
        with feedback._conn() as c:
            rows = c.execute(
                "SELECT r.pr_number, r.routing_metadata, o.run_id "
                "FROM runs r JOIN outcomes o ON r.run_id=o.run_id "
                "WHERE r.target LIKE 'policy/fixture#%' ORDER BY r.pr_number"
            ).fetchall()
        assert len(rows) == 2, rows
        for row, version, started in zip(rows, (1, 2), (earlier, boundary)):
            metadata = json.loads(row[1])
            assert metadata["policy_version"] == f"policy-{version}", metadata
            assert metadata["dispatch_ts"] == started, metadata
            assert metadata["attribution_source"] == "agent_label", metadata
            assert "exploration" not in metadata  # A policy tag alone does not prove exploration.
        assert _fetch_dispatch_times("policy/fixture", 101, "codex") == [earlier]
        old = _export_policy_at(earlier)
        new = _export_policy_at(boundary)
        assert old and new
        mixed = _dispatch_policy_metadata([earlier, boundary], _export_policy_at)
        assert "policy_version" not in mixed, mixed
        assert [p["policy_version"] for p in mixed["dispatch_policies"]] == ["policy-1", "policy-2"]
        same = _dispatch_policy_metadata([earlier, earlier + 60], _export_policy_at)
        assert same["policy_version"] == "policy-1", same
        assert len(same["dispatch_policies"]) == 2, same
        assert _dispatch_policy_metadata([earlier], lambda _ts: None) == {}
        assert _dispatch_policy_metadata(None, _export_policy_at) == {}
        before = fetch.call_count
        ingest_keepalive_outcomes(
            ["policy/fixture"],
            _pr_fetch_fn=lambda _repo, _days: prs,
            _dispatch_times_fn=_fetch_dispatch_times,
            dry_run=True,
        )
        assert fetch.call_count == before  # Existing rows and dry runs do not refetch provenance.

        # Retry a row first discovered while runner provenance was unavailable. Neither its run
        # timestamp nor its joined outcome changes, and unrelated routing metadata survives.
        feedback.record_run(
            "policy-retry",
            "policy/fixture#103",
            "implement",
            "codex",
            mode="remote",
            source="keepalive",
            ts=earlier - 60,
            routing_metadata={"attribution_source": "agent_label"},
        )
        feedback.record_outcome("policy-retry", merged=True, durability="durable")
        result = ingest_keepalive_outcomes(
            ["policy/fixture"],
            _pr_fetch_fn=lambda _repo, _days: [{**prs[0], "number": 103}],
            _dispatch_times_fn=lambda _repo, _number, _agent: [earlier],
        )
        assert result["runs_recorded"] == 0, result
        with feedback._conn() as c:
            row = c.execute(
                "SELECT r.ts, r.routing_metadata, o.durability FROM runs r "
                "JOIN outcomes o ON o.run_id=r.run_id WHERE r.run_id='policy-retry'"
            ).fetchone()
        assert row is not None, "policy-retry"
        assert row[0] == earlier - 60 and row[2] == "durable", row
        assert json.loads(row[1])["policy_version"] == "policy-1", row
        assert json.loads(row[1])["attribution_source"] == "agent_label", row

        # A run first observed while open must be refreshed at settlement: new rounds can span
        # policy arms. A failed final lookup must not leave its provisional arm on the outcome.
        for number, times in ((104, [earlier, boundary]), (105, None)):
            run_id = f"policy-open-{number}"
            feedback.record_run(
                run_id,
                f"policy/fixture#{number}",
                "implement",
                "codex",
                mode="remote",
                source="keepalive",
                routing_metadata={"policy_version": "policy-1"},
            )
            ingest_keepalive_outcomes(
                ["policy/fixture"],
                _pr_fetch_fn=lambda _repo, _days: [{**prs[0], "number": number}],
                _dispatch_times_fn=lambda _repo, _number, _agent: times,
            )
            with feedback._conn() as c:
                stored_metadata = c.execute(
                    "SELECT routing_metadata FROM runs WHERE run_id=?", (run_id,)
                ).fetchone()
                assert stored_metadata is not None, run_id
                metadata = json.loads(stored_metadata[0])
            assert "policy_version" not in metadata, metadata
            if times:
                assert len(metadata["dispatch_policies"]) == 2, metadata
                assert metadata["policy_settled_ts"] == now, metadata

    invalid_responses: tuple[Any, ...] = (None, [], {}, [{"sha": "invalid"}])
    for response in invalid_responses:
        with mock.patch(__name__ + "._run_json", return_value=response):
            assert _export_policy_at(earlier) is None, response
            assert _fetch_dispatch_times("policy/fixture", 101, "codex") in (None, [])
    bad_documents: tuple[dict[str, Any], ...] = (
        {},
        {"schema": route_weights_export.SCHEMA},
        {"schema": []},  # wrong-shaped: must fail open, never TypeError
        document(1, "unknown"),
        document(1, []),
    )
    for bad_document in bad_documents:
        with mock.patch(__name__ + "._run_json", side_effect=[[{"sha": old_sha}], bad_document]):
            assert _export_policy_at(earlier) is None, bad_document

    undated = runner_comment(101, earlier)
    undated["body"] = outcomes.RUNNER_MARKER_RE.sub(
        "<!-- runner-reservation:codex:101:v1 "
        '{"provider":"codex","pr_number":101,"reservation_id":"undated"} -->',
        undated["body"],
    )
    with mock.patch(__name__ + "._run_json", return_value=[[undated]]):
        assert _fetch_dispatch_times("policy/fixture", 101, "codex") is None


def _selftest() -> None:
    import shutil
    import tempfile

    tmp = tempfile.mkdtemp(prefix="keepalive-outcomes-selftest-")
    old_db = feedback.DB_PATH
    feedback.DB_PATH = Path(tmp) / "t.db"
    now = int(time.time())
    try:
        old = _iso_days_ago(now, 10)
        young = _iso_days_ago(now, 2)
        assert _work_type([], "chore(deps): update requests", "renovate[bot]") == "renovate"
        assert _work_type(["consumer-sync"], "Mirror template drift", None) == "sync"
        assert _work_type(["infra"], "ci: tighten workflow", None) == "tooling"
        assert _work_type(["documentation"], "docs: refresh guide", None) == "docs"
        assert _work_type(["agent:codex"], "Fix export edge case", "teacher") == "issue"
        label = derive_attribution(["agent:codex"])
        assert label == ("codex", "agent_label"), label
        assert derive_attribution(["agents:tried-claude"]) == ("claude", "tried_label")
        assert derive_attribution([], job_names=["run-cursor"]) == ("cursor", "keepalive_job")
        assert derive_attribution(["agent:codex", "agent:claude"]) == ("none", "unresolved")
        assert derive_attribution([], author="chatgpt-codex-connector") == (
            "codex",
            "author_login",
        )
        assert derive_attribution([], summary="## Automated Status Summary\n**Agent:** Gemini") == (
            "gemini",
            "automated_status_summary",
        )
        assert derive_attribution([], author="stranske-keepalive[bot]") == (
            "none",
            "unresolved",
        )
        # The evidence classes added 2026-09-15, in priority order.
        assert derive_attribution(["agent:claude"], head_ref="codex/x") == ("claude", "agent_label")
        assert derive_attribution([], head_ref="codex/issue-554-guard") == (
            "codex",
            "branch_prefix",
        )
        assert derive_attribution([], head_ref="sync/workflows-delivery") == (
            "none",
            "bot:template-sync",
        )
        assert derive_attribution([], head_ref="fix/x", author="renovate[bot]") == (
            "none",
            "bot:renovate",
        )
        assert derive_attribution(
            [],
            head_ref="fix/x",
            commit_identities=["cursoragent", "co-authored-by: cursor <c@cursor.com>"],
        ) == ("cursor", "commit_identity")
        assert derive_attribution([], commit_identities=["claude", "cursoragent"]) == (
            "none",
            "unresolved",
        )  # two agents' identities on one PR is ambiguity, not a vote
        assert derive_attribution(
            [], head_ref="fix/x", commit_identities=["tim stranske", "stranske", "tim@example.com"]
        ) == ("none", "human")
        assert derive_attribution([], commit_identities=["tim stranske", "closer-lane"]) == (
            "none",
            "unresolved",
        )  # a lane commit beside the owner's is not the owner's own PR
        assert derive_attribution(
            [], head_ref="sync/dev-versions-abc", commit_identities=["agents-workflows-bot[bot]"]
        ) == ("none", "bot:workflows-app")
        assert derive_attribution([], commit_identities=["github-actions[bot]", "cursoragent"]) == (
            "cursor",
            "commit_identity",
        )  # an agent commit beside the bot's is agent work
        feedback.record_run(
            "local-42",
            "o/r#42",
            "implement",
            "vibe",
            mode="full",
            ts=now - 600,
            source="orchestrator_local",
        )
        assert derive_attribution(
            [], head_ref="orchestrator/issue-42", repo="o/r", created_ts=now
        ) == (
            "vibe",
            "local_dispatch_join",
        )
        assert derive_attribution(
            [], head_ref="orchestrator/issue-43", repo="o/r", created_ts=now
        ) == (
            "none",
            "unresolved",
        )
        assert _commit_identities(
            {
                "commits": [
                    {
                        "authors": [{"login": "", "name": "closer-lane", "email": "a@b"}],
                        "messageBody": "x\n\nCo-Authored-By: Claude Opus 5 <n@a>",
                    }
                ]
            }
        ) == ["closer-lane", "a@b", "co-authored-by: claude opus 5 <n@a>"]
        old_notes = {"durability": "abandoned", "notes": "remote keepalive PR closed unmerged"}
        tagged_notes = {
            "durability": "abandoned",
            "notes": "remote keepalive PR closed unmerged; process_ignore=duplicate_or_superseded",
        }
        assert _should_record_outcome(old_notes, tagged_notes)
        assert not _should_record_outcome(tagged_notes, tagged_notes)
        prs = {
            "o/r": [
                {
                    "number": 1,
                    "state": "MERGED",
                    "labels": [{"name": "agent:codex"}],
                    "title": "Fix durable issue",
                    "createdAt": old,
                    "mergedAt": old,
                    "baseRefName": "main",
                    "mergeCommit": {"oid": "aaa"},
                    "reverted": False,
                },
                {
                    "number": 2,
                    "state": "MERGED",
                    "labels": [{"name": "agent:claude"}],
                    "title": "chore(deps): update requests",
                    "author": {"login": "renovate[bot]"},
                    "createdAt": young,
                    "mergedAt": young,
                    "baseRefName": "main",
                    "mergeCommit": {"oid": "bbb"},
                    "reverted": False,
                },
                {
                    "number": 3,
                    "state": "CLOSED",
                    "labels": [{"name": "agent:cursor"}],
                    "title": "Fix abandoned issue",
                    "createdAt": old,
                    "closedAt": old,
                },
                {
                    "number": 4,
                    "state": "MERGED",
                    "labels": [{"name": "agent:vibe"}],
                    "title": "Fix skipped remote",
                    "createdAt": old,
                    "mergedAt": old,
                    "baseRefName": "main",
                    "mergeCommit": {"oid": "ccc"},
                    "reverted": False,
                },
                {
                    "number": 5,
                    "state": "MERGED",
                    "labels": [],
                    "title": "chore(deps): update requests",
                    "author": {"login": "renovate[bot]"},
                    "createdAt": old,
                    "mergedAt": old,
                    "baseRefName": "main",
                    "mergeCommit": {"oid": "ddd"},
                    "reverted": False,
                },
                {
                    "number": 6,
                    "state": "CLOSED",
                    "labels": [{"name": "template-sync"}],
                    "title": "Sync templates",
                    "author": {"login": "github-actions[bot]"},
                    "createdAt": old,
                    "closedAt": old,
                },
                {
                    "number": 7,
                    "state": "OPEN",
                    "labels": [],
                    "title": "Open human PR",
                    "author": {"login": "teacher"},
                    "createdAt": young,
                },
            ]
        }

        feedback.record_run(
            "remote:o/r#4:vibe",
            "o/r#4",
            "implement",
            "vibe",
            mode="remote",
            pr_number=4,
            source="orchestrator_remote",
        )

        res = ingest_keepalive_outcomes(
            ["o/r"],
            _pr_fetch_fn=lambda repo, days: prs.get(repo, []),
            _now=now,
        )
        assert res["prs_seen"] == 4, res
        assert res["runs_recorded"] == 3, res
        assert res["outcomes_recorded"] == 3, res
        assert res["skipped_existing"] == 1, res
        assert res["attribution"]["let_through"] == 4, res
        with feedback._conn() as c:
            rows = {
                rid: (source, assignment, work_type, durability)
                for rid, source, assignment, work_type, durability in c.execute(
                    "SELECT r.run_id, r.source, r.assignment, r.work_type, o.durability "
                    "FROM runs r LEFT JOIN outcomes o ON r.run_id=o.run_id"
                ).fetchall()
            }
            source_cols = [
                row[1]
                for row in c.execute("PRAGMA table_info(runs)").fetchall()
                if row[1] == "source"
            ]
            assignment_cols = [
                row[1]
                for row in c.execute("PRAGMA table_info(runs)").fetchall()
                if row[1] == "assignment"
            ]
            work_type_cols = [
                row[1]
                for row in c.execute("PRAGMA table_info(runs)").fetchall()
                if row[1] == "work_type"
            ]
        assert rows["keepalive:o/r#1:codex"] == ("keepalive", "assigned", "issue", "durable"), rows
        assert rows["keepalive:o/r#2:claude"] == (
            "keepalive",
            "assigned",
            "renovate",
            "pending",
        ), rows
        assert rows["keepalive:o/r#3:cursor"] == (
            "keepalive",
            "assigned",
            "issue",
            "abandoned",
        ), rows
        assert "keepalive:o/r#4:vibe" not in rows, rows
        assert rows["remote:o/r#4:vibe"][:2] == ("orchestrator_remote", "experimental"), rows
        assert len(source_cols) == 1, source_cols
        assert len(assignment_cols) == 1, assignment_cols
        assert len(work_type_cols) == 1, work_type_cols

        res2 = ingest_keepalive_outcomes(
            ["o/r"],
            _pr_fetch_fn=lambda repo, days: prs.get(repo, []),
            _now=now,
        )
        assert res2["runs_recorded"] == 0 and res2["outcomes_recorded"] == 0, res2

        with feedback._conn() as c:
            before = [row[1] for row in c.execute("PRAGMA table_info(runs)").fetchall()].count(
                "source"
            )
            before_assignment = [
                row[1] for row in c.execute("PRAGMA table_info(runs)").fetchall()
            ].count("assignment")
            before_work_type = [
                row[1] for row in c.execute("PRAGMA table_info(runs)").fetchall()
            ].count("work_type")
            feedback._migrate_schema(c)
            after = [row[1] for row in c.execute("PRAGMA table_info(runs)").fetchall()].count(
                "source"
            )
            after_assignment = [
                row[1] for row in c.execute("PRAGMA table_info(runs)").fetchall()
            ].count("assignment")
            after_work_type = [
                row[1] for row in c.execute("PRAGMA table_info(runs)").fetchall()
            ].count("work_type")
        assert before == 1 and after == 1, (before, after)
        assert before_assignment == 1 and after_assignment == 1, (
            before_assignment,
            after_assignment,
        )
        assert before_work_type == 1 and after_work_type == 1, (before_work_type, after_work_type)

        res3 = ingest_keepalive_outcomes(
            ["o/r"],
            _pr_fetch_fn=lambda repo, days: prs.get(repo, []),
            _now=now,
            include_non_agent=True,
            _closure_context_fn=lambda _repo, pr_number: (
                "Closing as duplicate: PR #5 is the canonical opener." if pr_number == 6 else ""
            ),
        )
        assert res3["non_agent_prs_seen"] == 2, res3
        assert res3["non_agent_runs_recorded"] == 2, res3
        assert res3["runs_recorded"] == 2, res3
        assert res3["outcomes_recorded"] == 2, res3
        with feedback._conn() as c:
            non_agent_rows = {
                rid: (agent, source, assignment, work_type, durability, notes)
                for rid, agent, source, assignment, work_type, durability, notes in c.execute(
                    "SELECT r.run_id, r.agent, r.source, r.assignment, r.work_type, "
                    "o.durability, COALESCE(o.notes,'') "
                    "FROM runs r LEFT JOIN outcomes o ON r.run_id=o.run_id "
                    "WHERE r.assignment='none'"
                ).fetchall()
            }
        assert non_agent_rows["keepalive:o/r#5:none"][:5] == (
            "none",
            "keepalive",
            "none",
            "renovate",
            "durable",
        ), non_agent_rows
        assert (
            PROCESS_IGNORE_MARKER not in non_agent_rows["keepalive:o/r#5:none"][5]
        ), non_agent_rows
        assert non_agent_rows["keepalive:o/r#6:none"][:5] == (
            "none",
            "keepalive",
            "none",
            "sync",
            "abandoned",
        ), non_agent_rows
        assert PROCESS_IGNORE_MARKER in non_agent_rows["keepalive:o/r#6:none"][5], non_agent_rows
        assert "keepalive:o/r#7:none" not in non_agent_rows, non_agent_rows

        feedback.record_run(
            "keepalive:o/r#8:none", "o/r#8", "implement", "none", mode="remote", source="keepalive"
        )
        feedback.record_run(
            "keepalive:o/r#9:none", "o/r#9", "implement", "none", mode="remote", source="keepalive"
        )
        evidence = {
            ("o/r", 8): {"labels": [], "job_names": ["run-claude"]},
            ("o/r", 9): {"labels": [], "author": "stranske-keepalive[bot]"},
        }
        preview = backfill_attribution(
            _evidence_fetch_fn=lambda repo, num: evidence.get((repo, num), {})
        )
        # PR #5 (author renovate[bot]) is classified bot:renovate AT INGEST since 2026-09-15, so it is
        # no longer pending: 3 unresolved rows remain (#6 template-sync by github-actions, #8, #9).
        with feedback._conn() as c:
            renovate_row = c.execute(
                "SELECT agent, routing_metadata FROM runs WHERE run_id='keepalive:o/r#5:none'"
            ).fetchone()
        assert renovate_row[0] == "none", renovate_row
        assert json.loads(renovate_row[1])["attribution_source"] == "bot:renovate", renovate_row
        assert preview["before_none"] == 3 and preview["after_none"] == 3, preview
        assert preview["let_through"] == 1 and preview["blocked"] == 2, preview
        applied = backfill_attribution(
            apply=True, _evidence_fetch_fn=lambda repo, num: evidence.get((repo, num), {})
        )
        assert applied["after_none"] == 2 and applied["let_through"] == 1, applied
        with feedback._conn() as c:
            restored = c.execute(
                "SELECT agent, routing_metadata FROM runs WHERE run_id='keepalive:o/r#8:none'"
            ).fetchone()
        assert restored[0] == "claude", restored
        assert json.loads(restored[1])["attribution_source"] == "keepalive_job", restored

        fetch_calls: list[tuple[str, int]] = []

        def counting_fetch(repo, num):
            fetch_calls.append((repo, num))
            return {}

        for idx in range(5):
            feedback.record_run(
                f"keepalive:o/r#{idx}:none",
                f"o/r#{idx}",
                "implement",
                "none",
                mode="remote",
                source="keepalive",
            )
        limited = backfill_attribution(
            backfill_limit=2,
            _evidence_fetch_fn=counting_fetch,
        )
        assert limited["examined"] == 2, limited
        assert limited["remaining"] == limited["before_none"] - limited["examined"], limited
        assert len(fetch_calls) == 2, fetch_calls
        assert fetch_calls[0][0] == "o/r", fetch_calls

        _selftest_dispatch_policy(now)
        print("keepalive_outcomes.py selftest: OK (including dispatch-time export policy joins)")
    finally:
        feedback.DB_PATH = old_db
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Ingest keepalive PR outcomes into feedback.db.")
    parser.add_argument(
        "--repos", nargs="+", help="owner/repo values; defaults to active registry repos"
    )
    parser.add_argument("--lookback-days", type=int, default=30)
    parser.add_argument(
        "--shadow-budget",
        type=int,
        default=None,
        help="disposable exact-head shadow executions this run may make "
        "(default: ORCH_RUNTIME_AC_SHADOW_BUDGET, else 3)",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--include-non-agent",
        action="store_true",
        help="also ingest terminal unlabeled/bot/human PRs as source=keepalive assignment=none",
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument(
        "--backfill-attribution",
        action="store_true",
        help="re-derive source=keepalive agent=none rows; dry-run unless --apply is present",
    )
    parser.add_argument(
        "--backfill-issue-keyed-duplicates",
        action="store_true",
        help="exclude keepalive rows doubled by an opener issue-keyed remote row; "
        "dry-run unless --apply is present",
    )
    parser.add_argument(
        "--backfill-limit",
        type=int,
        default=BACKFILL_LIMIT_DEFAULT,
        help="max unresolved rows to examine per invocation (newest first; default 200)",
    )
    parser.add_argument(
        "--apply", action="store_true", help="allow --backfill-attribution to write"
    )
    parser.add_argument(
        "--undo-replacement-recheck",
        action="store_true",
        help="restore every keepalive row the replacement re-judge changed to the state it "
        "snapshotted first, and run nothing else",
    )
    parser.add_argument(
        "--replacement-recheck",
        action="store_true",
        help="run only the keepalive replacement re-judge (with --dry-run, preview it), no ingest",
    )
    args = parser.parse_args(argv)

    if args.selftest:
        _selftest()
        return 0

    if args.undo_replacement_recheck:
        print(json.dumps(outcomes.undo_keepalive_replacement_recheck(), indent=2))
        return 0

    if args.replacement_recheck:
        recheck = outcomes.recheck_keepalive_replacements(
            dry_run=args.dry_run, throttle=lambda: _gh_throttle("graphql")
        )
        print(json.dumps(recheck, indent=2, sort_keys=True) if args.json else recheck)
        return 0

    if args.backfill_attribution:
        result = backfill_attribution(apply=args.apply, backfill_limit=args.backfill_limit)
        print(json.dumps(result, indent=2, sort_keys=True) if args.json else result)
        return 0

    if args.backfill_issue_keyed_duplicates:
        result = backfill_issue_keyed_remote_duplicate_pairs(apply=args.apply)
        print(json.dumps(result, indent=2, sort_keys=True) if args.json else result)
        return 0

    res: dict[str, Any] = dict(
        ingest_keepalive_outcomes(
            args.repos,
            lookback_days=args.lookback_days,
            dry_run=args.dry_run,
            include_non_agent=args.include_non_agent,
            shadow_budget=args.shadow_budget,
        )
    )
    # The rows written before the keepalive read existed are re-judged once each, after the ingest
    # (`outcomes.recheck_keepalive_replacements`), then it selects nothing.
    res["replacement_recheck"] = outcomes.recheck_keepalive_replacements(
        dry_run=args.dry_run, throttle=lambda: _gh_throttle("graphql")
    )
    if args.json:
        print(json.dumps(res, indent=2, sort_keys=True))
    else:
        print(res)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
