#!/usr/bin/env python3
"""adjudicator_live.py — the adjudicator role on NEW verifier disputes, live, in shadow (M2 live).

WHY. The retrospective (`adjudicator_retro.run`) replays old disputes from stored metadata, and by
the role's contract those decisions are metadata-only: `graded` cannot move on them. The owner kept
that strictness on 2026-10-16. What was missing was the live case: a dispute adjudicated when it is
persisted, from a case certified against the merged commit, graded when durability lands. Measured
on the value-chain monitor of 2026-10-16: 340 persisted disputes in 90 days, 78 invocations, all of
them retrospective replays, 0 live (stranske/Orchestrator#643).

WHAT. Each run reads the persisted disputes the retrospective reads (`adjudicator_retro.disputes`),
takes the newest ones this report has not seen, and for each: builds the same packet the
retrospective builds, provisions a disposable exact-head checkout of the merged commit, CERTIFIES
the case with `adjudicator_retro.qualify_collected_case` (the native cohort's own certifier) from a
deterministic inventory — every changed path, every explicit acceptance criterion mapped to the
whole diff — and asks the role once with `source="live"`. The advice is persisted as a
`live_shadow_advice` completion event in the Brain (producer `role-adjudicator`; the one record
of "advised", so a target carrying one is never selected again) and beside the dispute in
`capability-program/adjudicator-live.json`; `reconcile_live` grades it when
`outcomes.durability` lands. A case that cannot be certified is recorded `uncertified` with
its reason and never adjudicated from metadata.

SHADOW ONLY. Nothing here writes an outcome, a label, a merge input or a close. Kill switch:
`ORCH_ADJUDICATOR_LIVE_SHADOW=0`. Per-run cap: `ORCH_ADJUDICATOR_LIVE_LIMIT` (default 10), reusing
the retrospective's 600 s dispatch budget. Dedup (CLAUDE.md §0): `roles.run_adjudicator_agent` had
one caller, the retrospective; the collector, the packet builder, the reconciler and the weekly
line are reused, not rebuilt; only the live caller and its report are new.
"""

from __future__ import annotations

import argparse
import collections
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable

import adjudicator_retro as retro
import capabilities
import feedback
import roles

LIVE_SWITCH = "ORCH_ADJUDICATOR_LIVE_SHADOW"
LIVE_LIMIT = "ORCH_ADJUDICATOR_LIVE_LIMIT"
DEFAULT_LIMIT = (
    10  # 2026-11-18: 3/day left ~45 days to 20 graded; uncertified cases cost reads only
)
OFF_WORDS = frozenset({"0", "false", "no", "off"})
CHECK_RUN_PAGE_SIZE = 100
CHECK_RUN_LOG_TAIL_BYTES = 4_096
EXECUTION_EVIDENCE_BYTES = 65_536
FAILED_CHECK_CONCLUSIONS = frozenset(
    {"action_required", "cancelled", "failure", "startup_failure", "stale", "timed_out"}
)


def report_path() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex/orchestrator")) / (
        "capability-program/adjudicator-live.json"
    )


def enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(LIVE_SWITCH, "1")).strip().lower() not in OFF_WORDS


def configured_limit(env=None) -> int:
    env = os.environ if env is None else env
    try:
        return max(0, int(env.get(LIVE_LIMIT, DEFAULT_LIMIT)))
    except (TypeError, ValueError):
        return DEFAULT_LIMIT


def pr_snapshot(target: str) -> dict:
    """The PR's number, body and head, read once; the body is the criterion provenance."""
    repo, _, number = target.partition("#")
    data = retro._gh_json(
        ["pr", "view", number, "--repo", repo, "--json", "number,body,headRefOid"]
    )
    return {key: data[key] for key in ("number", "body", "headRefOid")}


# Live cases are judged from complete sources, never excerpts, so a case that does not fit is refused.
# Attempt 4 (2026-12-10) refused 4 cases at the 1 MiB retrospective bound whose complete before/after
# sources were 0.94-1.93 MB (verification logs and large modules). Prompts above the dispatcher's argv
# limit now travel by stdin, so the live bound is the widest backend context the fallback can reach;
# a backend whose context is smaller fails that call and the fallback moves on.
LIVE_PROMPT_BYTE_LIMIT = 3 * 1024 * 1024


CLOSING_ISSUE_MARK = "<!-- adjudicator criteria source: closing issue #{number} -->"


def _ref_repo(repository: object, default: str) -> str:
    if not isinstance(repository, dict) or not repository.get("name"):
        return default
    return f"{(repository.get('owner') or {}).get('login', '')}/{repository['name']}"


def closing_issue_body(target: str) -> dict | None:
    """The one same-repo issue this PR closes, with its body; None when there is not exactly one."""
    repo, _, number = target.partition("#")
    data = retro._gh_json(
        ["pr", "view", number, "--repo", repo, "--json", "closingIssuesReferences"]
    )
    refs = [
        ref
        for ref in data.get("closingIssuesReferences") or []
        if _ref_repo(ref.get("repository"), repo).lower() == repo.lower()
    ]
    if len(refs) != 1:
        return None
    issue = retro._gh_json(
        ["issue", "view", str(refs[0]["number"]), "--repo", repo, "--json", "number,body"]
    )
    return {"number": issue["number"], "body": issue.get("body") or ""}


def _criteria_with_closing_issue(
    target: str, body: str, reader: Callable[[str], dict | None] | None
) -> tuple[list[str], str]:
    """The PR body's criteria; when it states none, the closing issue's, appended under a marker.

    The verifier judges a PR against its source issue's acceptance criteria when the PR body
    restates none (attempt 3, 2026-12-10: 3 of the 6 "no explicit acceptance criteria" refusals
    closed exactly one issue that carries them). The combined text becomes the criterion
    provenance, so the certifier re-reads exactly what was judged. No closing issue, or more
    than one, keeps the refusal: a contract is never chosen between candidates or invented.
    """
    try:
        return retro._criterion_texts(body), body
    except ValueError as exc:
        if reader is None or "no explicit acceptance criteria" not in str(exc):
            raise
        issue = reader(target)
        if not issue or not str(issue.get("body") or "").strip():
            raise
    combined = (
        body.rstrip()
        + "\n\n"
        + CLOSING_ISSUE_MARK.format(number=issue["number"])
        + "\n\n"
        + issue["body"]
    )
    return retro._criterion_texts(combined), combined


def _changed_paths(repository: Path, sha: str) -> list[str]:
    parent = retro._local_git(repository, "rev-parse", sha + "^1").decode().strip()
    raw = (
        retro._local_git(
            repository, "diff-tree", "--no-renames", "--name-status", "-r", "-z", parent, sha
        )
        .decode("utf-8")
        .split("\0")
    )
    entries = list(zip(raw[:-1:2], raw[1:-1:2]))
    if any(status not in {"A", "M"} for status, _path in entries):
        raise ValueError("live certification supports add/modify blobs only")
    return [path for _status, path in entries]


def _named_test_commands(criteria: list[str]) -> list[str]:
    """Return explicit test invocations or pytest node IDs, excluding ordinary code spans."""
    commands: list[str] = []
    for criterion in criteria:
        literals = re.findall(r"(?<!`)`([^`\n]+)`(?!`)", criterion)
        for block in re.findall(r"```[^\n]*\n(.*?)```", criterion, re.DOTALL):
            literals.extend(block.splitlines())
        for command in literals:
            command = command.strip()
            try:
                tokens = shlex.split(command)
            except ValueError:
                continue
            if tokens[:2] in (["uv", "run"], ["poetry", "run"], ["pipenv", "run"]):
                tokens = tokens[2:]
            executable = Path(tokens[0]).name if tokens else ""
            invocation = executable == "pytest" or (
                re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", executable)
                and tokens[1:3] in (["-m", "pytest"], ["-m", "unittest"])
            )
            if (invocation or re.fullmatch(r"\S+\.py::\S+", command)) and command not in commands:
                commands.append(command)
    return commands


def _tail(value: object, limit: int) -> str:
    """Keep a valid UTF-8 log suffix within the byte budget, including its marker."""
    if limit <= 0:
        return ""
    text = str(value or "")
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    marker = "[... truncated ...]\n"
    # Prefer useful log bytes when the remaining budget cannot hold a marker and a suffix.
    if limit <= len(marker):
        marker = ""
    suffix = encoded[-(limit - len(marker)) :].decode("utf-8", errors="ignore")
    return marker + suffix


def _actions_log_endpoint(repo: str, details_url: object) -> str | None:
    if not isinstance(details_url, str):
        return None
    match = re.fullmatch(
        rf"https://github\.com/{re.escape(repo)}/actions/runs/\d+/job/(\d+)/?", details_url
    )
    if match is None:
        return None
    return f"https://api.github.com/repos/{repo}/actions/jobs/{match[1]}/logs"


def _github_log_tail(endpoint: str) -> str:
    result = subprocess.run(
        ["gh", "api", endpoint, "--method", "GET"],
        capture_output=True,
        check=True,
        timeout=120,
    )
    return _tail(result.stdout.decode("utf-8", errors="replace"), CHECK_RUN_LOG_TAIL_BYTES)


def _check_run_evidence(
    target: str,
    sha: str,
    reader: Callable[[list[str]], dict],
    log_reader: Callable[[str], str],
) -> list[dict]:
    """Read every exact-SHA check run and only bounded failure output from GitHub."""
    repo, separator, _number = target.partition("#")
    if not separator or repo.count("/") != 1:
        raise ValueError("live execution evidence requires a PR target")
    runs: list[dict] = []
    total: int | None = None
    page = 1
    log_bytes = 0
    while total is None or len(runs) < total:
        endpoint = (
            f"repos/{repo}/commits/{sha}/check-runs?filter=all"
            f"&per_page={CHECK_RUN_PAGE_SIZE}&page={page}"
        )
        response = reader(["api", endpoint])
        page_runs = response.get("check_runs") if isinstance(response, dict) else None
        if not isinstance(page_runs, list):
            raise ValueError("GitHub check-run page is malformed")
        if total is None:
            raw_total = response.get("total_count")
            if type(raw_total) is not int or raw_total < 0:
                raise ValueError("GitHub check-run total is unavailable")
            total = raw_total
        for check in page_runs:
            if not isinstance(check, dict):
                raise ValueError("GitHub check-run entry is malformed")
            if check.get("head_sha") != sha:
                raise ValueError("GitHub check-run revision differs from evaluated commit")
            name = check.get("name")
            conclusion = check.get("conclusion")
            if (
                not isinstance(name, str)
                or not name.strip()
                or not (isinstance(conclusion, str) or conclusion is None)
            ):
                raise ValueError("GitHub check-run lacks name or conclusion")
            api_url = check.get("url")
            if not isinstance(api_url, str) or not api_url.strip():
                check_id = check.get("id")
                if type(check_id) is not int:
                    raise ValueError("GitHub check-run lacks API provenance")
                api_url = f"https://api.github.com/repos/{repo}/check-runs/{check_id}"
            item: dict[str, Any] = {
                "name": name,
                "conclusion": conclusion,
                "sha": sha,
                "api_url": api_url,
            }
            if isinstance(conclusion, str) and conclusion.lower() in FAILED_CHECK_CONCLUSIONS:
                remaining = max(0, EXECUTION_EVIDENCE_BYTES - log_bytes)
                if not remaining:
                    item["log_unavailable"] = "execution evidence budget exhausted"
                    runs.append(item)
                    continue
                # A list entry IS the check-run object the detail endpoint returns, and its head_sha
                # was checked above, so its own details_url needs no second read. Reading the detail
                # anyway cost one REST call per failed check on the owner's shared core quota
                # (2026-12-10: 20 of the adjudicator trial's 140 calls in ten minutes). The detail
                # is read only for an entry that does not carry the URL.
                details_url = check.get("details_url")
                if not isinstance(details_url, str) or not details_url.strip():
                    try:
                        detail = reader(["api", api_url])
                    except (OSError, RuntimeError, subprocess.SubprocessError):
                        item["log_unavailable"] = "check-run detail unavailable"
                        runs.append(item)
                        continue
                    if not isinstance(detail, dict) or detail.get("head_sha") != sha:
                        raise ValueError(
                            "GitHub check-run detail revision differs from evaluated commit"
                        )
                    details_url = detail.get("details_url")
                log_endpoint = _actions_log_endpoint(repo, details_url)
                if log_endpoint is None:
                    item["log_unavailable"] = "Actions job URL unavailable"
                else:
                    item["log_provenance"] = {"api_url": log_endpoint, "sha": sha}
                    if remaining:
                        try:
                            log_tail = _tail(
                                log_reader(log_endpoint), min(remaining, CHECK_RUN_LOG_TAIL_BYTES)
                            )
                        except (OSError, RuntimeError, subprocess.SubprocessError):
                            item["log_unavailable"] = "Actions job log unavailable"
                        else:
                            item["log_tail"] = log_tail
                            log_bytes += len(log_tail.encode("utf-8"))
                    else:
                        item["log_unavailable"] = "execution evidence budget exhausted"
            runs.append(item)
            if total is not None and len(runs) >= total:
                break
        if len(runs) >= total:
            break
        if not page_runs:
            raise ValueError("GitHub check-run pagination ended before total_count")
        page += 1
    return runs


