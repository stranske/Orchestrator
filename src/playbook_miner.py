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
    python3 src/playbook_miner.py remine --status         # the re-mine's due condition (no read)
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
# One search window when listing a repo's PRs (search returns at most 1,000); also the cache key's step.
FETCH_WINDOW_DAYS = 10
CANDIDATE_TTL_DAYS = 60
# Automatic prompt admission (no human approval) is restricted to machine-templated check sources.
# Free-text sources ("review", "closer") embed raw prose (`seed_text[:600]`) that a regex blocklist
# cannot safely sanitize against prompt injection, so they stay candidates only.
ADMISSIBLE_SOURCES = frozenset({"autofix", "ci"})


def _is_admissible_source(source: Any) -> bool:
    return isinstance(source, str) and source in ADMISSIBLE_SOURCES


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
        "admissible_30d": sum(
            bool(c.get("admissible_30d")) and _is_admissible_source(c.get("source"))
            for c in counted
        ),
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
    """The counted, unexpired machine-templated rules for the target's repo, or None."""
    repo = str(context.get("target") or "").split("#", 1)[0]
    if not repo:
        return None
    current = int(time.time()) if now is None else now
    rules = [
        c
        for c in load_candidates(path)
        if c.get("repo") == repo
        and c.get("counted_for_gate0")
        and _is_admissible_source(c.get("source"))
        and int(c.get("expires_at") or 0) > current
        and _screen(" ".join(str(c.get("candidate_text") or "").split())) is None
    ]
    if not rules:
        return None
    rules.sort(key=lambda c: (-int(c.get("prs") or 0), str(c.get("signature"))))
    lines = [f"{MINED_HEADER}{repo}) - failures agents here have repeatedly caused:"]
    lines += [f"- {' '.join(str(c['candidate_text']).split())}" for c in rules[:MINED_MAX_RULES]]
    return "\n".join(lines)


# ---- the admission gate (2026-12-12): mined rules into live dispatch, no human step ------------
# PBM-1 PASSED (35 of 48 replayed pairs format-clean with the mined rules against 17 of 48 without,
# sign test p < .0001; CHECKPOINT-restart-playbook.md), and the pre-registered next step on a PASS is
# automatic admission. A candidate is ADMITTED while all of these hold, evaluated at READ time as a
# pure function of the candidate file and the clock, so there is no writer job and no second store:
#   1. it is a counted Gate 0 signature (convention class, >= MIN_PRS agent PRs over >= MIN_SPAN_DAYS);
#   2. its source is a machine-templated check (ADMISSIBLE_SOURCES: autofix or ci), never free-text
#      review or closer prose;
#   3. the 30-day rule: >= MIN_PRS distinct agent PRs in the ADMISSION_WINDOW_DAYS before it was mined;
#   4. it has not expired (expires_at = last recurrence + CANDIDATE_TTL_DAYS);
#   5. its text passes the compiler's prompt-injection and secret screens;
#   6. it is not tombstoned (TOMBSTONES_PATH), and the kill switch is not set.
# Everything else stays a candidate (CLAUDE.md §2). The registry (repo_knowledge.json) is never
# written: repo_knowledge.context_for renders the admitted rules beside the registry's own, and
# dispatcher records the rule ids it carried on the run (routing_metadata.repo_playbook.mined).
#
# Production measure PBM-P1 (pre-registered 2026-12-12T23:07Z, CHECKPOINT-playbook-admission.md):
# a deterministic per-target hold arm (MINED_HOLDBACK) omits the mined section while the registry's
# static playbook stays, and production_read() compares first pushes on the two arms.
MINED_RULES_ENV = "ORCH_PLAYBOOK_MINED_RULES"  # "0": no mined rule reaches any prompt
ADMIT_FROM = os.environ.get("PLAYBOOK_MINER_ADMIT_FROM", "")
TOMBSTONES_PATH = OUT_DIR / "tombstones.json"
MINED_SECTION = "Mined rules"
MINED_HOLDBACK = 0.2
_ARM_SALT = "repo-playbook-mined|prod|"
_CANDIDATE_CACHE: dict[str, tuple[float, list[dict]]] = {}


def _admit_path(path: Path | None = None) -> Path:
    return path or (Path(ADMIT_FROM) if ADMIT_FROM else CANDIDATES_PATH)


def _write_target(path: Path | None = None) -> Path:
    """Where a re-mine publishes candidates; admission reads stay on `_admit_path()`."""
    return path or CANDIDATES_PATH