REVIEW_THREADS_MAX = 25
REVIEW_COMMENT_BYTES = 280
PASSING_TEST_LOGS = 3
PASSING_LOG_TAIL_BYTES = 1_536
# A check run whose name says it runs tests; its passing log tail carries the runner's own count.
PASSING_TEST_CHECK = re.compile(r"(?i)(pytest|jest|vitest|unit|tests?\b|verify|shard)")
# Names that match the pattern above but run no tests. Attempt 3 (2026-12-10) picked "Test job
# creation" 95 times and "Verify secrets available" 51 times out of 214 picks, and a reusable-CI
# "logs summary" job 6 times, while the pytest shards were never chosen.
PASSING_TEST_NOT_A_RUNNER = re.compile(
    r"(?i)(job creation|secrets|summary|select reusable|validate inputs|lint|typecheck|format"
    r"|signature|mark agent|sync\b)"
)
# Names that name the runner itself, ranked ahead of a bare "tests"/"shard" match.
PASSING_TEST_RUNNER = re.compile(r"(?i)(pytest|jest|vitest|verify\.py|python 3\.\d+)")
# What the system cannot supply, stated in the packet so its absence is not read as a gap.
EVIDENCE_LIMITS = (
    "No agent-local transcript is retained: a deliberate-break run, a local pytest run or a replay "
    "done in the agent's own sandbox exists only as the PR body's claim. Judge such a criterion "
    "from the merged diff (the test exists and asserts what the break would remove) and from the "
    "exact-SHA check runs; the missing transcript alone is not an evidence gap.",
    "Check runs are the exact-SHA GitHub check runs; passing_test_logs carries the tail of up to "
    f"{PASSING_TEST_LOGS} passing test jobs, failed checks carry their own log tail.",
    "review_state is the PR's review threads and reviews as GitHub held them when read.",
)
REVIEW_STATE_QUERY = (
    """query($owner:String!,$name:String!,$n:Int!){repository(owner:$owner,name:$name){
  pullRequest(number:$n){reviewDecision
    reviews(last:20){nodes{state author{login}}}
    reviewThreads(first:%d){totalCount nodes{isResolved isOutdated path
      comments(first:1){nodes{author{login} body}}}}}}}""" % REVIEW_THREADS_MAX
)


def _review_state(target: str, reader: Callable[[list[str]], dict]) -> dict:
    """Review threads and reviews of the PR, bounded; a failed read is stated, never guessed."""
    repo, _, number = target.partition("#")
    owner, _, name = repo.partition("/")
    try:
        doc = reader(
            [
                "api",
                "graphql",
                "-f",
                "query=" + REVIEW_STATE_QUERY,
                "-f",
                "owner=" + owner,
                "-f",
                "name=" + name,
                "-F",
                "n=" + number,
            ]
        )
        pr = doc["data"]["repository"]["pullRequest"]
        threads = pr["reviewThreads"]
        nodes = threads["nodes"]
        reviews = pr["reviews"]["nodes"]
        if not isinstance(nodes, list) or not isinstance(reviews, list):
            raise ValueError("malformed review state")
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        TypeError,
        subprocess.SubprocessError,
    ) as exc:
        return {"unavailable": f"review state unreadable: {type(exc).__name__}"}
    out_threads = []
    for node in nodes:
        first = ((node.get("comments") or {}).get("nodes") or [{}])[0] or {}
        out_threads.append(
            {
                "resolved": node.get("isResolved"),
                "outdated": node.get("isOutdated"),
                "path": node.get("path"),
                "author": (first.get("author") or {}).get("login"),
                "first_comment": _tail(first.get("body"), REVIEW_COMMENT_BYTES),
            }
        )
    total = threads.get("totalCount")
    return {
        "review_decision": pr.get("reviewDecision"),
        "reviews": [
            {"state": r.get("state"), "author": (r.get("author") or {}).get("login")}
            for r in reviews
            if isinstance(r, dict)
        ],
        "threads_total": total,
        "threads_unresolved": sum(1 for t in out_threads if t["resolved"] is False),
        "threads_shown": len(out_threads),
        "threads": out_threads,
    }


def _passing_test_checks(check_runs: list[dict]) -> list[dict]:
    """Successful checks that run tests, runner-named ones first, original order kept within a rank."""
    ranked = []
    for index, check in enumerate(check_runs):
        name = str(check.get("name") or "")
        if str(check.get("conclusion") or "").lower() != "success":
            continue
        if not PASSING_TEST_CHECK.search(name) or PASSING_TEST_NOT_A_RUNNER.search(name):
            continue
        ranked.append((0 if PASSING_TEST_RUNNER.search(name) else 1, index, check))
    return [check for _rank, _index, check in sorted(ranked, key=lambda item: item[:2])]


def _passing_test_logs(
    target: str,
    sha: str,
    check_runs: list[dict],
    reader: Callable[[list[str]], dict],
    log_reader: Callable[[str], str],
) -> list[dict]:
    """Tails of up to PASSING_TEST_LOGS successful test-job logs at the exact SHA."""
    repo = target.partition("#")[0]
    out: list[dict] = []
    for check in _passing_test_checks(check_runs):
        if len(out) >= PASSING_TEST_LOGS:
            break
        item: dict[str, Any] = {"name": check["name"], "sha": sha}
        try:
            detail = reader(["api", str(check.get("api_url"))])
            if not isinstance(detail, dict) or detail.get("head_sha") != sha:
                raise ValueError("check-run detail revision differs from evaluated commit")
            endpoint = _actions_log_endpoint(repo, detail.get("details_url"))
            if endpoint is None:
                continue  # not an Actions job: no log to read
            item["log_provenance"] = {"api_url": endpoint, "sha": sha}
            item["log_tail"] = _tail(log_reader(endpoint), PASSING_LOG_TAIL_BYTES)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            item["log_unavailable"] = "passing test log unreadable"
        out.append(item)
    return out


def _runtime_ac_gate_runs(events: list[dict]) -> list[dict]:
    """Executed PRE-merge runtime-AC gate runs at the exact head (post-merge rechecks are the
    truth label and live under another payload key, so they can never appear here)."""
    out = []
    for event in events:
        if event.get("gate_status") != "executed":
            continue
        out.append(
            {
                "event_id": event.get("event_id"),
                "verifier_verdict": event.get("verifier_verdict"),
                "terminal_reason": event.get("terminal_reason"),
                "commands": [
                    {
                        key: audit.get(key)
                        for key in ("command", "status", "returncode", "type", "passing_named_test")
                        if key in audit
                    }
                    for audit in event.get("audit_evidence") or []
                    if isinstance(audit, dict)
                ][:12],
            }
        )
    return out[:3]


def _runtime_events_for_sha(target: str, sha: str) -> list[dict]:
    """Read matching completion events without the reporting API's global 1,000-row window."""
    events = []
    with feedback._conn() as conn:
        rows = conn.execute(
            "SELECT event_id,payload_json FROM completion_events "
            "WHERE producer='runtime_ac_gate' ORDER BY updated_ts DESC,event_id DESC"
        )
        for event_id, raw in rows:
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                continue
            gate = payload.get("runtime_ac_gate") if isinstance(payload, dict) else None
            if (
                isinstance(gate, dict)
                and gate.get("target") == target
                and gate.get("observed_head_sha") == sha
            ):
                events.append({**gate, "event_id": event_id, "producer": "runtime_ac_gate"})
    return events


def _command_result(command: str, events: list[dict], target: str, sha: str) -> dict | None:
    """Find the newest exact-head runtime-AC result for a documented command."""
    for event in events:
        if event.get("target") != target or event.get("observed_head_sha") != sha:
            continue
        for audit in event.get("audit_evidence") or []:
            observed = audit.get("command") if isinstance(audit, dict) else None
            if not isinstance(observed, str):
                continue
            if not _same_named_test_command(command, observed):
                continue
            return {
                "command": command,
                "status": audit.get("status"),
                "returncode": audit.get("returncode"),
                "event_id": event.get("event_id"),
                "producer": "runtime_ac_gate",
                "target": target,
                "sha": sha,
            }
    return None


def _same_named_test_command(command: str, observed: str) -> bool:
    """Match a documented command exactly, or a bare node as pytest's sole test target."""
    if observed.strip() == command:
        return True
    if any(char.isspace() for char in command):
        return False
    try:
        tokens = shlex.split(observed)
    except ValueError:
        return False
    try:
        pytest_at = tokens.index("pytest")
    except ValueError:
        return False
    return tokens[:pytest_at] in (
        [],
        ["python"],
        ["python3"],
        ["python", "-m"],
        ["python3", "-m"],
    ) and tokens[pytest_at + 1 :] == [command]