def _cached_candidates(path: Path) -> list[dict]:
    """The candidate file, re-read only when it changes (context_for runs on every dispatch)."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return []
    hit = _CANDIDATE_CACHE.get(str(path))
    if hit and hit[0] == mtime:
        return hit[1]
    rows = load_candidates(path)
    _CANDIDATE_CACHE[str(path)] = (mtime, rows)
    return rows


def load_tombstones(path: Path | None = None) -> dict[str, dict]:
    try:
        data = json.loads((path or TOMBSTONES_PATH).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def tombstone(
    rule_id: str, reason: str, *, path: Path | None = None, now: int | None = None
) -> dict:
    """Withdraw one admitted rule from every prompt (the per-rule rollback). Undo: delete its entry."""
    target = path or TOMBSTONES_PATH
    stones = load_tombstones(target)
    stones[rule_id] = {"reason": reason, "ts": int(time.time()) if now is None else now}
    _write_atomic(target, stones)
    return stones[rule_id]


def _screen(text: str) -> str | None:
    try:
        import capability_compiler as cc
    except Exception as exc:  # noqa: BLE001 - an unavailable screen admits nothing (fail closed)
        return f"text screen unavailable ({type(exc).__name__})"
    if cc.PLAYBOOK_PROMPT_INJECTION.search(text) or cc.SECRET_RE.search(text):
        return "text fails the prompt-injection or secret screen"
    return None


def admission_refusal(candidate: dict, now: int) -> str | None:
    """Why this candidate is not admitted at `now`, or None when it is."""
    if not candidate.get("counted_for_gate0"):
        return "not a counted convention-class signature"
    if not _is_admissible_source(candidate.get("source")):
        return "source not eligible for automatic admission"
    if not candidate.get("admissible_30d"):
        return f"fewer than {MIN_PRS} agent PRs in the {ADMISSION_WINDOW_DAYS} days before mining"
    if int(candidate.get("expires_at") or 0) <= now:
        return "expired"
    text = " ".join(str(candidate.get("candidate_text") or "").split())
    if not 20 <= len(text) <= 600:
        return "rule text empty or unbounded"
    return _screen(text)


def admitted_rules(
    repo: str,
    *,
    now: int | None = None,
    path: Path | None = None,
    tombstones: Path | None = None,
) -> list[dict]:
    """The admitted rules for `repo`, most-recurring first, at most MINED_MAX_RULES."""
    if os.environ.get(MINED_RULES_ENV, "").strip() == "0" or not repo or _retired_on_evidence():
        return []
    current = int(time.time()) if now is None else now
    stones = load_tombstones(tombstones)
    rules = [
        c
        for c in _cached_candidates(_admit_path(path))
        if c.get("repo") == repo
        and c.get("rule_id") not in stones
        and admission_refusal(c, current) is None
    ]
    rules.sort(key=lambda c: (-int(c.get("prs") or 0), str(c.get("signature"))))
    return rules[:MINED_MAX_RULES]


def production_arm(target: str, *, state_path: Path | None = None) -> str:
    """PBM-P1's arm for a target: deterministic, so every attempt on one target lands alike.
    Once a verdict is stored, holdback stops and every target gets 'invoke'."""
    if _stored_verdict(state_path) is not None:
        return "invoke"
    digest = hashlib.sha256(f"{_ARM_SALT}{target}".encode()).hexdigest()
    return "hold" if int(digest[:8], 16) / 0xFFFFFFFF < MINED_HOLDBACK else "invoke"


def mined_section(repo: str, *, now: int | None = None) -> list[str]:
    """The lines repo_knowledge.context_for adds for the admitted rules ([] where none)."""
    rules = admitted_rules(repo, now=now)
    if not rules:
        return []
    lines = [f"- {MINED_SECTION} (recurring failures on agent PRs in this repo; machine-admitted):"]
    lines += [f"  - {' '.join(str(c['candidate_text']).split())}" for c in rules]
    return lines


def dispatch_record(target: str, *, now: int | None = None) -> dict | None:
    """What the run records: the arm and the admitted rule ids for the target's repo (both arms),
    or None where the repo has no admitted rule (no arm is drawn there)."""
    repo = str(target or "").split("#", 1)[0].split(" ", 1)[0]
    try:
        rules = admitted_rules(repo, now=now)
    except Exception:  # noqa: BLE001 - a record failure never stops a dispatch
        return None
    if not rules:
        return None
    return {"arm": production_arm(target), "rules": [c["rule_id"] for c in rules]}


# ---- PBM-P1: the production read (pre-registered 2026-12-12T23:07Z) -------------------------------
# Unit: a target; its FIRST local run at or after the epoch whose record carries mined rule ids,
# was not the lane hook's whole-playbook hold, and pushed. Outcome: that run's earliest pushed sha is
# format/lint clean (>= 1 convention-class check concluded on it, none FAILURE, and no bot autofix
# commit after it on its PR); dirty on a convention FAILURE or an autofix commit; unscored otherwise.
# Read: criterion-triggered at HOLD_N judged hold and INVOKE_N judged invoke; one-sided exact Fisher
# on the first N of each arm in first-push order; frozen at its first decision. A date only stops it.
PBM_P1: dict[str, Any] = {
    "alpha": 0.05,
    "invoke_n": 160,
    "hold_n": 40,
    "ceiling_n": 20,
    "ceiling_clean": 18,
    "effect": 0.20,
    "power": "0.87 at clean base 0.70, 0.80 at 0.65",
    "stop": "2027-06-30",
    "epoch": 1797120000,  # 2026-12-13T00:00Z: runs before it carry no mined record anyway
}
JUDGE_AFTER_S = 6 * 3600
PRODUCTION_READ_CADENCE_S = DAY
PRODUCTION_READ_MAX_NEW = 40
PUSH_OUTCOMES_PATH = OUT_DIR / "pbm-p1-pushes.json"
READ_STATE_PATH = OUT_DIR / "pbm-p1-read.json"
LOCAL_MODES = ("local", "full", "composer")


def _load_read_state(path: Path | None = None) -> dict:
    try:
        state = json.loads((path or READ_STATE_PATH).read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _verdict_from_state(state: dict) -> dict | None:
    frozen = state.get("frozen")
    return frozen if isinstance(frozen, dict) and frozen.get("verdict") else None


def _stored_verdict(path: Path | None = None) -> dict | None:
    """The frozen PBM-P1 verdict on disk, or None when no verdict is stored."""
    return _verdict_from_state(_load_read_state(path))


def _retired_on_evidence(path: Path | None = None) -> bool:
    """A frozen PBM-P1 read with no uplift withdraws every mined rule (retire on evidence)."""
    frozen = _stored_verdict(path) or {}
    return frozen.get("verdict") in ("PASS", "NOT MET") and float(frozen.get("uplift", 1)) <= 0


def _empty_production_tally() -> dict[str, dict[str, int]]:
    return {
        s: {"assigned": 0, "judged": 0, "clean": 0, "maturing": 0, "unscored": 0}
        for s in ("invoke", "hold")
    }


def _targets_still_to_judge(tally: dict) -> int:
    """Targets assigned to either arm that are neither judged nor permanently unscored."""
    total = 0
    for side in ("invoke", "hold"):
        x = tally.get(side) if isinstance(tally, dict) else None
        if isinstance(x, dict):
            total += max(
                0,
                int(x.get("assigned") or 0)
                - int(x.get("judged") or 0)
                - int(x.get("unscored") or 0),
            )
    return total


def _reading_from_state(
    state: dict, *, current: int, path: Path | None = None, stored: bool = True
) -> dict:
    raw_last = state.get("last_read")
    last = raw_last if isinstance(raw_last, dict) else {}
    stored_tally = last.get("tally")
    tally = (
        stored_tally
        if isinstance(stored_tally, dict) and {"invoke", "hold"} <= set(stored_tally)
        else _empty_production_tally()
    )
    frozen = state.get("frozen")
    if not (isinstance(frozen, dict) and frozen.get("verdict")):
        frozen = None
    return {
        "bar": PBM_P1,
        "tally": tally,
        "frozen": frozen,
        "units": int(last.get("units") or 0),
        "errors": int(last.get("errors") or 0),
        "unjudged": _targets_still_to_judge(tally),
        "stored": stored,
        "admission": admission_summary(now=current, path=path),
    }


def stored_production_read(
    *,
    now: int | None = None,
    state_path: Path | None = None,
    path: Path | None = None,
) -> dict:
    """Read the last stored PBM-P1 reading from disk without touching GitHub or the Brain."""
    current = int(time.time()) if now is None else now
    state = _load_read_state(state_path)
    has_reading = bool(
        (isinstance(state.get("frozen"), dict) and state["frozen"].get("verdict"))
        or isinstance(state.get("last_read"), dict)
    )
    return _reading_from_state(state, current=current, path=path, stored=has_reading)


def stored_production_read_line(
    *,
    now: int | None = None,
    state_path: Path | None = None,
    path: Path | None = None,
) -> str:
    """Weekly-page line for PBM-P1 from the stored reading alone (no GitHub requests)."""
    return format_production_read(stored_production_read(now=now, state_path=state_path, path=path))


def production_units(con: Any, *, epoch: int, now: int) -> list[dict]:
    """One unit per target: its first eligible pushed run (see above), in first-push order."""
    units: dict[str, dict] = {}
    rows = con.execute(
        "SELECT r.run_id, r.target, r.ts, r.routing_metadata, p.branches_json FROM runs r "
        "JOIN run_pushes p ON p.run_id = r.run_id WHERE r.source = 'orchestrator_local' "
        f"AND r.mode IN ({','.join('?' * len(LOCAL_MODES))}) AND r.ts BETWEEN ? AND ? "
        "ORDER BY r.ts",
        (*LOCAL_MODES, epoch, now),
    )
    for run_id, target, _ts_run, raw_meta, raw_branches in rows:
        if not target or target in units:
            continue
        try:
            record = (json.loads(raw_meta) if raw_meta else {}).get("repo_playbook") or {}
            pushes = json.loads(raw_branches) if raw_branches else []
        except (ValueError, AttributeError):
            continue
        mined = record.get("mined") if isinstance(record, dict) else None
        if not isinstance(mined, dict) or not mined.get("rules") or record.get("held"):
            continue
        pushes = [p for p in pushes if isinstance(p, dict) and p.get("sha") and p.get("pushed_ts")]
        if not pushes:
            continue
        first = min(pushes, key=lambda p: int(p["pushed_ts"]))
        units[target] = {
            "target": target,
            "repo": str(target).split("#", 1)[0],
            "run_id": run_id,
            "arm": mined.get("arm"),
            "rules": list(mined.get("rules") or []),
            "sha": str(first["sha"]),
            "branch": str(first.get("branch") or ""),
            "pushed_ts": int(first["pushed_ts"]),
        }
    return sorted(units.values(), key=lambda u: u["pushed_ts"])


def _gh_rest(path: str, runner=subprocess.run) -> Any:
    res = runner(["gh", "api", path], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"gh api {path} failed: {(res.stderr or res.stdout or '')[:200]}")
    return json.loads(res.stdout or "null")


def score_push(repo: str, sha: str, *, runner=subprocess.run) -> dict | None:
    """{"clean": bool, ...} once final, None while a convention check is still running. REST only:
    PBM-P1 must not draw on the shared GraphQL budget."""
    runs = (_gh_rest(f"repos/{repo}/commits/{sha}/check-runs?per_page=100", runner) or {}).get(
        "check_runs"
    ) or []
    conv = [r for r in runs if job_class(str(r.get("name") or "")) == "convention"]
    autofix = False
    pulls = _gh_rest(f"repos/{repo}/commits/{sha}/pulls", runner) or []
    pr = pulls[0].get("number") if pulls and isinstance(pulls[0], dict) else None
    if pr:
        commits = _gh_rest(f"repos/{repo}/pulls/{pr}/commits?per_page=100", runner) or []
        shas = [str(c.get("sha") or "") for c in commits]
        after = commits[shas.index(sha) + 1 :] if sha in shas else []
        for c in after:
            login = str((c.get("author") or {}).get("login") or "")
            headline = str((c.get("commit") or {}).get("message") or "").split("\n", 1)[0]
            if (
                login.endswith(BOT_SUFFIX)
                and AUTOFIX_HEADLINE.search(headline)
                and "bootstrap" not in headline.lower()
            ):
                autofix = True
                break
    failed = sorted({str(r["name"]) for r in conv if r.get("conclusion") == "failure"})
    pending = any(r.get("status") != "completed" for r in conv)
    if autofix or failed:
        clean: bool | None = False
    elif pending:
        return None
    elif conv:
        clean = True
    else:
        clean = None  # no convention check ran on this sha and nothing repaired it: unscored
    return {"clean": clean, "failed": failed, "autofix": autofix, "pr": pr, "checks": len(conv)}


def production_read(
    *,
    now: int | None = None,
    con: Any = None,
    runner=subprocess.run,
    outcomes_path: Path | None = None,
    state_path: Path | None = None,
    max_new: int | None = None,
) -> dict:
    """PBM-P1's reading. Returns a stored verdict before reading; otherwise scores hold first for
    the ceiling check, then invoke, up to `max_new` uncached GitHub reads, and applies the bar."""
    import sqlite3

    current = int(time.time()) if now is None else now
    bar = PBM_P1
    state_file = state_path or READ_STATE_PATH
    state = _load_read_state(state_file)
    frozen = _verdict_from_state(state)
    if isinstance(frozen, dict):
        return _reading_from_state(state, current=current, stored=True)

    own = con is None
    if own:
        con = sqlite3.connect(f"file:{feedback.DB_PATH}?mode=ro", uri=True)
    try:
        units = production_units(con, epoch=int(bar["epoch"]), now=current)
    finally:
        if own:
            con.close()
    cache_path = outcomes_path or PUSH_OUTCOMES_PATH
    try:
        cache = json.loads(cache_path.read_text())
    except (OSError, ValueError):
        cache = {}
    tally = _empty_production_tally()
    ordered: dict[str, list[bool]] = {"invoke": [], "hold": []}
    hold_units = [u for u in units if u.get("arm") == "hold"]
    invoke_units = [u for u in units if u.get("arm") == "invoke"]
    tally["hold"]["assigned"] = len(hold_units)
    tally["invoke"]["assigned"] = len(invoke_units)
    errors = 0
    new_reads = 0

    def _judge(side: str, unit: dict) -> bool | None:
        """True: judged. False: can never be scored. None: not readable yet."""
        nonlocal errors, new_reads
        key = f"{unit['repo']}@{unit['sha']}"
        got = cache.get(key)
        if got is None:
            if current - unit["pushed_ts"] < JUDGE_AFTER_S:
                tally[side]["maturing"] += 1
                return None
            if max_new is not None and new_reads >= max_new:
                return None
            new_reads += 1
            try:
                got = score_push(unit["repo"], unit["sha"], runner=runner)
            except Exception:  # noqa: BLE001 - unreadable now, retried next read
                errors += 1
                tally[side]["maturing"] += 1
                return None
            if got is None:
                tally[side]["maturing"] += 1
                return None
            cache[key] = got
        if got.get("clean") is None:
            tally[side]["unscored"] += 1
            return False
        tally[side]["judged"] += 1
        tally[side]["clean"] += int(bool(got["clean"]))
        ordered[side].append(bool(got["clean"]))
        return True

    ceiling_n = int(bar.get("ceiling_n", 20))
    ceiling_clean = int(bar.get("ceiling_clean", 18))
    ceiling_checked = False

    def _hold_prefix_cleans() -> list[bool] | None:
        """The first ceiling_n control targets in push order that can be scored.

        One still waiting for its result stops the count. One whose stored result says it can never be
        scored is passed over: counting it would hold back every verdict until the stop date.
        """
        flags: list[bool] = []
        for unit in hold_units:
            got = cache.get(f"{unit['repo']}@{unit['sha']}")
            if got is None:
                return None
            if got.get("clean") is None:
                continue
            flags.append(bool(got["clean"]))
            if len(flags) == ceiling_n:
                return flags
        return None

    for unit in hold_units:
        _judge("hold", unit)
        if not ceiling_checked and not isinstance(frozen, dict):
            prefix = _hold_prefix_cleans()
            if prefix is not None:
                ceiling_checked = True
                hold_clean = sum(prefix)
                if hold_clean >= ceiling_clean:
                    frozen = {
                        "verdict": "cannot decide",
                        "reason": "ceiling",
                        "invoke": [None, 0],
                        "hold": [hold_clean, ceiling_n],
                        "decided_at": current,
                    }
                    break
    if not isinstance(frozen, dict):
        for unit in invoke_units:
            _judge("invoke", unit)
    _write_atomic(cache_path, cache)
    n_inv, n_hold = int(bar["invoke_n"]), int(bar["hold_n"])
    if not isinstance(frozen, dict):
        stop = datetime.strptime(str(bar["stop"]), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        if ceiling_checked and len(ordered["invoke"]) >= n_inv and len(ordered["hold"]) >= n_hold:
            import lane_hooks

            a, c = sum(ordered["invoke"][:n_inv]), sum(ordered["hold"][:n_hold])
            p = lane_hooks.fisher_one_sided(a, n_inv, c, n_hold)
            frozen = {
                "verdict": "PASS" if p < float(bar["alpha"]) else "NOT MET",
                "invoke": [a, n_inv],
                "hold": [c, n_hold],
                "uplift": a / n_inv - c / n_hold,
                "p": p,
                "decided_at": current,
            }
        elif current > stop.timestamp():
            frozen = {
                "verdict": "never_arrived",
                "invoke": [None, len(ordered["invoke"])],
                "hold": [None, len(ordered["hold"])],
                "decided_at": current,
            }
    unjudged = _targets_still_to_judge(tally)
    if isinstance(frozen, dict):
        state["frozen"] = frozen
    state["last_read"] = {
        "at": current,
        "tally": tally,
        "units": len(units),
        "errors": errors,
        "unjudged": unjudged,
    }
    _write_atomic(state_file, state)
    return {
        "bar": bar,
        "tally": tally,
        "frozen": frozen,
        "units": len(units),
        "errors": errors,
        "unjudged": unjudged,
        "stored": True,
        "admission": admission_summary(now=current),
    }


def daily_production_read(
    *,
    now: int | None = None,
    fetch: bool = True,
    con: Any = None,
    runner=subprocess.run,
    outcomes_path: Path | None = None,
    state_path: Path | None = None,
    max_new: int = PRODUCTION_READ_MAX_NEW,
) -> dict | None:
    """Take PBM-P1's reading at most once a day from the hourly `playbook-remine` step: control side
    first, at most `max_new` new targets per run, none while GitHub reads are put off, and stops on
    its own once a verdict is stored."""
    import sqlite3

    if not fetch:
        return None
    current = int(time.time()) if now is None else now
    state_file = state_path or READ_STATE_PATH
    state = _load_read_state(state_file)
    if _verdict_from_state(state) is not None:
        return None
    last_read = state.get("last_read")
    if isinstance(last_read, dict) and last_read.get("at") is not None:
        if current - int(last_read["at"]) < PRODUCTION_READ_CADENCE_S:
            return None
    if con is None:
        if not Path(feedback.DB_PATH).exists():
            return None
        try:
            return production_read(
                now=current,
                con=None,
                runner=runner,
                outcomes_path=outcomes_path,
                state_path=state_file,
                max_new=max_new,
            )
        except sqlite3.OperationalError:
            return None
    return production_read(
        now=current,
        con=con,
        runner=runner,
        outcomes_path=outcomes_path,
        state_path=state_file,
        max_new=max_new,
    )


def admission_summary(*, now: int | None = None, path: Path | None = None) -> dict:
    """How many rules are admitted now and when the first one lapses. The rules stay admitted only
    while the miner re-runs (expires_at = last recurrence + CANDIDATE_TTL_DAYS), so the read line
    carries this: a set draining to zero with no re-mine must show, not go quiet."""
    current = int(time.time()) if now is None else now
    report = admission_report(now=current, path=path)
    ids = {i for v in report["admitted"].values() for i in v}
    expiries = [
        int(c.get("expires_at") or 0)
        for c in load_candidates(_admit_path(path))
        if c.get("rule_id") in ids
    ]
    return {
        "rules": report["admitted_count"],
        "repos": len(report["admitted"]),
        "first_expiry": min(expiries) if expiries else None,
        "kill_switch": report["kill_switch"],
        "retired_on_evidence": report["retired_on_evidence"],
    }


def format_production_read(reading: dict) -> str:
    bar, t, frozen = reading["bar"], reading["tally"], reading.get("frozen")

    def arm(side: str) -> str:
        x = t[side]
        rate = f" ({x['clean'] / x['judged']:.0%} clean)" if x["judged"] else ""
        return (
            f"{side} {x['clean']}/{x['judged']} judged clean{rate}, {x['maturing']} maturing, "
            f"{x['unscored']} unscored, {x['assigned']} assigned"
        )

    adm = reading.get("admission") or {}
    first = adm.get("first_expiry")
    admitted = (
        f"admitted {adm.get('rules', 0)} rules in {adm.get('repos', 0)} repos"
        + (
            f", first lapses {datetime.fromtimestamp(first, timezone.utc):%Y-%m-%d} unless re-mined"
            if first
            else ""
        )
        + ("; KILL SWITCH SET" if adm.get("kill_switch") else "")
    )
    head = (
        f"PBM-P1 mined repo-playbook rules ({admitted}), first push format/lint clean: "
        f"{arm('invoke')}; "
        f"{arm('hold')}; bar: one-sided exact Fisher p < {bar['alpha']} at {bar['invoke_n']} invoke "
        f"and {bar['hold_n']} hold judged (power {bar['power']} for +{round(bar['effect'] * 100)} "
        f"pts), stop {bar['stop']}: "
    )
    if not frozen:
        short = (
            f"short ({t['invoke']['judged']} of {bar['invoke_n']} and {t['hold']['judged']} of "
            f"{bar['hold_n']} judged)"
        )
        if reading.get("stored") is False:
            return head + f"{short}; no stored reading yet"
        remaining = _targets_still_to_judge(t)
        word = "target" if remaining == 1 else "targets"
        return (
            head
            + f"{short}; {remaining} {word} still to be judged"
            + (f"; {reading['errors']} unreadable this read" if reading.get("errors") else "")
        )
    if frozen["verdict"] == "never_arrived":
        return head + (
            f"condition never arrived: {frozen['invoke'][1]} of {bar['invoke_n']} and "
            f"{frozen['hold'][1]} of {bar['hold_n']}"
        )
    if frozen["verdict"] == "cannot decide":
        clean, total = frozen["hold"]
        return head + (
            f"cannot decide (ceiling: {clean}/{total} hold judged clean); "
            "mined rules kept; a replacement measure is owed"
        )
    tail = (
        f"uplift {frozen['uplift'] * 100:+.0f} pts, p {frozen['p']:.3f} (frozen at "
        f"{frozen['invoke'][1]} and {frozen['hold'][1]} judged): {frozen['verdict']}"
    )
    if frozen["uplift"] <= 0:
        tail += (
            "; mined rules withdrawn (retired on evidence; undo: delete the read state's frozen)"
        )
    return head + tail


def admission_report(*, now: int | None = None, path: Path | None = None) -> dict:
    current = int(time.time()) if now is None else now
    stones = load_tombstones()
    admitted: dict[str, list[str]] = defaultdict(list)
    refused: dict[str, int] = defaultdict(int)
    for c in load_candidates(_admit_path(path)):
        if not c.get("counted_for_gate0"):
            continue
        why = "tombstoned" if c.get("rule_id") in stones else admission_refusal(c, current)
        if why:
            refused[why] += 1
        else:
            admitted[str(c["repo"])].append(str(c["rule_id"]))
    return {
        "now": current,
        "kill_switch": os.environ.get(MINED_RULES_ENV, "").strip() == "0",
        "retired_on_evidence": _retired_on_evidence(),
        "source": str(_admit_path(path)),
        "admitted": {r: ids[:MINED_MAX_RULES] for r, ids in sorted(admitted.items())},
        "admitted_count": sum(min(len(v), MINED_MAX_RULES) for v in admitted.values()),
        "refused_counted": dict(sorted(refused.items())),
    }


# ---- GitHub fetch ------------------------------------------------------------------------------

# The fields one PR contributes; the heavy page carries them for 5 PRs at once, the light path for one.
PR_FIELDS = """number createdAt headRefName
 labels(first:20){nodes{name}}
 commits(first:100){nodes{commit{id oid committedDate messageHeadline author{name user{login}}
  statusCheckRollup{contexts(first:CONTEXT_PAGE){totalCount pageInfo{hasNextPage endCursor}
   nodes{... on CheckRun{name conclusion}}}}}}}
 reviews(states:CHANGES_REQUESTED,first:20){nodes{body submittedAt author{login}}}
 reviewThreads(first:40){nodes{comments(first:1){nodes{body createdAt author{login}}}}}"""

PR_QUERY = (
    "query($q:String!,$after:String){rateLimit{cost remaining resetAt}\n"
    " search(query:$q,type:ISSUE,first:5,after:$after){\n"
    " pageInfo{hasNextPage endCursor} nodes{... on PullRequest{"
    + PR_FIELDS.replace("CONTEXT_PAGE", "60")
    + "}}}}"
)

# The light path (2026-12-12): Workflows, Orchestrator, Ready and trip-planner answered every heavy
# page with HTTP 504 (5 PRs x 100 commits x 60 checks is too much work for one request on repos with
# long PRs). It lists a window's PRs with only the fields is_agent_pr reads, 25 to a page, then
# fetches the full fields for each AGENT PR alone (non-agent PRs are never mined). Same output shape
# for every agent PR, so mine() is unchanged; non-agent PRs keep the list fields only. A Workflows
# commit carries 76-130 check contexts (measured 2026-12-12), so the detail query reads 100 per page:
# at 60 nearly every commit needed a continuation request, one GraphQL call per commit.
LIST_QUERY = """
query($q:String!,$after:String){rateLimit{cost remaining resetAt}
 search(query:$q,type:ISSUE,first:25,after:$after){
 pageInfo{hasNextPage endCursor} nodes{... on PullRequest{number createdAt headRefName
 labels(first:20){nodes{name}}}}}}