def _execution_evidence(
    row: dict,
    sha: str,
    criteria: list[str],
    *,
    body: str | None = None,
    github_reader: Callable[[list[str]], dict] | None = None,
    runtime_events_reader: Callable[[], list[dict]] | None = None,
    log_reader: Callable[[str], str] | None = None,
    run_time_evidence: bool | None = None,
) -> dict:
    """Attach live execution facts while preserving explicit UNKNOWNs for absent named tests.

    `run_time_evidence` (default: on for real GitHub reads, off for an injected reader unless asked,
    off under `ORCH_ADJUDICATOR_RUN_TIME_EVIDENCE=0`) adds passing test-job log tails, recorded
    pre-merge runtime-AC gate runs, the review state and the stated evidence limits.
    """
    if run_time_evidence is None:
        run_time_evidence = github_reader is None and run_time_evidence_enabled()
    github_reader = retro._gh_json if github_reader is None else github_reader
    log_reader = _github_log_tail if log_reader is None else log_reader
    target = str(row.get("target") or "")
    commands = _named_test_commands([body] if body is not None else criteria)
    events = []
    if commands or run_time_evidence:
        events = (
            _runtime_events_for_sha(target, sha)
            if runtime_events_reader is None
            else runtime_events_reader()
        )
    if not isinstance(events, list):
        raise ValueError("runtime-AC event reader returned malformed evidence")
    command_results = []
    unknowns = []
    for command in commands:
        result = _command_result(command, events, target, sha)
        if result is None:
            unknowns.append(command)
        else:
            command_results.append(result)
    check_runs = _check_run_evidence(target, sha, github_reader, log_reader)
    evidence = {
        "evaluated_sha": sha,
        "runtime_ac_provenance": {
            "producer": "runtime_ac_gate",
            "target": target,
            "sha": sha,
            "source": "completion_events",
        },
        "check_runs": check_runs,
        "runtime_ac_command_results": command_results,
        "unknowns": unknowns,
    }
    if run_time_evidence:
        # Run-time evidence the criteria ask for (attempt 3, 2026-12-10): 26 of 47 attempt-2
        # decisions were needs_more_evidence for lack of exactly these.
        evidence["passing_test_logs"] = _passing_test_logs(
            target, sha, check_runs, github_reader, log_reader
        )
        evidence["runtime_ac_gate_runs"] = _runtime_ac_gate_runs(events)
        evidence["review_state"] = _review_state(target, github_reader)
        evidence["evidence_limits"] = list(EVIDENCE_LIMITS)
    return evidence


def certify(
    row: dict,
    repository: Path,
    snapshot: dict,
    *,
    github_reader: Callable[[list[str]], dict] | None = None,
    runtime_events_reader: Callable[[], list[dict]] | None = None,
    log_reader: Callable[[str], str] | None = None,
    run_time_evidence: bool | None = None,
    issue_reader: Callable[[str], dict | None] | None = None,
) -> roles.CollectedAdjudicationCase:
    """Certify a live case deterministically: every changed path, every criterion to the diff.

    No judgement is made about which file proves which criterion — the role sees the whole diff
    for every criterion, and the mapping says so. Everything else is the native cohort's own
    certifier, `adjudicator_retro.qualify_collected_case`, which raises on any inventory,
    provenance or snapshot mismatch; that ValueError is the `uncertified` reason.
    """
    sha = retro._case_evaluated_sha(row)
    if sha is None:
        raise ValueError("dispute carries no exact evaluated commit")
    body = snapshot.get("body")
    if not isinstance(body, str) or not body.strip():
        raise ValueError("PR body unavailable for criterion provenance")
    paths = _changed_paths(repository, sha)
    if not paths:
        raise ValueError("merged commit changes no add/modify blobs")
    if issue_reader is None and github_reader is None:
        issue_reader = closing_issue_body
    criteria, body = _criteria_with_closing_issue(str(row.get("target")), body, issue_reader)
    snapshot = {**snapshot, "body": body}
    packet = row.get("packet")
    ground_truth = packet.get("ground_truth_evidence") if isinstance(packet, dict) else None
    if not isinstance(ground_truth, dict):
        raise ValueError("live case packet lacks ground-truth evidence")
    ground_truth["live_execution_evidence"] = _execution_evidence(
        row,
        sha,
        criteria,
        body=body,
        github_reader=github_reader,
        runtime_events_reader=runtime_events_reader,
        log_reader=log_reader,
        run_time_evidence=run_time_evidence,
    )
    row["collection_requirements"] = {
        "source_paths": paths,
        "acceptance": [
            {"criterion": text, "location": f"git-path:{path}"}
            for text in criteria
            for path in paths
        ],
    }
    row["inventory_provenance"] = {
        "source_criterion_tasks": body,
        "pr_body_sha256": hashlib.sha256(body.encode()).hexdigest(),
    }
    parent = retro._local_git(repository, "rev-parse", sha + "^1").decode().strip()
    qualification = {
        "comparison_base": parent,
        "snapshot": {key: snapshot[key] for key in ("number", "headRefOid", "body")},
        "criterion_mapping": [
            {
                "criterion": text,
                "evidence_locations": [f"git-path:{path}" for path in paths],
                "unknowns": [],
            }
            for text in criteria
        ],
    }
    return retro.qualify_collected_case(
        row,
        repository,
        qualification,
        byte_limit=LIVE_PROMPT_BYTE_LIMIT,
        prompt_byte_limit=LIVE_PROMPT_BYTE_LIMIT,
    )


def _load_rows(path: Path, db: Path | None = None) -> list[dict]:
    """Recover missing report rows from the advice receipts, without dispatch or Brain writes.

    The event is committed before the report is replaced. A crash in that interval must not
    leave an advice permanently excluded from selection but absent from the live M2 sample.
    Existing detailed advice rows are retained; receipts replace only missing or unfinished rows.
    """
    report = json.loads(path.read_text()) if path.exists() else {}
    rows = report.get("rows") if isinstance(report, dict) else None
    rows = [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    by_case = {row.get("case_id"): index for index, row in enumerate(rows)}
    with sqlite3.connect(f"file:{(db or feedback.DB_PATH).resolve()}?mode=ro", uri=True) as conn:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='completion_events'"
        ).fetchone():
            return rows
        events = conn.execute(
            "SELECT event_id,run_id,payload_json,created_ts FROM completion_events "
            "WHERE producer=? AND phase=? AND event_type='role' AND status='recorded' "
            "AND validation_status!='rejected' ORDER BY created_ts,event_id",
            (retro.LIVE_ADVICE_PRODUCER, retro.LIVE_ADVICE_PHASE),
        ).fetchall()
        for event_id, event_run, payload, created in events:
            try:
                advice = json.loads(payload).get("live_shadow")
            except (ValueError, AttributeError, TypeError):
                continue
            if not isinstance(advice, dict):
                continue
            case_id = advice.get("case_id")
            sha = advice.get("evaluated_sha")
            if (
                not isinstance(case_id, str)
                or re.fullmatch(r"[0-9a-f]{64}", case_id) is None
                or event_run != f"adjudicator-live:{case_id}"
                or not isinstance(sha, str)
                or re.fullmatch(r"[0-9a-f]{40}", sha) is None
                or not isinstance(advice.get("run_id"), str)
                or not isinstance(advice.get("target"), str)
                or advice.get("decision")
                not in ("uphold_blocker", "reject_blocker", "needs_more_evidence")
            ):
                continue
            original = conn.execute(
                "SELECT target FROM runs WHERE run_id=?", (advice["run_id"],)
            ).fetchone()
            if original is None or original[0] != advice["target"]:
                continue
            index = by_case.get(case_id)
            if index is not None and "proposal" in rows[index]:
                continue
            recovered = {
                **advice,
                "source": "live",
                "attempted_at": created,
                "advice_event": event_id,
                "proposal": {"decision": advice["decision"]},
                "certification": {
                    "status": "certified",
                    "evaluated_sha": sha,
                    "recovered_from_event": event_id,
                },
            }
            if index is None:
                by_case[case_id] = len(rows)
                rows.append(recovered)
            else:
                rows[index] = recovered
    return rows


MAX_ATTEMPTS = (
    3  # a case whose provisioning or role run failed is retried on later runs, this many in all
)


# A refusal caused by the lookup defect fixed 2026-11-18 (adjudicator_retro._terminal_finding_comment), not
# by the case: 57 of 90 cases carried it, 29 of them already with a durability truth. Such a row is retried
# (within MAX_ATTEMPTS) instead of being final, or the fix could never reach the cases it was made for.
# 2026-12-07: a failed GitHub read is not the case either. A sandbox replay of 96 disputes ran the REST
# budget out and 58 were refused "merged PR diff patch unavailable" (gh exit 1, rate limit); in
# production the same refusal was final. A read that fails for a reason the case owns (a diff too
# large to serve) still ends at MAX_ATTEMPTS.
RETRYABLE_REFUSALS = frozenset(
    {
        "merge-bound verifier finding comment unavailable",
        "merged PR diff patch unavailable",
        "GitHub check-run total is unavailable",
    }
)


# An attempt whose every backend failed for the MACHINE's reason (a capacity hold, a refused prompt
# transport, the provider's own limit refusal) or that found no backend with capacity says nothing
# about the case, so it does not spend one of MAX_ATTEMPTS. In attempt 5 (2026-12-10) 12 of 92
# certified cases ended with no decision, every one on such failures: gemini and codex held, claude at
# its weekly limit, cursor refusing an argv prompt. A hold can last a week, and the live run is daily,
# so three runs inside one hold closed a case for good. Those attempts are bounded on their own
# counter: a machine that never recovers still ends the case, after a week of daily runs.
MAX_ENVIRONMENT_FAILURES = 7
NO_CAPACITY_ERROR = "no eligible backend has capacity for the adjudicator role"


def environment_only_failure(row: dict) -> bool:
    """Whether this attempt failed only for the machine's reason: certified, no proposal, no
    exception, and either no backend had capacity or every backend tried failed environmentally."""
    if "proposal" in row or row.get("error"):
        return False
    if (row.get("certification") or {}).get("status") != "certified":
        return False
    attempts = row.get("fallback_attempts") or []
    if attempts:
        return all(attempt.get("environment") is True for attempt in attempts)
    return list(row.get("errors") or []) == [NO_CAPACITY_ERROR]


def case_attempts(row: dict) -> int:
    """Attempts that spoke about the case: all attempts less the environment-only ones."""
    return int(row.get("attempts") or 1) - int(row.get("environment_failures") or 0)


def _final(row: dict) -> bool:
    """A row later runs must not retry: advised, refused at certification, or out of attempts."""
    if case_attempts(row) >= MAX_ATTEMPTS:
        return True
    if int(row.get("environment_failures") or 0) >= MAX_ENVIRONMENT_FAILURES:
        return True
    cert = row.get("certification") or {}
    if "proposal" in row:
        return True
    if cert.get("status") == "uncertified":
        return str(cert.get("reason") or "") not in RETRYABLE_REFUSALS
    return False


def run_live(
    *,
    limit: int | None = None,
    dispatch: bool = True,
    db: Path | None = None,
    path: Path | None = None,
    now: int | None = None,
    env=None,
    evidence_reader: Callable[[dict], dict] | None = None,
    runner: Callable[..., dict] | None = None,
    provider: Callable[[str, str], Any] | None = None,
    snapshot_reader: Callable[[str], dict] | None = None,
    github_reader: Callable[[list[str]], dict] | None = None,
    timeout: int = retro.DISPATCH_TIMEOUT_S,
) -> dict:
    """One bounded live pass; idempotent per dispute (case id = run + both verdicts)."""
    env = os.environ if env is None else env
    now = int(time.time()) if now is None else now
    path = path or report_path()
    if not enabled(env):
        return {"disabled": True, "attempted": 0, "advised": 0, "uncertified": 0}
    limit = configured_limit(env) if limit is None else max(0, limit)
    reader = evidence_reader or retro.fetch_evidence
    runner = runner or roles.run_adjudicator_agent
    provider = provider or _exact_head_checkout
    snapshot_reader = snapshot_reader or pr_snapshot
    with _report_writer_lock(path) as acquired:
        if not acquired:
            return {
                "disabled": False,
                "busy": True,
                "attempted": 0,
                "advised": 0,
                "uncertified": 0,
            }
        rows = _load_rows(path, db)
        population = retro.disputes(db=db, now=now)
        # Persist legacy advice even when this cohort has retired. These receipts recover the
        # measured sample after report loss; backfilling them never dispatches another role run.
        _backfill_advice_events(rows, db)
        # Retirement stops dispatch while later durability can still drain through reconciliation.
        summary = _grade_and_write(rows, db, path, now=now, population=len(population))
        report = json.loads(path.read_text())
        if report.get("retirement"):
            return {
                "disabled": False,
                "retired": True,
                "attempted": 0,
                "advised": 0,
                "uncertified": 0,
                "summary": summary,
                "rows": rows,
            }
        # "Advised" has ONE record, the Brain's `live_shadow_advice` event, which `live_disputes`
        # excludes by target, including saved advice backfilled above. A saved proposal in the
        # report file also excludes its target while receipt backfill is failing.
        settled = {
            str(row["case_id"])
            for row in rows
            if row.get("case_id") and _final(row) and "proposal" not in row
        }
        advised_targets = {
            str(row["target"])
            for row in rows
            if "proposal" in row
            and not (row.get("certification") or {}).get("recovered_from_event")
            and row.get("target")
        }
        retrying = {row.get("case_id"): row for row in rows if not _final(row)}
        attempted = advised = uncertified = 0
        candidates = [
            dispute
            for dispute in retro.live_disputes(limit=None, db=db, now=now, exclude_case_ids=settled)
            if dispute["target"] not in advised_targets
        ]
        # Cases whose durability is already known first (stable within each group): only they can be graded
        # now. Newest-first spent the daily cap on cases that could not be graded yet (Orchestrator#1377).
        candidates.sort(key=lambda dispute: retro.later_truth(dispute) not in {"PASS", "FAIL"})
        for dispute in candidates[:limit]:
            case_id = retro._case_id(dispute)
            attempted += 1
            earlier = retrying.pop(case_id, None)
            if earlier is not None:
                rows.remove(earlier)
            entry: dict[str, Any] = {
                **retro._case_identity(dispute),
                "case_id": case_id,
                "target": dispute["target"],
                "source": "live",
                "attempted_at": now,
                "first_attempted_at": (
                    earlier.get("first_attempted_at", earlier.get("attempted_at"))
                    if earlier
                    else now
                ),
                "attempts": int(earlier.get("attempts") or 1) + 1 if earlier else 1,
                "later_truth": retro.later_truth(dispute),
                "merge_rule_verdict": (
                    ("PASS" if dispute["merged"] else "FAIL")
                    if dispute["merged"] is not None
                    else None
                ),
                "cost_usd": None,
                "dispatch_timeout_s": timeout,
            }
            try:
                entry["packet"] = retro.build_packet(dispute, reader(dispute))
                sha = retro._case_evaluated_sha(entry)
                if sha is None:
                    raise ValueError("dispute carries no exact evaluated commit")
                with provider(dispute["target"], sha) as repository:
                    repository = Path(repository)
                    case = certify(
                        entry,
                        repository,
                        snapshot_reader(dispute["target"]),
                        github_reader=github_reader,
                    )
                    entry["certification"] = {
                        "status": "certified",
                        "evaluated_sha": sha,
                        "paths": entry["collection_requirements"]["source_paths"],
                    }
                    # The persisted packet is the CERTIFIED one (metadata_only False, collected
                    # evidence, qualification), so the retrospective's evidence floor, which
                    # demotes metadata-only rows to needs_more_evidence, does not apply to a live
                    # row; the raw merged-PR packet is kept beside it for provenance.
                    entry["raw_packet"] = entry["packet"]
                    entry["packet"] = roles._collected_snapshot(case)
                    if dispatch:
                        result = runner(
                            case=case,
                            dispatch=True,
                            source="live",
                            cwd=str(repository),
                            timeout=timeout,
                        )
                        entry.update(
                            {
                                key: result.get(key)
                                for key in (
                                    "role_run_id",
                                    "backend_run_id",
                                    "backend",
                                    "errors",
                                    "role_record_error",
                                    "role_record",
                                    "fallback_attempts",
                                )
                            }
                        )
                        if result.get("proposal") and not result.get("errors"):
                            entry["decision"] = result["proposal"]["decision"]
                            entry["proposal"] = result["proposal"]
                            entry["disposition"] = (result.get("advisory_plan") or {}).get(
                                "decision", entry["decision"]
                            )
                            entry["shadow_verdict"] = retro._shadow_verdict_for_row(entry)
                            advised += 1
                        try:
                            entry["cost_usd"] = retro.measured_cost(
                                result.get("backend_run_id"), db
                            )
                        except (
                            OSError,
                            ValueError,
                            KeyError,
                            TypeError,
                            RuntimeError,
                            sqlite3.Error,
                        ):  # a Brain read fault must not lose a paid proposal (adjudicator_retro.run does the same)
                            entry["cost_usd"] = None
                        if "proposal" in entry:
                            _record_advice_event(entry, db)
            except (ValueError, KeyError, TypeError) as exc:
                if "certification" in entry:
                    entry["error"] = str(exc)[:300]  # the role run failed after certification
                else:
                    entry["certification"] = {"status": "uncertified", "reason": str(exc)[:300]}
                    uncertified += 1
            except (OSError, RuntimeError, subprocess.CalledProcessError) as exc:
                # Provisioning, an evidence read or the role run failed, not the case: the row is
                # kept with its error and retried by later runs until MAX_ATTEMPTS, then it is final.
                entry["error"] = str(exc)[:300]
            entry["environment_failures"] = int(
                (earlier or {}).get("environment_failures") or 0
            ) + int(environment_only_failure(entry))
            rows.append(entry)
        # Grade every live row against later truth and write the live report. NOT the retrospective's
        # persistence: `adjudicator_retro._row_metadata_only` treats any serialized qualification as
        # metadata-only on purpose (a JSON flag cannot prove collector issuance for the retro's own
        # report), so its writer would demote every live decision to needs_more_evidence. A live row
        # was decided on a case certified IN THIS PROCESS at dispatch time; this module records that
        # fact itself (`certification`), grades the advice itself, and labels the number `live`.
        summary = _grade_and_write(
            rows,
            db,
            path,
            now=now,
            population=len(population),
        )
        return {
            "disabled": False,
            "attempted": attempted,
            "advised": advised,
            "uncertified": uncertified,
            "population": len(population),
            "summary": summary,
            "rows": rows,
        }


def _advice_payload(row: dict) -> dict:
    return {
        "live_shadow": {
            "case_id": row.get("case_id"),
            "run_id": row.get("run_id"),
            "target": row.get("target"),
            "decision": row.get("decision"),
            "disposition": row.get("disposition"),
            "backend": row.get("backend"),
            "backend_run_id": row.get("backend_run_id"),
            "cost_usd": row.get("cost_usd"),
            "merge_rule_verdict": row.get("merge_rule_verdict"),
            "evaluated_sha": (row.get("certification") or {}).get("evaluated_sha"),
        }
    }


def _record_advice_event(row: dict, db: Path | None) -> None:
    """Persist one advice as a completion event in the Brain. Shadow only: no outcome is touched.

    The event's run id is synthetic (`adjudicator-live:<case>`), never the disputed run's, so the
    event cannot become that run's latest completion event or adopt its influence edges.
    """
    kwargs: dict[str, Any] = dict(
        event_type="role",
        phase=retro.LIVE_ADVICE_PHASE,
        producer=retro.LIVE_ADVICE_PRODUCER,
        status="recorded",
        payload=_advice_payload(row),
    )
    run_id = f"adjudicator-live:{row['case_id']}"
    try:
        if db is None or Path(db).resolve() == Path(feedback.DB_PATH).resolve():
            row["advice_event"] = feedback.record_completion_event(run_id, **kwargs)["event_id"]
        else:
            import sqlite3

            with sqlite3.connect(str(db)) as conn:
                row["advice_event"] = feedback._record_completion_event_in_conn(
                    conn, run_id, **kwargs
                )["event_id"]
        row.pop("advice_event_error", None)
    except Exception as exc:  # noqa: BLE001 - a Brain fault must not lose the saved advice
        row["advice_event_error"] = str(exc)[:300]


def _backfill_advice_events(rows: list[dict], db: Path | None) -> None:
    try:
        with sqlite3.connect(
            f"file:{(db or feedback.DB_PATH).resolve()}?mode=ro", uri=True
        ) as conn:
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='completion_events'"
            ).fetchone():
                recorded: set[str] = set()
            else:
                recorded = {
                    run_id
                    for (run_id,) in conn.execute(
                        "SELECT run_id FROM completion_events WHERE producer=? AND phase=? "
                        "AND validation_status!='rejected'",
                        (retro.LIVE_ADVICE_PRODUCER, retro.LIVE_ADVICE_PHASE),
                    )
                }
    except Exception:  # noqa: BLE001 - an unreadable Brain is reported by the selection below
        return
    for row in rows:
        case_id = row.get("case_id")
        receipt = f"adjudicator-live:{case_id}"
        if "proposal" in row and isinstance(case_id, str) and receipt not in recorded:
            _record_advice_event(row, db)
            if "advice_event" in row and "advice_event_error" not in row:
                recorded.add(receipt)


# A merged PR that changed nothing but an agent's bootstrap marker (`agents/<agent>-<issue>.md`, HTML
# comments only) delivered none of its issue's work, so a verifier blocker saying so is right by
# construction. Durability cannot see that: nothing can break when nothing changed, and the sweep labels
# such a merge `durable`. Measured 2026-12-09 on the production live report: 10 of the 21 PASS-truth
# disputes the adjudicator upheld were exactly this (e.g. Orchestrator#1212, "changed only a single
# 63-byte bootstrap run-ID comment"), so about half of its "false holds" were right answers graded by
# a label that measures a different question. For THIS shadow grading only (outcomes are not touched,
# so route learning is unchanged), such a row's truth is FAIL with `truth_basis` saying why and
# `durability_truth` keeping the sweep's label. A row whose changed files cannot be read stays as the
# sweep labelled it: unknown is never relabelled.
BOOTSTRAP_MARKER_PATH = re.compile(r"agents/[a-z][a-z0-9_-]*-\d+\.md")
BOOTSTRAP_MARKER_TEXT = re.compile(r"\s*(?:<!--.*?-->\s*)*", re.DOTALL)
SCAFFOLD_TRUTH_BASIS = "scaffold_only_merge"
ACCEPTANCE_TRUTH_BASIS = "runtime_ac_post_merge"
DURABILITY_FAIL_TRUTH_BASIS = "durability_broke_later"
TRUTH_SWITCH = "ORCH_ADJUDICATOR_TRUTH"
RUN_TIME_EVIDENCE_SWITCH = "ORCH_ADJUDICATOR_RUN_TIME_EVIDENCE"
POST_MERGE_PHASE = "post_merge_recheck"