"""

# Commits come 20 to a request here: Workflows#3712 (95 commits x ~100 contexts, 419 reviews) timed out
# as one request (HTTP 504, 2026-12-12). Pages continue to the heavy path's 100 commits, no further.
DETAIL_COMMIT_PAGE = 20
DETAIL_COMMIT_LIMIT = 100
_COMMIT_NODE = (
    "nodes{commit{id oid committedDate messageHeadline author{name user{login}}\n"
    "  statusCheckRollup{contexts(first:100){totalCount pageInfo{hasNextPage endCursor}\n"
    "   nodes{... on CheckRun{name conclusion}}}}}}"
)
_DETAIL_FIELDS = PR_FIELDS.replace("CONTEXT_PAGE", "100").replace(
    "commits(first:100){nodes{commit{id oid committedDate messageHeadline author{name user{login}}\n"
    "  statusCheckRollup{contexts(first:100){totalCount pageInfo{hasNextPage endCursor}\n"
    "   nodes{... on CheckRun{name conclusion}}}}}}}",
    f"commits(first:{DETAIL_COMMIT_PAGE}){{pageInfo{{hasNextPage endCursor}} " + _COMMIT_NODE + "}",
)
DETAIL_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){rateLimit{cost remaining resetAt}\n"
    " repository(owner:$owner,name:$name){pullRequest(number:$number){" + _DETAIL_FIELDS + "}}}"
)
COMMITS_PAGE_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!,$after:String!)"
    "{rateLimit{cost remaining resetAt}\n repository(owner:$owner,name:$name){"
    f"pullRequest(number:$number){{commits(first:{DETAIL_COMMIT_PAGE},after:$after)"
    "{pageInfo{hasNextPage endCursor} " + _COMMIT_NODE + "}}}}"
)
HEAVY_PAGE_FAILURE = "HTTP 504"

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
# A wall-clock bound on ONE run (monotonic), set by run(wall_s=...): the tick's re-mine step reads
# in slices so no tick command passes the watchdog's 90 minutes; the cache resumes the next slice.
_WALL_DEADLINE: float | None = None
_WALL_STOP_MSG = "wall-time slice used up; the next slice resumes from the cache"


class BudgetStop(RuntimeError):
    """The shared GraphQL budget reached BUDGET_FLOOR; the rest of the read waits for its reset."""


class NotCached(RuntimeError):
    """Offline mining met a window the cache does not hold."""


def reset_fleet_fetch_state(*, clear_wall: bool = True) -> None:
    """Tests and each live run start from a clean shared budget (offline runs do not call this)."""
    global _SHARED_BUDGET, _FLEET_STOP_MSG, _WALL_DEADLINE
    with _GRAPHQL_LOCK:
        _SHARED_BUDGET = None
        _FLEET_STOP_MSG = None
        if clear_wall:
            _WALL_DEADLINE = None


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
    *,
    deadline: float | None = None,
) -> dict:
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is not None:
            args += ["-F", f"{key}={value}"]
    for attempt in range(RETRIES):
        kw: dict[str, Any] = {"capture_output": True, "text": True, "check": False}
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise BudgetStop(_WALL_STOP_MSG)
            kw["timeout"] = remaining
        try:
            res = runner(args, **kw)
        except subprocess.TimeoutExpired as exc:
            if deadline is not None:
                raise BudgetStop(_WALL_STOP_MSG) from exc
            raise
        if res.returncode == 0:
            data = json.loads(res.stdout)
            if not data.get("errors"):
                return data["data"]
        if attempt + 1 < RETRIES:
            # GitHub's secondary rate limit asks for minutes, not seconds; a 504 is a heavy page.
            limited = "secondary rate limit" in (res.stderr or res.stdout or "")
            delay = min(300, (60 if limited else 10) * (attempt + 1))
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or delay >= remaining:
                    raise BudgetStop(_WALL_STOP_MSG)
            sleep(delay)
    raise RuntimeError(f"gh graphql failed: {(res.stderr or res.stdout or '')[:300]}")


def _budgeted_graphql(query: str, variables: dict, runner, sleep: Callable[[float], Any]) -> dict:
    # Admission, the request, and the new balance are one operation across workers.
    global _FLEET_STOP_MSG
    with _GRAPHQL_LOCK:
        if (
            _WALL_DEADLINE is not None
            and time.monotonic() >= _WALL_DEADLINE
            and not _FLEET_STOP_MSG
        ):
            _FLEET_STOP_MSG = _WALL_STOP_MSG
        if _FLEET_STOP_MSG:
            raise BudgetStop(_FLEET_STOP_MSG)
        try:
            if _SHARED_BUDGET is None:
                budget_data = _gh_graphql(
                    RATE_LIMIT_QUERY, {}, runner, sleep, deadline=_WALL_DEADLINE
                )
                _apply_shared_budget(budget_data.get("rateLimit") or {})
                if _FLEET_STOP_MSG:
                    raise BudgetStop(_FLEET_STOP_MSG)
            data = _gh_graphql(query, variables, runner, sleep, deadline=_WALL_DEADLINE)
        except BudgetStop as exc:
            if not _FLEET_STOP_MSG:
                _FLEET_STOP_MSG = str(exc)
            raise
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


def _heavy_window(query: str, runner, sleep: Callable[[float], Any]) -> list[dict]:
    window: list[dict] = []
    after = None
    while True:
        data = _budgeted_graphql(PR_QUERY, {"q": query, "after": after}, runner, sleep)
        page = data["search"]
        for pr in filter(None, page["nodes"]):
            for commit in _commits(pr):
                _complete_check_contexts(commit, runner, sleep)
            window.append(pr)
        if not page["pageInfo"]["hasNextPage"]:
            return window
        after = page["pageInfo"]["endCursor"]


def _complete_commits(
    pr: dict, owner: str, name: str, runner, sleep: Callable[[float], Any]
) -> None:
    """Page the detail query's commits up to DETAIL_COMMIT_LIMIT, the heavy path's own reach."""
    commits = pr.get("commits") or {}
    nodes = list(commits.get("nodes") or [])
    info = commits.get("pageInfo") or {}
    while info.get("hasNextPage") and len(nodes) < DETAIL_COMMIT_LIMIT:
        cursor = info.get("endCursor")
        if not isinstance(cursor, str) or not cursor:
            raise RuntimeError(f"{owner}/{name}#{pr.get('number')}: invalid commit cursor")
        data = _budgeted_graphql(
            COMMITS_PAGE_QUERY,
            {"owner": owner, "name": name, "number": pr["number"], "after": cursor},
            runner,
            sleep,
        )
        page = (((data.get("repository") or {}).get("pullRequest")) or {}).get("commits") or {}
        if not isinstance(page.get("nodes"), list):
            raise RuntimeError(f"{owner}/{name}#{pr.get('number')}: commit page unavailable")
        nodes.extend(page["nodes"])
        info = page.get("pageInfo") or {}
    pr["commits"] = {"nodes": nodes[:DETAIL_COMMIT_LIMIT]}


def _load_light_checkpoint(
    path: Path | None, query: str
) -> tuple[list[dict], list[dict], str | None, bool]:
    if path is None:
        return [], [], None, True
    try:
        saved = json.loads(path.read_text())
    except (OSError, ValueError):
        return [], [], None, True
    if (
        not isinstance(saved, dict)
        or saved.get("query") != query
        or not isinstance(saved.get("window"), list)
        or not isinstance(saved.get("pending"), list)
        or not isinstance(saved.get("has_next"), bool)
        or not _cached_checks_complete(saved["window"])
    ):
        return [], [], None, True
    after = saved.get("after")
    if after is not None and not isinstance(after, str):
        return [], [], None, True
    if saved["has_next"] and not after:
        return [], [], None, True
    return list(saved["window"]), list(saved["pending"]), after, saved["has_next"]


def _light_window(
    repo: str,
    query: str,
    runner,
    sleep: Callable[[float], Any],
    *,
    checkpoint: Path | None = None,
) -> list[dict]:
    owner, name = repo.split("/", 1)
    window, pending, after, has_next = _load_light_checkpoint(checkpoint, query)

    def save() -> None:
        if checkpoint is not None:
            _write_atomic(
                checkpoint,
                {
                    "query": query,
                    "window": window,
                    "pending": pending,
                    "after": after,
                    "has_next": has_next,
                },
            )

    while True:
        while pending:
            listed = pending[0]
            if not is_agent_pr(listed):
                window.append(listed)
                pending.pop(0)
                continue
            detail = _budgeted_graphql(
                DETAIL_QUERY,
                {"owner": owner, "name": name, "number": listed["number"]},
                runner,
                sleep,
            )
            pr = ((detail.get("repository") or {}).get("pullRequest")) or None
            if not pr:
                raise RuntimeError(f"{repo}#{listed['number']}: pull request detail unavailable")
            _complete_commits(pr, owner, name, runner, sleep)
            for commit in _commits(pr):
                _complete_check_contexts(commit, runner, sleep)
            window.append(pr)
            pending.pop(0)
            save()
        if not has_next:
            return window
        data = _budgeted_graphql(LIST_QUERY, {"q": query, "after": after}, runner, sleep)
        page = data["search"]
        pending = list(filter(None, page["nodes"]))
        page_info = page["pageInfo"]
        has_next = bool(page_info["hasNextPage"])
        after = page_info.get("endCursor")
        save()


def fetch_repo_prs(
    repo: str,
    since: int,
    until: int,
    *,
    window_days: int | None = None,
    runner=subprocess.run,
    cache: Path | None = None,
    sleep: Callable[[float], Any] = time.sleep,
    offline: bool = False,
    light: bool = False,
) -> list[dict]:
    """Every PR created in [since, until), in windows (search returns at most 1,000). With a cache
    directory, each finished window is kept, so a run stopped by GitHub resumes where it stopped.
    `light` lists first and fetches agent PRs one by one; a heavy page that times out (HTTP 504)
    switches the repo to it."""
    prs: list[dict] = []
    step = (FETCH_WINDOW_DAYS if window_days is None else window_days) * DAY
    start = since
    while start < until:
        end = min(start + step, until)
        span = (
            f"{datetime.fromtimestamp(start, timezone.utc):%Y-%m-%dT%H:%M:%SZ}.."
            f"{datetime.fromtimestamp(end - 1, timezone.utc):%Y-%m-%dT%H:%M:%SZ}"
        )
        kept = cache / f"{repo.replace('/', '__')}.{start}-{end}.json" if cache else None
        partial = kept.with_suffix(".partial") if kept else None
        if kept and kept.exists():
            cached = json.loads(kept.read_text())
            if isinstance(cached, list) and _cached_checks_complete(cached):
                prs.extend(cached)
                start = end
                continue
            if offline:
                raise NotCached(f"window {span} has incomplete cached check contexts")
        if offline:
            raise NotCached(f"window {span} not cached")
        query = f"repo:{repo} is:pr created:{span}"
        window: list[dict] | None = None
        if not light:
            try:
                window = _heavy_window(query, runner, sleep)
            except RuntimeError as exc:
                if HEAVY_PAGE_FAILURE not in str(exc):
                    raise
                light = True  # this repo's heavy pages time out: the rest of it goes light too
        if window is None:
            window = _light_window(repo, query, runner, sleep, checkpoint=partial)
        if kept:
            _write_atomic(kept, window)
            if partial:
                partial.unlink(missing_ok=True)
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
    light: bool = False,
    runner=subprocess.run,
    wall_s: float | None = None,
    budget: dict[str, Any] | None = None,
) -> dict:
    """Fetch and mine every fleet repo, then write `out` atomically. A read with unread repos
    (meta.errors) never replaces the file: merge_with_previous keeps the previous file's rows for
    exactly the unread repos (a signature is per repo). `budget` seeds the shared balance (the
    re-mine's lowest-of-several sample); `wall_s` bounds the run's wall time."""
    global _SHARED_BUDGET, _WALL_DEADLINE
    now = int(time.time()) if now is None else now
    since = now - days * DAY
    repos = fleet_repos()
    prs_by_repo: dict[str, list[dict]] = {}
    errors: dict[str, str] = {}

    reset_fleet_fetch_state(clear_wall=_WALL_DEADLINE is None)
    with _GRAPHQL_LOCK:
        if budget is not None:
            _apply_shared_budget(budget)
        if wall_s is not None and _WALL_DEADLINE is None:
            _WALL_DEADLINE = time.monotonic() + wall_s

    def one(repo: str) -> tuple[str, list[dict]]:
        return repo, fetch_repo_prs(
            repo,
            since,
            now,
            cache=cache,
            offline=offline,
            runner=runner,
            light=light,
        )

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
        result = merge_with_previous(result, _load_candidate_file(out))
    _write_atomic(out, result)
    return result


def _load_candidate_file(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and isinstance(data.get("candidates"), list) else None


def merge_with_previous(result: dict, previous: dict | None) -> dict:
    """A read with unread repos keeps the PREVIOUS file's candidates for exactly those repos and
    takes the new read's for every repo it read. A signature is (repo, check), so the union is per
    repo; an unread repo is never mined as empty (2026-12-13: an unread repo's admitted rules would
    otherwise vanish from every prompt on a budget stop)."""
    unread = set((result.get("meta") or {}).get("errors") or {})
    if not unread:
        return result
    kept = [
        c
        for c in (previous or {}).get("candidates") or []
        if isinstance(c, dict) and c.get("repo") in unread
    ]
    fresh = [c for c in result["candidates"] if c.get("repo") not in unread]
    merged = sorted(fresh + kept, key=lambda c: (-int(c.get("prs") or 0), str(c.get("signature"))))
    carried: dict[str, int] = defaultdict(int)
    for c in kept:
        carried[str(c["repo"])] += 1
    meta = {**result["meta"], "carried_from_previous": dict(sorted(carried.items()))}
    if previous is not None:
        meta["previous_generated_at"] = previous.get("generated_at")
    return {**result, "meta": meta, "candidates": merged, "gate0": gate0_reading(merged, meta)}


# ---- The re-mine: the admitted rules' drain (2026-12-13) -------------------------------------------
# Every admitted rule expires CANDIDATE_TTL_DAYS after its last recurrence, and only a re-mine can
# move that date: without one, all 23 rules admitted on 2026-12-13 lapse from 2027-01-26 and PBM-P1
# loses its invoke arm. The tick's `playbook-remine` step calls remine() every hour; it reads local
# files only until the criterion holds, and then reads GitHub in wall-bounded slices.
#
# Criterion, never a clock: a re-mine is DUE when the earliest admitted expiry is within
# REMINE_LEAD_DAYS and no complete read's window covers since that rule entered its lead window
# (otherwise a rule that did not recur would re-trigger a full read every hour until it lapsed).
# With nothing admitted, one re-mine is due after the last lapse, if no complete read covered it.
#
# Sizing REMINE_LEAD_DAYS: the 2026-12-13 full read of 16 repos took about 4 h of wall time and
# three budget resets in a dedicated session. Through the tick it runs as hourly slices of at most
# REMINE_WALL_S and stops at BUDGET_FLOOR, so a clear day finishes it in roughly 10-16 ticks; the
# lead also covers a GitHub outage (2026-12-10: 4.5 h), a hung tick (13 h observed) and a sleeping
# laptop. 14 days is that margin about tenfold, and an early re-mine costs only one read.
#
# Latched-gate answers. (1) What drains it: a complete re-mine, which rewrites every read repo's
# expires_at from its latest recurrence. (2) It runs while the gate is closed: the trigger only
# reads, and the read itself needs only budget above the floor, re-sampled every tick. (3) One
# window: the criterion and the drain both use the admitted set and CANDIDATE_TTL_DAYS through
# admission_summary(). (4) Every state prints its blocking quantity (first lapse, rules) beside its
# drainable one (due, repos read, budget headroom), and "unreadable" never prints as zero.
REMINE_LEAD_DAYS = 14
REMINE_DAYS = 90
REMINE_WALL_S = float(os.environ.get("PLAYBOOK_MINER_REMINE_WALL_S", "1500"))
# A read that cannot finish (a repo that errors on every attempt) closes after this many fetching
# attempts, its unread repos carried and named, so an in-progress re-mine can never hold forever.
REMINE_MAX_ATTEMPTS = 72
REMINE_STATE_PATH = OUT_DIR / "remine-state.json"
BUDGET_SAMPLES = 3

# Discovery: the drain of the ZERO state (2026-12-14). With no rule admitted, the lead criterion has
# nothing to measure, and after the one post-lapse read nothing would ever read again: a latched
# gate, since only a read can admit the rule that would re-arm the lead. A read's verdict "nothing
# admissible" rests on the PRs of the ADMISSION_WINDOW_DAYS before it ended (the 30-day rule). It
# expires when that many PRs have been opened since: the admission population has turned over. Both
# counts come from ONE search shape (DISCOVERY_QUERY) over two adjacent spans, so the measuring and
# draining populations are the same; it counts every PR but the two non-agent label classes, a
# superset of is_agent_pr, which can only make the read come sooner. Two search calls an hour, and
# only in the zero state; the window count is kept per window end. A count that cannot be read is
# printed as unreadable and never as zero. Before any complete read there is nothing to expire:
# discovery waits for the first `run`, and the status line says so.
DISCOVERY_QUERY = '{owners} is:pr created:{span} -label:dependencies -label:"workflow:source-sync"'
_ZERO_STATE_WHYS = ("nothing_admitted", "read_since_lapse", "closed_incomplete")


def _day(ts: int | None) -> str:
    return f"{datetime.fromtimestamp(ts, timezone.utc):%Y-%m-%d}" if ts else "never"


def load_remine_state(path: Path | None = None) -> dict:
    try:
        data = json.loads((path or REMINE_STATE_PATH).read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _last_complete(state: dict, candidates: dict | None) -> int:
    """When the last COMPLETE read's window ended. Only an error-free read advances this; before
    the first re-mine, an error-free candidate file's own generation counts."""
    state_complete = int(state.get("last_complete") or 0)
    file_complete = (
        int(candidates.get("generated_at") or 0)
        if candidates and not (candidates.get("meta") or {}).get("errors")
        else 0
    )
    return max(state_complete, file_complete)


def _persist_complete_watermark(state: dict, *candidate_files: dict | None) -> None:
    """Keep the newest independently observed complete-read watermark in remine state."""
    recorded = _last_complete(state, None)
    watermark = recorded
    for blob in candidate_files:
        watermark = max(watermark, _last_complete({}, blob))
    if watermark > recorded:
        state["last_complete"] = watermark
        state.pop("last_complete_at", None)


def _last_admitted_lapse(
    candidates: dict | None, current: int, stones: dict[str, dict] | None = None
) -> int | None:
    """Latest expiry among candidates that were admitted right before they lapsed."""
    if stones is None:
        stones = load_tombstones()
    lapses: list[int] = []
    for c in (candidates or {}).get("candidates") or []:
        if not isinstance(c, dict):
            continue
        expires = int(c.get("expires_at") or 0)
        if not (0 < expires <= current):
            continue
        if c.get("rule_id") in stones:
            continue
        if admission_refusal(c, expires - 1) is not None:
            continue
        lapses.append(expires)
    return max(lapses) if lapses else None


def _closed_blocks_episode(
    last_closed: dict | None,
    *,
    episode: str,
    due_from: int | None = None,
    last_lapse: int | None = None,
) -> bool:
    """True while a cap-closed incomplete read still suppresses this same due episode."""
    if not isinstance(last_closed, dict):
        return False
    retry_on = last_closed.get("retry_on")
    if not isinstance(retry_on, dict) or retry_on.get("episode") != episode:
        return False
    if episode == "lead":
        bound = retry_on.get("due_from_gt")
        return due_from is not None and bound is not None and due_from <= int(bound)
    if episode == "lapsed":
        bound = retry_on.get("last_lapse_gt")
        return last_lapse is not None and bound is not None and last_lapse <= int(bound)
    return False


def _iso(ts: int) -> str:
    return f"{datetime.fromtimestamp(ts, timezone.utc):%Y-%m-%dT%H:%M:%SZ}"


def _search_count(query: str, runner=None) -> int | None:
    """total_count of one issue search, or None when it cannot be read (never 0 for unread)."""
    try:
        res = (runner or subprocess.run)(
            ["gh", "api", "-X", "GET", "search/issues", "-f", f"q={query}", "-f", "per_page=1"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if res.returncode != 0:
            return None
        count = json.loads(res.stdout).get("total_count")
    except (OSError, ValueError, AttributeError, subprocess.TimeoutExpired):
        return None
    return count if type(count) is int and count >= 0 else None


def discovery_reading(since: int, now: int, runner=None, previous: dict | None = None) -> dict:
    """PRs opened since the last read's window end, against the PRs in its admission window."""
    owners = " ".join(f"user:{o}" for o in sorted({r.split("/", 1)[0] for r in fleet_repos()}))
    window = None
    if isinstance(previous, dict) and previous.get("since") == since:
        window = previous.get("window")
    if window is None:
        start = since - ADMISSION_WINDOW_DAYS * DAY
        span = f"{_iso(start)}..{_iso(since - 1)}"
        window = _search_count(DISCOVERY_QUERY.format(owners=owners, span=span), runner)
    new = _search_count(DISCOVERY_QUERY.format(owners=owners, span=f">={_iso(since)}"), runner)
    return {
        "since": since,
        "at": now,
        "window": window,
        "new": new,
        "needed": None if window is None else max(MIN_PRS, int(window)),
    }


def _discovery_met(reading: dict | None, since: int | None) -> bool:
    return (
        bool(since)
        and isinstance(reading, dict)
        and reading.get("since") == since
        and reading.get("new") is not None
        and reading.get("needed") is not None
        and int(reading["new"]) >= int(reading["needed"])
    )


def remine_due(
    *, now: int | None = None, path: Path | None = None, state_path: Path | None = None
) -> dict:
    """The criterion, from local files only (no network)."""
    current = int(time.time()) if now is None else now
    state = load_remine_state(state_path)
    cand_path = _admit_path(path)
    candidates = _load_candidate_file(cand_path)
    summary = admission_summary(now=current, path=path)
    last_complete = _last_complete(state, candidates)
    state_complete = int(state.get("last_complete") or 0)
    last_complete_at = (
        state.get("last_complete_at")
        if state_complete and state_complete == last_complete
        else None
    )
    last_attempt = (
        state.get("last_attempt") if isinstance(state.get("last_attempt"), dict) else None
    )
    last_closed = state.get("last_closed") if isinstance(state.get("last_closed"), dict) else None
    first = summary["first_expiry"]
    out: dict[str, Any] = {
        "now": current,
        "rules": summary["rules"],
        "repos": summary["repos"],
        "first_expiry": first,
        "lead_days": REMINE_LEAD_DAYS,
        "last_complete": last_complete or None,
        "last_complete_at": last_complete_at,
        "pinned_now": state.get("pinned_now"),
        "attempts": int(state.get("attempts") or 0),
        "starting_first_expiry": state.get("starting_first_expiry"),
        "previous_first_expiry": state.get("previous_first_expiry"),
        "last_attempt": last_attempt,
        "last_closed": last_closed,
        "due_from": None,
        "last_lapse": None,
        "discovery_since": None,
        "discovery": None,
    }
    if state.get("pinned_now"):
        return {**out, "due": True, "why": "in_progress"}
    if first:
        due_from = first - REMINE_LEAD_DAYS * DAY
        out["due_from"] = due_from
        if current < due_from:
            return {**out, "due": False, "why": "before_lead"}
        if last_complete >= due_from:
            return {**out, "due": False, "why": "read_since_lead"}
        if _closed_blocks_episode(last_closed, episode="lead", due_from=due_from):
            return {**out, "due": False, "why": "closed_incomplete"}
        return {**out, "due": True, "why": "lead"}
    last_lapse = _last_admitted_lapse(candidates, current)
    out["last_lapse"] = last_lapse
    if last_lapse is None:
        why = "nothing_admitted"
    elif last_complete >= last_lapse:
        why = "read_since_lapse"
    elif _closed_blocks_episode(last_closed, episode="lapsed", last_lapse=last_lapse):
        why = "closed_incomplete"
    else:
        return {**out, "due": True, "why": "lapsed"}
    # The zero state: due again only when the last read's admission population has turned over.
    since = last_complete
    if isinstance(last_closed, dict):
        since = max(since, int(last_closed.get("window_end") or 0))
    reading = state.get("discovery") if isinstance(state.get("discovery"), dict) else None
    out["discovery_since"] = since or None
    out["discovery"] = reading if reading and reading.get("since") == since else None
    if _discovery_met(reading, since):
        return {**out, "due": True, "why": "discovery"}
    return {**out, "due": False, "why": why}


def sample_budget(
    runner=subprocess.run,
    sleep: Callable[[float], Any] = time.sleep,
    samples: int = BUDGET_SAMPLES,
    *,
    deadline: float | None = None,
) -> dict | None:
    """The lowest rateLimit reading across the full sample set, or None if any is unreadable."""
    bound = _WALL_DEADLINE if deadline is None else deadline
    readings: list[dict[str, Any]] = []
    for _ in range(samples):
        try:
            data = _gh_graphql(RATE_LIMIT_QUERY, {}, runner, sleep, deadline=bound)
        except (
            AttributeError,
            KeyError,
            OSError,
            RuntimeError,
            ValueError,
            subprocess.TimeoutExpired,
            BudgetStop,
        ):
            continue
        rl = data.get("rateLimit") if isinstance(data, dict) else None
        if isinstance(rl, dict):
            remaining = rl.get("remaining")
            if type(remaining) is int and remaining >= 0:
                readings.append({"remaining": remaining, "resetAt": rl.get("resetAt")})
    return (
        min(readings, key=lambda r: r["remaining"])
        if readings and len(readings) == samples
        else None
    )


def _format_repo_progress(record: dict | None) -> str | None:
    if not isinstance(record, dict):
        return None
    raw_unread = record.get("unread")
    unread: list[Any] = raw_unread if isinstance(raw_unread, list) else []
    read_n = record.get("repos_read")
    if read_n is None:
        read_n = record.get("repos")
    total_n = record.get("total_repos")
    if total_n is None and read_n is not None:
        total_n = int(read_n) + len(unread)
    if read_n is None or total_n is None:
        return None
    text = f"{int(read_n)} of {int(total_n)} repos read"
    if unread:
        text += f"; unread {', '.join(str(r) for r in unread)}"
    return text


def _format_retry_condition(retry_on: dict | None) -> str | None:
    if not isinstance(retry_on, dict):
        return None
    ep = retry_on.get("episode")
    if ep == "lead" and retry_on.get("due_from_gt") is not None:
        return f"retries on next lead after {_day(int(retry_on['due_from_gt']))} or after lapse"
    if ep == "lapsed" and retry_on.get("last_lapse_gt") is not None:
        return f"retries on new lead or lapse after {_day(int(retry_on['last_lapse_gt']))}"
    return None


def _format_discovery(status: dict) -> str:
    since = status.get("discovery_since")
    if not since:
        return "discovery waits for a first complete read (`playbook_miner.py run`)"
    reading = status.get("discovery")
    head = f"discovery: PRs opened since {_day(int(since))}"
    if not isinstance(reading, dict):
        return f"{head} not counted yet (the tick counts them)"
    new = "unreadable" if reading.get("new") is None else str(reading["new"])
    needed = "unreadable" if reading.get("needed") is None else str(reading["needed"])
    return (
        f"{head} {new} of {needed} needed (the PRs of the {ADMISSION_WINDOW_DAYS} days before "
        f"that read; counted {_day(reading.get('at'))})"
    )


def format_remine(status: dict) -> str:
    """One line: the blocking quantity (first lapse, rules) beside the drainable one."""
    first = status.get("first_expiry")
    head = (
        f"playbook re-mine: first lapse {_day(first)} ({status.get('rules', 0)} rules in "
        f"{status.get('repos', 0)} repos)"
        if first
        else f"playbook re-mine: 0 rules admitted (last lapse {_day(status.get('last_lapse'))})"
    )
    last_complete = status.get("last_complete")
    last_complete_at = status.get("last_complete_at")
    head += f"; last complete read {_day(last_complete)}"
    why = status.get("why")
    last_attempt = status.get("last_attempt")
    last_closed = status.get("last_closed")
    complete_notes: list[str] = []
    if last_complete and last_complete_at and _day(last_complete_at) != _day(last_complete):
        complete_notes.append(f"finished {_day(last_complete_at)}")
    if last_complete and why in ("before_lead", "read_since_lead", "read_since_lapse"):
        if isinstance(last_attempt, dict) and not last_attempt.get("unread") and not last_closed:
            progress = _format_repo_progress(last_attempt)
            if progress:
                complete_notes.append(progress)
        if status.get("previous_first_expiry") is not None:
            complete_notes.append(f"was first lapse {_day(status['previous_first_expiry'])}")
    if complete_notes:
        head += f" ({'; '.join(complete_notes)})"
    if why == "before_lead":
        tail = f"not due; due from {_day(status['due_from'])} (lead {status['lead_days']} d)"
        if isinstance(last_closed, dict):
            progress = _format_repo_progress(last_closed)
            detail = f" ({progress})" if progress else ""
            tail += (
                f"; last run closed incomplete after {last_closed.get('attempts', 0)} "
                f"attempts{detail}"
            )
    elif why == "read_since_lead":
        tail = (
            f"not due; read since {_day(status['due_from'])}, the lapse stands (the rule did not "
            "recur); due again when the next rule enters its lead"
        )
    elif why == "read_since_lapse":
        tail = "not due; read after the last lapse found nothing to admit"
    elif why == "nothing_admitted":
        tail = "not due; no admitted or lapsed rule to drain"
    elif why == "discovery":
        tail = f"re-mine due ({_format_discovery(status)})"
    elif why == "closed_incomplete":
        attempts = last_closed.get("attempts", 0) if isinstance(last_closed, dict) else 0
        parts: list[str] = []
        progress = _format_repo_progress(last_closed)
        if progress:
            parts.append(progress)
        if isinstance(last_closed, dict) and last_closed.get("starting_first_expiry") is not None:
            parts.append(f"starting first lapse {_day(last_closed['starting_first_expiry'])}")
        detail = f" ({'; '.join(parts)})" if parts else ""
        retry = _format_retry_condition(
            last_closed.get("retry_on") if isinstance(last_closed, dict) else None
        )
        tail = f"not due; closed incomplete after {attempts} attempts{detail}"
        if retry:
            tail += f"; {retry}"
    elif why == "in_progress":
        parts = [
            f"window end {_day(status.get('pinned_now'))}",
            f"{status.get('attempts', 0)} attempts",
        ]
        progress = _format_repo_progress(last_attempt)
        if progress:
            parts.append(progress)
        if status.get("starting_first_expiry") is not None:
            parts.append(f"starting first lapse {_day(status['starting_first_expiry'])}")
        tail = f"re-mine due, in progress ({', '.join(parts)})"
    else:
        tail = {
            "lead": f"re-mine due (lead {status['lead_days']} d from {_day(status.get('due_from'))})",
            "lapsed": "re-mine due (every admitted rule lapsed since the last complete read)",
        }.get(str(why), f"re-mine due ({why})")
    if why in _ZERO_STATE_WHYS and not first:
        tail += f"; {_format_discovery(status)}"
    budget = status.get("budget", "not sampled")
    if isinstance(budget, dict):
        gap = budget["remaining"] - BUDGET_FLOOR
        where = f"headroom {gap} above" if gap >= 0 else f"{-gap} below"
        budget = (
            f"{where} the {BUDGET_FLOOR} floor "
            f"(lowest of {BUDGET_SAMPLES} samples; resets {budget.get('resetAt')})"
        )
    elif budget is None:
        budget = "unreadable"
    line = f"{head}; {tail}; budget {budget}"
    if status.get("action"):
        line += f"; this run: {status['action']}"
    return line


_CACHE_NAME = re.compile(r"^.+\.(\d+)-(\d+)\.(?:json|partial)$")


def prune_cache(cache: Path, keep_from: int) -> tuple[int, int]:
    """Keep only the windows of the read that starts at keep_from; delete every other window.
    A window is keyed by its exact start (since + k * FETCH_WINDOW_DAYS), and every read pins a
    different `now`, so no later read asks for another read's windows: the cache serves only the
    resume of one pinned read. The closing read's own windows stay for an `--offline` re-mine.
    Measured 2026-12-14: 144 windows, 130 MB, all of one closed read; without this each re-mine
    added another such set."""
    step = FETCH_WINDOW_DAYS * DAY
    n = size = 0
    try:
        entries = list(cache.iterdir())
    except OSError:
        return 0, 0
    for f in entries:
        m = _CACHE_NAME.match(f.name)
        if not m:
            continue
        start = int(m.group(1))
        if start >= keep_from and (start - keep_from) % step == 0:
            continue
        try:
            size += f.stat().st_size
            f.unlink()
            n += 1
        except OSError:
            continue
    return n, size


def remine(
    *,
    now: int | None = None,
    fetch: bool = True,
    runner=subprocess.run,
    sleep: Callable[[float], Any] = time.sleep,
    path: Path | None = None,
    state_path: Path | None = None,
    cache: Path | None = None,
    wall_s: float | None = None,
    con: Any = None,
    read_state_path: Path | None = None,
    outcomes_path: Path | None = None,
) -> dict:
    """The tick step: check the criterion; when due, read one slice and write what it read.
    Also takes PBM-P1's daily production reading (at most 40 new targets, control side first).
    `fetch=False` (the gh preflight deferred) skips GitHub reads."""
    current = int(time.time()) if now is None else now
    prod_reading = daily_production_read(
        now=current,
        fetch=fetch,
        con=con,
        runner=runner,
        outcomes_path=outcomes_path,
        state_path=read_state_path,
    )
    out = _remine_once(
        now=now,
        current=current,
        fetch=fetch,
        runner=runner,
        sleep=sleep,
        path=path,
        state_path=state_path,
        cache=cache,
        wall_s=wall_s,
    )
    if prod_reading is not None:
        return {**out, "production_read": prod_reading}
    return out


def _remine_once(
    *,
    now: int | None,
    current: int,
    fetch: bool,
    runner,
    sleep: Callable[[float], Any],
    path: Path | None,
    state_path: Path | None,
    cache: Path | None,
    wall_s: float | None,
) -> dict:
    global _SHARED_BUDGET, _FLEET_STOP_MSG, _WALL_DEADLINE
    out_target = _write_target(path)
    spath = state_path or REMINE_STATE_PATH
    status = remine_due(now=current, state_path=spath)
    if not status["due"] and status.get("discovery_since") and fetch:
        state = load_remine_state(spath)
        state["discovery"] = discovery_reading(
            int(status["discovery_since"]), current, runner, state.get("discovery")
        )
        _write_atomic(spath, state)
        status = remine_due(now=current, state_path=spath)
    if not status["due"]:
        return status
    state = load_remine_state(spath)
    resuming = bool(state.get("pinned_now"))
    attempts = int(state.get("attempts") or 0) if resuming else 0
    interrupted_at_cap = resuming and attempts >= REMINE_MAX_ATTEMPTS
    if not fetch and not interrupted_at_cap:
        return {**status, "action": "deferred by the gh preflight (stamp untouched)"}
    pinned = int(state["pinned_now"]) if resuming else current
    if resuming and "starting_first_expiry" in state:
        starting_first = state["starting_first_expiry"]
    else:
        starting_first = status["first_expiry"]
    if resuming and isinstance(state.get("starting_episode"), dict):
        starting_episode = state["starting_episode"]
    else:
        starting_episode = {
            "episode": status["why"] if status["why"] in ("lapsed", "discovery") else "lead",
            "due_from": status["due_from"],
            "last_lapse": status["last_lapse"],
        }
    cache_dir = cache or OUT_DIR / "cache"
    repos = fleet_repos()
    total = len(repos)
    if interrupted_at_cap:
        # The interrupted slice may have checkpointed more repos since the last published progress.
        unread = []
        for repo in sorted(repos):
            try:
                fetch_repo_prs(
                    repo, pinned - REMINE_DAYS * DAY, pinned, cache=cache_dir, offline=True
                )
            except (NotCached, OSError, ValueError, TypeError, AttributeError):
                unread.append(repo)
    else:
        wall_total = REMINE_WALL_S if wall_s is None else wall_s
        with _GRAPHQL_LOCK:
            _SHARED_BUDGET = None
            _FLEET_STOP_MSG = None
            _WALL_DEADLINE = time.monotonic() + wall_total
        budget = sample_budget(runner, sleep, deadline=_WALL_DEADLINE)
        status["budget"] = budget
        if budget is None:
            return {**status, "action": "budget unreadable; nothing read"}
        if not _remaining_covers_page(budget["remaining"]):
            return {**status, "action": f"waiting for the budget reset at {budget.get('resetAt')}"}
        _persist_complete_watermark(
            state,
            _load_candidate_file(out_target),
            _load_candidate_file(_admit_path()),
        )
        attempts += 1
        previous = status["last_attempt"] if resuming else None
        attempt_record: dict[str, Any] = {
            "repos_read": None,
            "total_repos": total,
            **(previous or {}),
            "at": current,
            "launched": True,
        }
        state.update(
            {
                "pinned_now": pinned,
                "starting_first_expiry": starting_first,
                "starting_episode": starting_episode,
                "attempts": attempts,
                "last_attempt": attempt_record,
            }
        )
        # A crash still counts this launch and leaves the pinned window and last progress intact.
        _write_atomic(spath, state)
        result = run(
            days=REMINE_DAYS,
            out=out_target,
            cache=cache_dir,
            now=pinned,
            light=True,
            runner=runner,
            budget=budget,
        )
        unread = sorted((result["meta"].get("errors") or {}))
        if unread:
            _persist_complete_watermark(
                state,
                _load_candidate_file(out_target),
                _load_candidate_file(_admit_path()),
            )
    repos_read = max(0, total - len(unread))
    attempt_record = {
        "at": current,
        "unread": unread,
        "repos": repos_read,
        "repos_read": repos_read,
        "total_repos": total,
    }
    state.update({"pinned_now": pinned, "attempts": attempts, "last_attempt": attempt_record})
    complete = not unread and not interrupted_at_cap
    if complete:
        current = int(time.time()) if now is None else now
        state.update(
            {
                "pinned_now": None,
                "attempts": 0,
                "starting_first_expiry": None,
                "starting_episode": None,
                "last_complete": pinned,
                "last_complete_at": current,
                "last_closed": None,
                "previous_first_expiry": starting_first,
            }
        )
    elif attempts >= REMINE_MAX_ATTEMPTS:
        post_summary = admission_summary(now=current)
        post_candidates = _load_candidate_file(_admit_path())
        post_first = post_summary["first_expiry"]
        if post_first:
            post_due_from = post_first - REMINE_LEAD_DAYS * DAY
            start_due = starting_episode.get("due_from")
            bound = (
                max(post_due_from, int(start_due or 0))
                if current >= post_due_from
                else (int(start_due) if start_due is not None else current)
            )
            retry_on: dict[str, Any] = {
                "episode": "lead",
                "due_from_gt": bound,
                "last_lapse_gt": None,
            }
        else:
            post_lapse = _last_admitted_lapse(post_candidates, current)
            start_lapse = starting_episode.get("last_lapse")
            bound_lapse = (
                max(post_lapse, int(start_lapse or 0))
                if post_lapse is not None
                else (int(start_lapse) if start_lapse is not None else None)
            )
            retry_on = {
                "episode": "lapsed",
                "due_from_gt": None,
                "last_lapse_gt": bound_lapse,
            }
        state.update(
            {
                "pinned_now": None,
                "attempts": 0,
                "starting_first_expiry": None,
                "starting_episode": None,
                "last_closed": {
                    "at": current,
                    "window_end": pinned,
                    "attempts": attempts,
                    "unread": unread,
                    "repos_read": repos_read,
                    "total_repos": total,
                    "starting_first_expiry": starting_first,
                    "retry_on": retry_on,
                },
            }
        )
    _write_atomic(spath, state)
    pruned = ""
    if complete or attempts >= REMINE_MAX_ATTEMPTS:
        n, size = prune_cache(cache_dir, pinned - REMINE_DAYS * DAY)
        pruned = f"; pruned {n} cache windows ({size / 1e6:.0f} MB) of earlier reads"
    after = remine_due(now=current, state_path=spath)
    if complete:
        action = (
            f"complete, {total} repos read; first lapse now {_day(after['first_expiry'])} "
            f"(was {_day(starting_first)})"
        )
    elif attempts >= REMINE_MAX_ATTEMPTS:
        detail = (
            f"unread {', '.join(unread)} (their previous rules carried)"
            if unread
            else "all repo reads cached, completion interrupted"
        )
        action = (
            f"closed incomplete after {attempts} attempts ({repos_read} of {total} repos read); "
            f"{detail}"
        )
    else:
        action = f"partial, {repos_read} of {total} repos read; resumes next tick from the cache"
    action += pruned
    if "budget" in status:
        after["budget"] = status["budget"]
    return {**after, "action": action}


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
    run_cmd.add_argument(
        "--light", action="store_true", help="list, then fetch each agent PR alone (no 504s)"
    )
    gate = sub.add_parser("gate0")
    gate.add_argument("--candidates", type=Path, default=CANDIDATES_PATH)
    sub.add_parser("admitted", help="the rules the admission gate admits now, per repo")
    stone = sub.add_parser("tombstone", help="withdraw one admitted rule from every prompt")
    stone.add_argument("rule_id")
    stone.add_argument("--reason", required=True)
    sub.add_parser("production-read", help="PBM-P1's read line (criterion-triggered)")
    rem = sub.add_parser(
        "remine", help="the admitted rules' drain: re-mine when the criterion holds"
    )
    rem.add_argument("--status", action="store_true", help="print the due condition; read nothing")
    rem.add_argument("--no-fetch", action="store_true", help="report only (gh preflight deferred)")
    args = parser.parse_args(argv)
    if args.cmd == "admitted":
        summary = admission_summary()
        print(
            json.dumps(
                {
                    **admission_report(),
                    "first_expiry": summary["first_expiry"],
                    "first_expiry_day": _day(summary["first_expiry"]),
                    "remine": format_remine(remine_due()),
                },
                indent=1,
            )
        )
        return 0
    if args.cmd == "remine":
        if args.status:
            status = remine_due()
            status["budget"] = sample_budget()
            if not status["due"] and status.get("discovery_since"):
                since = int(status["discovery_since"])
                reading = discovery_reading(since, int(time.time()), previous=status["discovery"])
                status["discovery"] = reading
                if _discovery_met(reading, since):
                    status.update(due=True, why="discovery")
        else:
            status = remine(fetch=not args.no_fetch)
            if status.get("production_read") is not None:
                print(format_production_read(status["production_read"]))
        print(format_remine(status))
        return 0
    if args.cmd == "tombstone":
        print(json.dumps({args.rule_id: tombstone(args.rule_id, args.reason)}))
        return 0
    if args.cmd == "production-read":
        print(format_production_read(production_read()))
        return 0
    if args.cmd == "run":
        result = run(
            days=args.days,
            out=args.out,
            cache=args.cache,
            now=args.now,
            offline=args.offline,
            light=args.light,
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