def scaffold_only_merge(row: dict) -> bool | None:
    """True when every changed path is a bootstrap marker holding only HTML comments; None if unknown."""
    packet = row.get("packet")
    packet = packet if isinstance(packet, dict) else {}
    ground = packet.get("ground_truth_evidence")
    ground = ground if isinstance(ground, dict) else {}
    paths = (row.get("collection_requirements") or {}).get("source_paths") or (
        row.get("certification") or {}
    ).get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        return None
    if not all(BOOTSTRAP_MARKER_PATH.fullmatch(path) for path in paths):
        return False
    collected = ground.get("collected_evidence")
    sources = collected.get("sources") if isinstance(collected, dict) else None
    texts: dict[str, str] = {
        record["path"]: record["bytes_utf8"]
        for record in sources or []
        if isinstance(record, dict)
        and isinstance(record.get("path"), str)
        and isinstance(record.get("bytes_utf8"), str)
    }
    if any(path in texts for path in paths):
        return all(
            path in texts and BOOTSTRAP_MARKER_TEXT.fullmatch(texts[path]) is not None
            for path in paths
        )
    raw = row.get("raw_packet")
    raw = raw if isinstance(raw, dict) else {}
    diff = ground.get("diff_summary") or (raw.get("ground_truth_evidence") or {}).get(
        "diff_summary"
    )
    if (
        isinstance(diff, list)
        and diff
        and all(
            isinstance(item, dict)
            and int(item.get("additions") or 0) + int(item.get("deletions") or 0) <= 2
            for item in diff
        )
    ):
        return True
    return None


def run_time_evidence_enabled(env=None) -> bool:
    env = os.environ if env is None else env
    return str(env.get(RUN_TIME_EVIDENCE_SWITCH) or "").strip().lower() not in OFF_WORDS


# FAIL truth counts only a failure VISIBLE AT MERGE TIME (owner decision, 2026-12-10 ~19:45Z). The role
# judges a dispute from the PR as merged; a merge that broke later through lines the PR never wrote is
# no evidence about that judgment. Attempt 4 measured it: 7 of 18 broke_later FAIL rows were judged PASS,
# and a later repair elsewhere cannot tell a wrong judgment from a right one. So a durability FAIL is
# graded only when the PR that STATES it repairs this merge (durability_sweep's note) changes lines this
# merge wrote: `git blame` at the repair's parent, over each line the repair removes or changes (for a
# pure insertion, the lines on either side), attributes the line to a commit of the reviewed merge
# (squash commit, or the commits a merge commit brought in). A runtime-AC FAIL right after the merge is
# visible by construction, as is the scaffold rule's FAIL (the diff itself delivered nothing). Any other
# durability FAIL class (reverted, reopened, abandoned, reworked) names no repair of the reviewed lines
# and is not graded. Unknown visibility is not graded and is retried at the next grading; it is never
# FAIL. `ORCH_ADJUDICATOR_TRUTH=acceptance` is the switch back.
VISIBLE_TRUTH_MODE = "visible"
# A repair the sweep found is stated or same-issue (durability_sweep, 2026-12-12); both name the PR.
STATED_REPAIR_NOTE = re.compile(
    r"later fix PR #(\d+) (?:states it repairs this change|closes the same issue #\d+ and changes lines)"
)
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+")


def _git(clone: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(clone), *args], capture_output=True, text=True)


def _have_commit(clone: Path, sha: str) -> bool:
    return _git(clone, "cat-file", "-e", f"{sha}^{{commit}}").returncode == 0


def _ensure_commit(clone: Path, sha: str) -> bool:
    if not _have_commit(clone, sha):
        _git(clone, "fetch", "-q", "origin", sha)  # never given a timeout: a killed fetch corrupts
    return _have_commit(clone, sha)


def repair_touches_reviewed_lines(clone: Path, reviewed_merge: str, repair_merge: str) -> dict:
    """Does the repair merge change lines the reviewed merge wrote? Local git only."""
    brought = _git(clone, "rev-list", f"{reviewed_merge}^1..{reviewed_merge}")
    if brought.returncode:
        raise RuntimeError(
            f"cannot list the reviewed merge's commits: {brought.stderr.strip()[:200]}"
        )
    reviewed = set(brought.stdout.split())
    diff = _git(clone, "diff", "-U0", "--no-renames", f"{repair_merge}^1", repair_merge)
    if diff.returncode:
        raise RuntimeError(f"cannot diff the repair merge: {diff.stderr.strip()[:200]}")
    path: str | None = None
    hits: list[str] = []
    checked = 0
    for line in diff.stdout.splitlines():
        if line.startswith("--- "):
            path = None if line[4:] == "/dev/null" else line[6:]
            continue
        hunk = _HUNK.match(line)
        if not hunk or path is None:
            continue
        start, count = int(hunk[1]), int(hunk[2]) if hunk[2] is not None else 1
        # A pure insertion (`-start,0`) goes after old line `start`: judge it by its neighbours.
        span = (start, start + count - 1) if count else (max(start, 1), start + 1)
        blame = _git(
            clone,
            "blame",
            "-l",
            "-s",
            "-L",
            f"{span[0]},{span[1]}",
            f"{repair_merge}^1",
            "--",
            path,
        )
        if blame.returncode and count == 0:  # the line after an insertion at end of file
            blame = _git(
                clone,
                "blame",
                "-l",
                "-s",
                "-L",
                f"{span[0]},{span[0]}",
                f"{repair_merge}^1",
                "--",
                path,
            )
        for offset, text in enumerate(blame.stdout.splitlines() if not blame.returncode else []):
            checked += 1
            if text.split(" ", 1)[0].lstrip("^") in reviewed:
                hits.append(f"{path}:{span[0] + offset}")
    return {"visible": bool(hits), "hits": hits[:5], "lines_checked": checked}


def _repair_merge_sha(repo: str, number: int) -> str | None:
    found = subprocess.run(
        ["gh", "pr", "view", str(number), "-R", repo, "--json", "mergeCommit,state"],
        capture_output=True,
        text=True,
    )
    if found.returncode:
        return None
    data = json.loads(found.stdout or "{}")
    oid = (data.get("mergeCommit") or {}).get("oid")
    return oid if data.get("state") == "MERGED" and isinstance(oid, str) else None


def resolve_fail_visibility(
    rows: list[dict],
    db: Path | None = None,
    *,
    repair_merge_sha: Callable[[str, int], str | None] | None = None,
    clone_for: Callable[[str], Path] | None = None,
) -> None:
    """Annotate each durability-FAIL row with `fail_visibility`; a settled answer is kept, unknown retried."""
    repair_merge_sha = repair_merge_sha or _repair_merge_sha
    if clone_for is None:
        import provision

        clone_for = provision.canonical_path
    todo = [
        r
        for r in rows
        if r.get("run_id")
        and r.get("decision") in {"uphold_blocker", "reject_blocker"}
        and "visible" not in (r.get("fail_visibility") or {})
        and (r.get("durability_truth") if "durability_truth" in r else r.get("later_truth"))
        == "FAIL"
    ]
    if not todo:
        return
    try:
        conn = sqlite3.connect(f"file:{(db or feedback.DB_PATH).resolve()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        for row in todo:
            row["fail_visibility"] = {"unknown": f"outcomes unreadable: {exc}"}
        return
    with conn:
        for row in todo:
            row["fail_visibility"] = _fail_visibility(conn, row, repair_merge_sha, clone_for)


def _fail_visibility(conn, row: dict, repair_merge_sha, clone_for) -> dict:
    found = conn.execute(
        "SELECT durability, notes FROM outcomes WHERE run_id=?", (row["run_id"],)
    ).fetchone()
    if found is None:
        return {"unknown": "no outcome row"}
    durability, notes = found
    if durability != "broke_later":
        return {"durability": durability, "visible": False, "why": "no stated repair of its lines"}
    stated = STATED_REPAIR_NOTE.search(notes or "")
    reviewed = row_merge_sha(row)
    repo = str(row.get("target") or "").partition("#")[0]
    if not stated or not reviewed or not repo:
        return {"unknown": "no stated repair PR, merge sha or repository on the row"}
    number = int(stated[1])
    try:
        repair = repair_merge_sha(repo, number)
        if not repair:
            return {"unknown": f"repair PR #{number} merge commit unreadable", "repair_pr": number}
        clone = Path(clone_for(repo))
        if not (_ensure_commit(clone, reviewed) and _ensure_commit(clone, repair)):
            return {
                "unknown": "reviewed or repair commit not in the local clone",
                "repair_pr": number,
            }
        result = repair_touches_reviewed_lines(clone, reviewed, repair)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"unknown": str(exc)[:200], "repair_pr": number}
    return {"durability": durability, "repair_pr": number, **result}


# Defect-named FAIL truth (owner decision 2026-12-11, attempt 6). The adjudicator judges the
# blocker's claim; a FAIL nobody named is not a claim it can uphold. Trial 5's 23 missed truth-FAIL
# rows were 13 blockers that named no defect, 4 failures invisible at merge, 4 named defects the role
# talked itself out of and 2 failing checks it excused: even with the role fixed, agreement could not
# pass 0.56 on a label that counts the unnamed. So a FAIL is graded only when the blocker named it:
#   (R) the PR that states it repairs this merge RESTATES one of the blocker's substantive concern
#       bullets: the IDF-weighted overlap of content words between one bullet and the repair's title
#       plus the first 3000 characters of its body is at least RESTATEMENT_THRESHOLD. The IDF is
#       computed over the repair texts of the rows being graded (the stated repairs of the pool), so
#       a word every repair shares weighs nothing. Measured 2026-12-10 on the 521-dispute pool: 23
#       matches, 20 right by hand (87%; 14 of 16 read after the threshold was set). Bullets that only
#       say the evidence was truncated or unavailable are dropped first (`_CONCERN_LIMIT`).
#   (B) the first executed runtime-AC post-merge recheck at the merge SHA FAILED and a failing
#       check's `tests/....py` file is named in the blocker's concern bullets (3 of 3 plausible).
# The pool held ~22 such FAILs, all of them in the attempt-5 sample. Unreadable -> unknown, never FAIL.
# `ORCH_ADJUDICATOR_TRUTH=visible|acceptance|durability` selects an earlier label.
NAMED_TRUTH_MODE = "named"
RESTATEMENT_THRESHOLD = 16.0
REPAIR_TEXT_CHARS = 3000
# The threshold was set on a corpus of 53 repair texts. An IDF over a handful of texts weighs every
# word near zero, so nothing could ever reach it and the FAIL class would go silently ungraded;
# below this many texts the restatement verdict is UNKNOWN, reported with its reason.
MIN_IDF_CORPUS = 20
_CONCERN_LIMIT = re.compile(
    r"truncat|unavailable|cannot be (independently )?verified|could not (see|verify|confirm|inspect|check)"
    r"|not (independently )?verifiable|INCOMPLETE|PASS is not|PASS cannot|not permitted|was not shown"
    r"|were omitted|omitted from review|cannot be checked",
    re.I,
)
_RESTATE_STOP = frozenset(
    """the and that this with from does which these those their there would could should into only
    than then when where while about under after before other every each also must because without
    between being been have has were they them what whose within across against since until upon more
    most such some same very just over both either neither cannot shown visible supplied required
    requirement requirements criterion criteria acceptance evidence implementation change changes
    changed tests test named issue merged merge passes pass verify verified verifier review report
    deliberate break revert restored green fails failure fail file files code diff provide provides
    provided directly explicitly exactly instead still remains remain however although therefore
    whether""".split()
)
_TEST_FILE = re.compile(r"(tests/[\w/.-]+\.py)")


def concern_bullets(body: str) -> list[str]:
    """The `- **Concerns:**` bullets of every provider whose own verdict is not PASS, plus a
    `### Concerns` section (the single-provider report)."""
    out: list[str] = []
    on = provider_pass = False
    for line in (body or "").splitlines():
        text = line.strip()
        if text.startswith("#### "):
            on = provider_pass = False
            continue
        verdict = re.match(r"^- \*\*Verdict:\*\*\s*(\w+)", text)
        if verdict:
            provider_pass = verdict.group(1).upper() == "PASS"
        if re.match(r"^- \*\*Concerns?:\*\*", text) or re.match(r"^#{2,3} Concerns", text):
            on = not provider_pass
            continue
        if on and (
            re.match(r"^- \*\*[^*]+:\*\*", text)
            or text.startswith("#")
            or text.startswith("</details")
        ):
            on = False
        if on and text.startswith("- "):
            out.append(text[2:])
    return out


def _content_words(text: str) -> set[str]:
    return {
        word
        for word in re.findall(r"[A-Za-z_][A-Za-z0-9_]{4,}", (text or "").lower())
        if word not in _RESTATE_STOP
    }


def _blocker_body(row: dict) -> str:
    for key in ("raw_packet", "packet"):
        packet = row.get(key)
        finding = packet.get("disputed_finding") if isinstance(packet, dict) else None
        body = finding.get("body") if isinstance(finding, dict) else None
        if isinstance(body, str) and body:
            return body
    return ""


def restatement_score(bullets: list[str], repair_text: str, idf: Callable[[str], float]) -> dict:
    """The best one-bullet IDF-weighted overlap with the repair text, and its words."""
    repair = _content_words(repair_text)
    best: dict = {"score": 0.0, "words": []}
    for bullet in bullets:
        if _CONCERN_LIMIT.search(bullet):
            continue
        words = sorted(w for w in _content_words(bullet) & repair if idf(w) > 1.0)
        score = round(sum(idf(w) for w in words), 1)
        if score > best["score"]:
            best = {"score": score, "words": words}
    return best


def _repair_text(repo: str, number: int) -> str | None:
    found = subprocess.run(
        ["gh", "pr", "view", str(number), "-R", repo, "--json", "title,body"],
        capture_output=True,
        text=True,
    )
    if found.returncode:
        return None
    data = json.loads(found.stdout or "{}")
    return f"{data.get('title') or ''} {(data.get('body') or '')[:REPAIR_TEXT_CHARS]}"


def _failing_test_files(transcript_path: str | None) -> list[str] | None:
    """`tests/....py` files in the commands of the recheck's FAILED checks; None when unreadable."""
    try:
        data = json.loads(Path(str(transcript_path)).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    results = data.get("check_results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        return None
    return sorted(
        {
            name
            for check in results
            if isinstance(check, dict) and check.get("status") == "FAIL"
            for name in _TEST_FILE.findall(str(check.get("command") or ""))
        }
    )


def _stated_repair_text(
    row: dict, conn: sqlite3.Connection, repair_text: Callable[[str, int], str | None]
) -> tuple[int, str] | None:
    """Repair PR number and body text from durability notes, when present."""
    found = conn.execute(
        "SELECT notes FROM outcomes WHERE run_id=?", (row.get("run_id"),)
    ).fetchone()
    stated = STATED_REPAIR_NOTE.search((found or [""])[0] or "")
    repo = str(row.get("target") or "").partition("#")[0]
    if not stated or not repo:
        return None
    number = int(stated[1])
    fetched = repair_text(repo, number)
    return None if fetched is None else (number, fetched)


def resolve_fail_named(
    rows: list[dict],
    db: Path | None = None,
    *,
    repair_text: Callable[[str, int], str | None] | None = None,
) -> None:
    """Annotate each decided FAIL-candidate row with `fail_named`: {named, rule, ...} or {unknown}.

    The repair text is fetched once and kept on the row; the restatement score is recomputed at
    every grading because its IDF is over the rows' repair texts."""
    repair_text = repair_text or _repair_text
    decided = [r for r in rows if r.get("decision") in {"uphold_blocker", "reject_blocker"}]
    candidates = decided + [
        r
        for r in rows
        if r not in decided
        and (r.get("acceptance_truth") or {}).get("truth") != "FAIL"
        and r.get("durability_truth") == "FAIL"
    ]
    try:
        conn = sqlite3.connect(f"file:{(db or feedback.DB_PATH).resolve()}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        conn = None
        unreadable = str(exc)
    repair_texts: dict[str, tuple[int, str]] = {}
    if conn is not None:
        for row in rows:
            if row.get("durability_truth") != "FAIL":
                continue
            hit = _stated_repair_text(row, conn, repair_text)
            if hit is not None:
                repair_texts[str(row.get("run_id"))] = hit
    for row in candidates:
        acceptance = row.get("acceptance_truth") or {}
        if acceptance.get("truth") == "FAIL":
            files = _failing_test_files(acceptance.get("transcript_path"))
            if files is None:
                row["fail_named"] = {"unknown": "post-merge recheck transcript unreadable"}
                continue
            text = "\n".join(concern_bullets(_blocker_body(row)))
            file_hits = [f for f in files if f in text or f.rsplit("/", 1)[-1] in text]
            row["fail_named"] = {
                "named": bool(file_hits),
                "rule": "failing_check",
                "files": file_hits or files,
            }
            continue
        # A passed recheck ran the acceptance criteria, not the defect the blocker named; a named,
        # repaired defect is still a FAIL (2026-12-12, owner decision "Fix and re-score here": the
        # 25/521 base rate behind the value bar counted named FAILs regardless of the recheck).
        if row.get("durability_truth") != "FAIL":
            row.pop("fail_named", None)
            continue
        kept = row.get("fail_named") or {}
        if "repair_text" in kept:
            continue
        if conn is None:
            row["fail_named"] = {"unknown": f"outcomes unreadable: {unreadable}"}
            continue
        repair_hit = repair_texts.get(str(row.get("run_id")))
        if repair_hit is None:
            found = conn.execute(
                "SELECT notes FROM outcomes WHERE run_id=?", (row.get("run_id"),)
            ).fetchone()
            stated = STATED_REPAIR_NOTE.search((found or [""])[0] or "")
            if stated:
                number = int(stated[1])
                row["fail_named"] = {
                    "unknown": f"repair PR #{number} unreadable",
                    "repair_pr": number,
                }
            else:
                row["fail_named"] = {
                    "named": False,
                    "rule": "restatement",
                    "why": "no stated repair PR",
                }
            continue
        number, fetched = repair_hit
        row["fail_named"] = {
            "rule": "restatement",
            "repair_pr": number,
            "repair_text": fetched,
        }
    if conn is not None:
        conn.close()
    corpus = [_content_words(text) for _, text in repair_texts.values()]
    frequency = collections.Counter(word for words in corpus for word in words)

    def idf(word: str) -> float:
        return math.log(len(corpus) / (1 + frequency[word])) if corpus else 0.0

    for row in decided:
        named = row.get("fail_named") or {}
        if "repair_text" not in named:
            continue
        named.pop("unknown", None)
        named.pop("named", None)
        if len(corpus) < MIN_IDF_CORPUS:
            named.update(
                unknown=f"IDF corpus of {len(corpus)} repair texts, below {MIN_IDF_CORPUS}",
                corpus=len(corpus),
            )
            continue
        best = restatement_score(concern_bullets(_blocker_body(row)), named["repair_text"], idf)
        named.update(best, named=best["score"] >= RESTATEMENT_THRESHOLD, corpus=len(corpus))


def truth_mode(env=None) -> str:
    """`named` (default, owner decision 2026-12-11), `visible`, `acceptance` or `durability`.

    `ORCH_ADJUDICATOR_TRUTH=visible` restores the visible-at-merge label (2026-12-10); `acceptance`
    the rule that counted every broke_later merge as FAIL; `durability` the label before that.
    """
    env = os.environ if env is None else env
    value = str(env.get(TRUTH_SWITCH) or "").strip().lower()
    return value if value in {"durability", "acceptance", VISIBLE_TRUTH_MODE} else NAMED_TRUTH_MODE


def row_merge_sha(row: dict) -> str | None:
    """The merged commit a row's packet was built from (the post-merge recheck's join key)."""
    for key in ("raw_packet", "packet"):
        packet = row.get(key)
        ground = packet.get("ground_truth_evidence") if isinstance(packet, dict) else None
        sha = ground.get("merge_sha") if isinstance(ground, dict) else None
        if isinstance(sha, str) and re.fullmatch(r"[0-9a-f]{40}", sha):
            return sha
    return None


def acceptance_truths(shas: set[str], db: Path | None = None) -> dict[str, dict]:
    """The FIRST executed runtime-AC post-merge recheck (PASS/FAIL) per merge sha.

    The recheck (`durability_sweep._post_merge_rechecks`) runs the issue's acceptance spec at the
    merged commit, so it answers the question the adjudicator is asked — did the change meet its
    criteria — where durability ("nothing broke later") cannot. UNRUNNABLE rechecks are no answer.
    An unreadable Brain yields {} (no acceptance truth), never a guess.
    """
    if not shas:
        return {}
    found: dict[str, dict] = {}
    try:
        uri = f"file:{(db or feedback.DB_PATH).resolve()}?mode=ro"
        with sqlite3.connect(uri, uri=True, timeout=30) as conn:
            rows = conn.execute(
                "SELECT event_id,payload_json,created_ts FROM completion_events "
                "WHERE producer='runtime_ac_gate' AND phase=? ORDER BY created_ts,event_id",
                (POST_MERGE_PHASE,),
            ).fetchall()
    except sqlite3.Error:
        return {}
    for event_id, raw, created in rows:
        try:
            result = json.loads(raw).get("runtime_ac_post_merge")
        except (TypeError, ValueError, AttributeError):
            continue
        if not isinstance(result, dict) or result.get("result") not in {"PASS", "FAIL"}:
            continue
        sha = result.get("merge_sha")
        if sha in shas and sha not in found:
            found[sha] = {
                "truth": result["result"],
                "event_id": event_id,
                "issue": result.get("issue"),
                "created_ts": created,
                "transcript_path": result.get("transcript_path"),
            }
    return found


def refresh_truth(rows: list[dict], db: Path | None = None, env=None) -> None:
    """The one truth refresh every reader of this report uses.

    Acceptance-primary (2026-12-10): truth is the first executed runtime-AC post-merge recheck at
    the merged commit; without one, FAIL when durability broke later or the scaffold rule fires; a
    merge that is only durable is NOT graded, because durability cannot see unmet acceptance
    criteria (attempt 2: the role upheld the verifier on 6 of 8 durable merges, citing unmet
    criteria). `durability_truth` keeps the durability label beside it. Visible-at-merge (default
    since the owner's 2026-12-10 decision): a durability FAIL counts only when `fail_visibility`
    (`resolve_fail_visibility`) says its stated repair changed lines this merge wrote.
    `ORCH_ADJUDICATOR_TRUTH=acceptance` counts every durability FAIL again; `durability` restores the
    label before both (durability, then the scaffold rule).
    """
    retro._refresh_saved_verdicts(rows, db)
    mode = truth_mode(env)
    accepted = (
        acceptance_truths({sha for row in rows if (sha := row_merge_sha(row))}, db)
        if mode != "durability"
        else {}
    )
    for row in rows:
        # A decided row's later_truth was just re-read from durability; an undecided row's was
        # not, so its saved durability label is the one to start from (never a previous relabel).
        if row.get("decision") or "durability_truth" not in row:
            durability = row.get("later_truth")
        else:
            durability = row.get("durability_truth")
        row.pop("truth_basis", None)
        row.pop("acceptance_truth", None)
        row["durability_truth"] = durability
        scaffold = durability == "PASS" and scaffold_only_merge(row) is True
        acceptance = accepted.get(row_merge_sha(row) or "")
        named = (row.get("fail_named") or {}).get("named") is True
        if acceptance and mode == NAMED_TRUTH_MODE and durability == "FAIL" and named:
            row["acceptance_truth"] = acceptance  # kept beside it; the named repair decides
            row["later_truth"] = "FAIL"
            row["truth_basis"] = DURABILITY_FAIL_TRUTH_BASIS
        elif acceptance:
            row["acceptance_truth"] = acceptance
            counted = acceptance["truth"] == "PASS" or mode != NAMED_TRUTH_MODE or named
            row["later_truth"] = acceptance["truth"] if counted else None
            if counted:
                row["truth_basis"] = ACCEPTANCE_TRUTH_BASIS
        elif mode == NAMED_TRUTH_MODE:
            # Only a FAIL the blocker named is graded; the scaffold rule and an unnamed
            # durability FAIL are not (pre-registered for attempt 6).
            counted = durability == "FAIL" and named
            row["later_truth"] = "FAIL" if counted else None
            if counted:
                row["truth_basis"] = DURABILITY_FAIL_TRUTH_BASIS
        elif scaffold:
            row["later_truth"] = "FAIL"
            row["truth_basis"] = SCAFFOLD_TRUTH_BASIS
        elif mode != "durability":
            counted = durability == "FAIL" and (
                mode == "acceptance" or (row.get("fail_visibility") or {}).get("visible") is True
            )
            row["later_truth"] = "FAIL" if counted else None
            if counted:
                row["truth_basis"] = DURABILITY_FAIL_TRUTH_BASIS
        else:
            row["later_truth"] = durability
        if mode == "durability" and row.get("truth_basis") is None:
            row.pop("durability_truth", None)


def _grade_and_write(
    rows: list[dict],
    db: Path | None,
    path: Path,
    *,
    now: int,
    population: int | str,
) -> dict:
    previous = json.loads(path.read_text()) if path.exists() else {}
    refresh_truth(rows, db)
    if truth_mode() == VISIBLE_TRUTH_MODE:
        resolve_fail_visibility(rows, db)
        refresh_truth(rows, db)
    elif truth_mode() == NAMED_TRUTH_MODE:
        resolve_fail_named(rows, db)
        refresh_truth(rows, db)
    summary = live_summary(rows)
    retirement, voided = _standing_retirement(previous, now=now)
    if not retirement and capabilities.adjudicator_live_policy(summary) == "retired":
        retirement = {
            "role": "role-adjudicator",
            "retired_at": now,
            "graded": summary["graded"],
            "agree": summary["agree"],
            "agreement": summary["agree"] / summary["graded"],
            "balanced_accuracy": capabilities.adjudicator_live_balanced_accuracy(summary),
            "threshold": capabilities.ADJUDICATOR_LIVE_THRESHOLD,
            "graded_truth_pass": summary["graded_truth_pass"],
            "graded_truth_fail": summary["graded_truth_fail"],
            "agree_truth_pass": summary["agree_truth_pass"],
            "agree_truth_fail": summary["agree_truth_fail"],
        }
    _write_report(
        path,
        {
            "schema": "adjudicator-live/v1",
            "generated_at": now,
            "population": population,
            "summary": summary,
            "retirement": retirement,
            "voided_retirements": voided,
            "rows": rows,
        },
    )
    return summary


def _standing_retirement(previous: dict, *, now: int) -> tuple[dict | None, list[dict]]:
    """The saved retirement, if the CURRENT policy would still retire on the grades it records.

    A retirement stops dispatch, and dispatch is the only way new truth classes reach the pool, so a
    retirement recorded on a sample the policy no longer accepts can never be corrected by more
    evidence: the gate blocks its own drain. That happened: the record of 2026-11-22 (20 graded,
    every one PASS truth) stood after #1477 ruled such a pool `one_class_sample`, and the live arm
    made no call from 2026-11-22 on. Such a record moves to `voided_retirements` with its reason; it
    is kept, never deleted, and a later two-class retirement is written by the same rule as before.
    """
    voided = [v for v in previous.get("voided_retirements") or [] if isinstance(v, dict)]
    retirement = previous.get("retirement")
    if not isinstance(retirement, dict):
        return None, voided
    verdict = capabilities.adjudicator_live_policy(retirement)
    if verdict == "retired":
        return retirement, voided
    voided.append(
        {
            **retirement,
            "voided_at": now,
            "void_reason": (
                f"its recorded grades are `{verdict}` under the current policy (at least "
                f"{capabilities.ADJUDICATOR_LIVE_MIN_PER_CLASS} graded per truth class, balanced "
                f"accuracy against {capabilities.ADJUDICATOR_LIVE_THRESHOLD}); dispatch resumes"
            ),
        }
    )
    return None, voided


def reconcile_live(
    *, db: Path | None = None, path: Path | None = None, now: int | None = None
) -> dict:
    """Grade the saved live advice on later truth (`outcomes.durability`); no dispatch, no GitHub.

    The same grading `run_live` ends with, callable on its own: reject <-> durable (PASS) and
    uphold <-> broke_later (FAIL), by the retrospective's `_shadow_verdict_for_row`.
    """
    now = int(time.time()) if now is None else now
    path = path or report_path()
    with _report_writer_lock(path, blocking=True):
        rows = _load_rows(path, db)
        population = len(retro.disputes(db=db, now=now))
        return _grade_and_write(rows, db, path, now=now, population=population)


UNCERTIFIED_CLASSES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("prompt_too_large", ("exceeds byte limit",)),
    ("no_criteria", ("no explicit acceptance criteria",)),
    ("criteria_shape", ("multiline acceptance criterion", "resume after prose")),
    (
        "collection_incomplete",
        ("incomplete collected case", "incomplete before-source", "supporting source"),
    ),
    ("diff_shape", ("add/modify", "deletion/type change", "malformed complete Git diff")),
)


def uncertified_class(reason: str) -> str:
    """Name the refusal so the weekly line says which step stops certification most."""
    for name, needles in UNCERTIFIED_CLASSES:
        if any(needle in reason for needle in needles):
            return name
    return "other"


def live_summary(rows: list[dict]) -> dict:
    """Counts for the weekly line. `graded` is a live decision with later truth; nothing else."""
    certified = [r for r in rows if (r.get("certification") or {}).get("status") == "certified"]
    decided = [r for r in certified if r.get("decision") in {"uphold_blocker", "reject_blocker"}]
    graded = [r for r in decided if r.get("later_truth") in {"PASS", "FAIL"}]
    refused = [r for r in rows if (r.get("certification") or {}).get("status") == "uncertified"]
    failed = [r for r in rows if "proposal" not in r and (r.get("error") or r.get("errors"))]
    agree = sum(retro._shadow_verdict_for_row(r) == r["later_truth"] for r in graded)
    rule = sum(r.get("merge_rule_verdict") == r["later_truth"] for r in graded)
    return {
        "cases": len(rows),
        "certified": len(certified),
        "uncertified": len(refused),
        "uncertified_reasons": dict(
            collections.Counter(
                uncertified_class(str(r["certification"].get("reason") or "")) for r in refused
            ).most_common()
        ),
        "advised": len(decided),
        "failed": len(failed),
        "retrying": sum(1 for r in failed if not _final(r)),
        # The environment's share, as two numbers: waiting for a backend, and ended by the bound.
        "retrying_environment": sum(
            1 for r in failed if not _final(r) and environment_only_failure(r)
        ),
        "final_environment": sum(1 for r in failed if _final(r) and environment_only_failure(r)),
        "refusals_retryable": sum(1 for r in refused if not _final(r)),
        "graded": len(graded),
        "agree": agree,
        "disagree": len(graded) - agree,
        "graded_truth_pass": sum(1 for r in graded if r["later_truth"] == "PASS"),
        "graded_truth_fail": sum(1 for r in graded if r["later_truth"] == "FAIL"),
        # Durability FAILs left out under the visible-at-merge rule, and why: never silently dropped.
        # The defect-named label's FAIL candidates, as three numbers (named / not named / unknown).
        "fail_named": sum(1 for r in decided if (r.get("fail_named") or {}).get("named") is True),
        "fail_not_named": sum(
            1 for r in decided if (r.get("fail_named") or {}).get("named") is False
        ),
        "fail_named_unknown": sum(1 for r in decided if "unknown" in (r.get("fail_named") or {})),
        "fail_not_visible": sum(
            1
            for r in decided
            if r.get("durability_truth") == "FAIL"
            and r.get("later_truth") is None
            and (r.get("fail_visibility") or {}).get("visible") is False
        ),
        "fail_visibility_unknown": sum(
            1
            for r in decided
            if r.get("durability_truth") == "FAIL"
            and r.get("later_truth") is None
            and "visible" not in (r.get("fail_visibility") or {})
        ),
        # Specificity and sensitivity numerators: agreement within each truth class.
        "agree_truth_pass": sum(
            1
            for r in graded
            if r["later_truth"] == "PASS" and retro._shadow_verdict_for_row(r) == "PASS"
        ),
        "agree_truth_fail": sum(
            1
            for r in graded
            if r["later_truth"] == "FAIL" and retro._shadow_verdict_for_row(r) == "FAIL"
        ),
        # A FAIL-truth case is the one that grades an upheld blocker; undecided ones are the gap.
        "fail_truth_undecided": sum(
            1
            for r in rows
            if r.get("later_truth") == "FAIL"
            and not (
                (r.get("certification") or {}).get("status") == "certified"
                and r.get("decision") in {"uphold_blocker", "reject_blocker"}
            )
        ),
        "merge_rule_agree": rule,
        # Graded rows whose FAIL truth is the scaffold rule, not durability (`refresh_truth`).
        "graded_truth_scaffold": sum(
            1 for r in graded if r.get("truth_basis") == SCAFFOLD_TRUTH_BASIS
        ),
        # Graded rows whose truth is the runtime-AC post-merge acceptance recheck.
        "graded_truth_acceptance": sum(
            1 for r in graded if r.get("truth_basis") == ACCEPTANCE_TRUTH_BASIS
        ),
        "cost_usd_measured": sum(1 for r in decided if isinstance(r.get("cost_usd"), (int, float))),
    }


def _report_lock_path(path: Path) -> Path:
    resolved = path.resolve()
    return resolved.with_name(f".{resolved.name}.lock")


@contextmanager
def _report_writer_lock(path: Path, *, blocking: bool = False):
    lock_path = _report_lock_path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(handle.fileno(), flags)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _write_report(path: Path, report: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    staged: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=f"{path.name}.{os.getpid()}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            staged = Path(stream.name)
            stream.write(json.dumps(report, indent=2, default=str) + "\n")
        staged.replace(path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


@contextmanager
def _exact_head_checkout(target: str, sha: str):
    import provision

    with provision.temporary_exact_head_worktree(target, sha) as worktree:
        yield worktree


def weekly_line(path: Path | None = None) -> str:
    """Grade against current durability even if the latest dispatch was skipped."""
    try:
        path = path or report_path()
        report = json.loads(path.read_text()) if path.exists() else {}
        rows = _load_rows(path)
        refresh_truth(rows)
        summary = live_summary(rows)
        reasons = summary.get("uncertified_reasons") or {}
        refused = (
            "; uncertified reasons: "
            + ", ".join(f"{name} {count}" for name, count in reasons.items())
            if summary["uncertified"] and reasons
            else ""
        )
        failed = f"; failed {summary['failed']}" if summary.get("failed") else ""
        live_policy = capabilities.adjudicator_live_policy(summary)
        policy = "retired" if report.get("retirement") else live_policy
        if policy == "retired" and live_policy != "retired":
            # The retirement record stands; the line also says what the current pool shows.
            policy = f"retired; current pool qualification {live_policy}"
        # The scaffold count is printed at zero too: "0 relabelled" and "not measured" must differ.
        truth = (
            f"; truth PASS {summary['graded_truth_pass']}, FAIL {summary['graded_truth_fail']} "
            f"(acceptance rechecks {summary.get('graded_truth_acceptance', 0)}, "
            f"scaffold-only merges {summary.get('graded_truth_scaffold', 0)}); "
            f"FAIL-truth undecided {summary['fail_truth_undecided']}"
        )
        if "agree_truth_pass" in summary:
            truth += (
                f"; specificity {summary['agree_truth_pass']}/{summary['graded_truth_pass']}, "
                f"sensitivity {summary['agree_truth_fail']}/{summary['graded_truth_fail']}"
            )
        agreement = (
            f"{summary['agree'] / summary['graded']:.3f}" if summary["graded"] else "UNKNOWN"
        )
        balanced = capabilities.adjudicator_live_balanced_accuracy(summary)
        balanced_text = f"{balanced:.3f}" if balanced is not None else "UNKNOWN"
        # Blocking and drainable together (latched-gate rule): a retirement blocks dispatch, and
        # only advice already given can still be graded; otherwise nothing blocks and dispatch plus
        # grading both drain the per-class shortfall.
        gate = (
            "blocking=dispatch retired or switched off; drainable=durability grading"
            if report.get("retirement")
            else "blocking=none; drainable=dispatch and durability grading"
        )
        voided = report.get("voided_retirements") or []
        voided_text = (
            f"; voided retirements {len(voided)} (latest: {voided[-1].get('void_reason')})"
            if voided
            else ""
        )
        qualification = (
            f"; agreement {agreement}; balanced accuracy {balanced_text} against "
            f"{capabilities.ADJUDICATOR_LIVE_THRESHOLD}; qualification {policy}; minimum sample "
            f"{capabilities.ADJUDICATOR_LIVE_MIN_GRADED}, "
            f"{capabilities.ADJUDICATOR_LIVE_MIN_PER_CLASS} per truth class; {gate}{voided_text}"
        )
        population = report.get("population", "UNKNOWN")
        if population == "UNKNOWN" and rows:
            population = len(retro.disputes())
        return (
            f"live: disputes {population}, "
            f"advised {summary['advised']}, uncertified {summary['uncertified']}, "
            f"graded {summary['graded']} (agree {summary['agree']}, disagree {summary['disagree']})"
            f"{truth}{refused}{failed}{qualification}"
        )
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        return (
            "live: disputes UNKNOWN, advised UNKNOWN, uncertified UNKNOWN, "
            "graded UNKNOWN (agree UNKNOWN, disagree UNKNOWN)"
        )


# --------------------------------------------------------------------------------------------
# selftest: offline, a toy repository, a private Brain, stubbed role and snapshot.
# --------------------------------------------------------------------------------------------

AC_BODY = (
    "Fix the thing.\n\n## Acceptance Criteria\n"
    "- Named test: `tests/test_proof.py::test_proof` passes.\n"
    "- Deliberate break: the test fails on the broken candidate.\n"
)


def _toy_repository(root: Path) -> str:
    repository = root / "repo"
    repository.mkdir()
    retro._local_git(repository, "init", "-q")
    retro._local_git(repository, "config", "user.email", "selftest@example.invalid")
    retro._local_git(repository, "config", "user.name", "Selftest")
    (repository / "proof.txt").write_text("original\n")
    retro._local_git(repository, "add", ".")
    retro._local_git(repository, "commit", "-q", "-m", "base")
    (repository / "proof.txt").write_text("delivered\n")
    retro._local_git(repository, "add", ".")
    retro._local_git(repository, "commit", "-q", "-m", "delivery")
    return retro._local_git(repository, "rev-parse", "HEAD").decode().strip()


def _evidence_for(sha: str) -> dict:
    return {
        "disputed_finding": {
            "ref": "verifier-comment",
            "body": "Missing acceptance test",
            "decision": {"evaluated_sha": sha},
        },
        "ground_truth_evidence": {
            "head_sha": sha,
            "merge_sha": sha,
            "diff_summary": [{"path": "proof.txt"}],
            "gate_runs": ["gate-run"],
        },
    }


def _selftest() -> None:
    import sqlite3
    import tempfile

    with tempfile.TemporaryDirectory(prefix="adjudicator-live-") as tmp:
        root = Path(tmp)
        sha = _toy_repository(root)
        saved_db, saved_heartbeat = feedback.DB_PATH, feedback._capability_daily_heartbeat
        feedback.DB_PATH = root / "brain.db"
        feedback._capability_daily_heartbeat = lambda *_a, **_k: None  # never the live ledger
        try:
            now = int(time.time())
            with feedback._conn() as conn:
                conn.execute(
                    "INSERT INTO runs(run_id,ts,target) VALUES ('live-1',?,'owner/repo#1')", (now,)
                )
                conn.execute(
                    "INSERT INTO outcomes(run_id,verifier_verdict,adjudicated_verdict,merged) "
                    "VALUES ('live-1','NON_PASS','PASS',1)"
                )
            calls: list[dict] = []

            def runner(**kw):
                calls.append(kw)
                assert kw["source"] == "live" and kw["dispatch"] is True
                assert isinstance(kw["case"], roles.CollectedAdjudicationCase)
                execution = roles._collected_snapshot(kw["case"])["ground_truth_evidence"][
                    "live_execution_evidence"
                ]
                assert execution["check_runs"][0]["sha"] == sha
                assert execution["check_runs"][0]["name"] == "selftest-unit"
                assert execution["unknowns"] == ["tests/test_proof.py::test_proof"]
                return {
                    "backend_run_id": "backend-live",
                    "backend": "stub",
                    "proposal": {"decision": "uphold_blocker", "rationale": "x"},
                    "advisory_plan": {"decision": "uphold_blocker"},
                    "errors": [],
                }

            @contextmanager
            def provider(target, head):
                assert target in {"owner/repo#1", "owner/repo#2"} and head == sha
                yield str(root / "repo")

            snapshot = {"number": 1, "headRefOid": sha, "body": AC_BODY}
            common: dict[str, Any] = dict(
                db=feedback.DB_PATH,
                path=root / "live.json",
                now=now + 1,
                env={},
                evidence_reader=lambda _row: _evidence_for(sha),
                runner=runner,
                provider=provider,
                github_reader=lambda _args: {
                    "total_count": 1,
                    "check_runs": [
                        {
                            "id": 1,
                            "head_sha": sha,
                            "name": "selftest-unit",
                            "conclusion": "success",
                        }
                    ],
                },
            )
            first = run_live(snapshot_reader=lambda _t: snapshot, **common)
            assert (first["attempted"], first["advised"], first["uncertified"]) == (1, 1, 0), first
            assert first["rows"][0]["certification"]["status"] == "certified"
            assert first["rows"][0]["decision"] == "uphold_blocker"
            second = run_live(snapshot_reader=lambda _t: snapshot, **common)
            assert second["attempted"] == 0 and len(calls) == 1, "a dispute is adjudicated once"
            with sqlite3.connect(feedback.DB_PATH) as conn:
                verdicts = conn.execute(
                    "SELECT verifier_verdict,adjudicated_verdict FROM outcomes"
                ).fetchall()
            assert verdicts == [("NON_PASS", "PASS")], "shadow never writes an outcome"
            assert retro.live_advised_targets(feedback.DB_PATH) == {"owner/repo#1"}
            # A late-persisted outcome for an earlier run still reaches certification and refusal.
            with feedback._conn() as conn:
                conn.execute(
                    "INSERT INTO runs(run_id,ts,target) VALUES ('live-2',?,'owner/repo#2')",
                    (now - 1,),
                )
                conn.execute(
                    "INSERT INTO outcomes(run_id,verifier_verdict,adjudicated_verdict,merged) "
                    "VALUES ('live-2','PASS','NON_PASS',1)"
                )
            third = run_live(
                snapshot_reader=lambda _t: {**snapshot, "number": 2, "body": "No criteria here."},
                **{**common, "now": now + 3},
            )
            assert (third["attempted"], third["uncertified"], len(calls)) == (1, 1, 1)
            refused = third["rows"][-1]
            assert refused["run_id"] == "live-2"
            assert "no explicit acceptance criteria" in refused["certification"]["reason"]
            assert "live: disputes 2, advised 1, uncertified 1, graded 0" in weekly_line(
                root / "live.json"
            )
            # The kill switch writes nothing.
            off = run_live(
                snapshot_reader=lambda _t: snapshot, **{**common, "env": {LIVE_SWITCH: "0"}}
            )
            assert off["disabled"] and off["attempted"] == 0
        finally:
            feedback.DB_PATH, feedback._capability_daily_heartbeat = saved_db, saved_heartbeat
    print(
        "adjudicator_live selftest OK (certified live dispute advised once; uncertified recorded; switch off writes nothing)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help=f"per-run cap (default {LIVE_LIMIT} or {DEFAULT_LIMIT})",
    )
    parser.add_argument(
        "--no-dispatch", action="store_true", help="certify and record, never ask the role"
    )
    parser.add_argument("--line", action="store_true", help="print the weekly line and exit")
    parser.add_argument(
        "--enabled",
        action="store_true",
        help="exit 0 when the kill switch is on; the tick asks this so the switch is read once",
    )
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    if args.line:
        print(weekly_line())
        return 0
    if args.enabled:
        return 0 if enabled() else 1
    result = run_live(limit=args.limit, dispatch=not args.no_dispatch)
    print(json.dumps({k: v for k, v in result.items() if k != "rows"}, indent=2, default=str))
    return 75 if result.get("busy") else 0  # EX_TEMPFAIL: another pass holds the report lock


if __name__ == "__main__":
    sys.exit(main())
