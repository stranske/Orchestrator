#!/usr/bin/env python3
"""Reconcile local Orchestrator ledger/log evidence into feedback.costs.

LangSmith artifacts and ccusage sessions cover richer execution telemetry. Local CLI
delegates sometimes do not emit either, so dispatcher writes start/complete rows into
the capacity ledger. This command turns those rows plus any JSON usage events in the
delegate log into `costs(source="ledger")`, or uses the Cursor lane's terminal JSON
result as its cost source, without overwriting richer telemetry.

Usage:
  python3 ledger_reconcile.py complete --run-id ... --agent codex --log-file ...
  python3 ledger_reconcile.py reconcile --dry-run --json
  python3 ledger_reconcile.py --selftest
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import adapters
import credential_redaction
import execution_profiles
import feedback
import pushed_branches
import rate_incidents
import repo_knowledge

# A RUN THE PROVIDER REFUSED BEFORE IT DID ANYTHING IS INFRASTRUCTURE, NOT CAPABILITY (§2).
# Measured 2026-10-04: five codex testgen delegates dispatched 2026-09-15 11:31-11:33Z each died in
# 4-5 s on "You've hit your usage limit" with no command run. A refusal is not a signal death, so the
# rc>128 rule below could never see them. (Their done markers said rc 0, but that was the claims
# release's status, which the dispatch wrapper read instead of the agent's until 2026-10-04; codex
# itself exits 1 on a refused turn, 10 of 10 in the offload ledger, which records the agent's own
# status.) Outcome ingest then scored them from whatever their issues' PRs did: two
# abandoned FAILs, and three PASSes credited through `orchestrator/issue-N` PRs another run had
# merged, two of them a day before the run started.
#
# Rows are classified only for runs STARTED at or after this instant. Older rows are the population
# the owner's 2026-10-04 decision covers (improvement log item 0), and this rule never rewrites them.
PROVIDER_LIMIT_INFRA_SINCE = 1791126000  # 2026-10-04T15:00:00Z, after that decision's measurement

# The completion step masks credentials only in the segments of runs STARTED at or after this
# instant. Logs that already held a token when the leak was found (2026-10-05) are the owner's to
# rotate and clean, and a `complete` re-run by hand for an old run must not edit them.
CREDENTIAL_SCRUB_SINCE = 1791244800  # 2026-10-06T00:00:00Z

# Why a run whose own log shows a provider refusal before any work was, or was not, classified.
# Every run counted in `seen` lands in exactly one of the others, so the counts are a partition.
PROVIDER_LIMIT_BUCKETS = (
    "classified",  # marked transient_infra now (in a dry run: would be)
    "excluded",  # already in a class no learner scores
    "merged",  # recorded as merged: a PASS for a run that ran nothing; mark_transient_infra refuses it
    "predates_rule",  # started before PROVIDER_LIMIT_INFRA_SINCE: the owner's decision governs it
    "no_outcome_row",  # nothing recorded for any learner to score; a later pass rechecks it
)


def provider_limit_before_work(lines: list[str]) -> dict | None:
    """The provider refused this run before it did anything: the evidence, or None.

    Exact or nothing. The evidence is the harness's own terminal `turn.failed` event, whose message
    the one text authority (`rate_incidents.classify_provider_failure`) rates as a high-confidence
    provider limit, in a segment where no work event appears at all. A phrase in the transcript is
    never enough: on 2026-10-04, 233 dispatch-log segments held a usage-limit phrase; of the 106
    codex ones, 15 carried the refusal event and 91 had the phrase only in prose or command output.

    Only codex's `exec --json` stream can say that nothing ran, so this reads that schema and no
    other. claude (`-p`), cursor and vibe log only their final result, and gemini records its tool
    steps in a separate per-run agy log. For those the answer is None, which means UNKNOWN, not "did
    work": two of eight gemini runs that printed "Individual quota reached" with no output had run
    tools for six minutes first.
    """
    failure = None
    for line in lines:
        event = rate_incidents.json_event(line)
        if event is None:
            continue
        if rate_incidents.is_codex_work_event(event):
            return None  # the run did something, so whatever ended it is not this rule's
        if event.get("type") == "turn.failed" and failure is None:
            error = event.get("error")
            message = str(error.get("message") or "") if isinstance(error, dict) else ""
            category, subcategory, confidence = rate_incidents.classify_provider_failure(message)
            if confidence == "high":
                failure = {"category": category, "subcategory": subcategory, "message": message}
    return failure


def _settle_provider_limit_death(run_id: str, evidence: dict, *, dry_run: bool) -> str:
    """Classify a run the provider refused before any work, when this rule owns its row.

    Returns the PROVIDER_LIMIT_BUCKETS entry that says why it was or was not classified. Only a row
    some learner still scores, recorded as not merged, for a run started under this rule, is
    written; everything else is left exactly as recorded and counted under its reason.
    """
    with closing(feedback._conn()) as c, c:  # closed per call: see feedback.record_cost
        row = c.execute(
            "SELECT r.ts, o.run_id, o.merged, o.failure_class FROM runs r "
            "LEFT JOIN outcomes o ON o.run_id=r.run_id WHERE r.run_id=?",
            (run_id,),
        ).fetchone()
    if row is None or row[1] is None:
        return "no_outcome_row"
    started, _, merged, failure_class = row
    if str(failure_class or "") in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES:
        return "excluded"
    if merged:
        return "merged"
    if int(started or 0) < PROVIDER_LIMIT_INFRA_SINCE:
        return "predates_rule"
    if dry_run:
        return "classified"
    reason = f"provider limit before any work: {evidence['subcategory']}"
    # False only when another writer classified (or merged) the row since the read above.
    return "classified" if feedback.mark_transient_infra(run_id, reason=reason) else "excluded"


def _ledger_path(path: Path | None = None) -> Path:
    return Path(path or adapters.LEDGER)


def _read_ledger(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    if not path.exists():
        return rows, errors
    with path.open("r", encoding="utf-8") as handle:
        for line_no, line in enumerate(handle, start=1):
            text = line.strip()
            if not text:
                continue
            try:
                row = json.loads(text)
            except json.JSONDecodeError as exc:
                errors.append(f"{path}:{line_no}: invalid JSON: {exc.msg}")
                continue
            if not isinstance(row, dict):
                errors.append(f"{path}:{line_no}: row is not an object")
                continue
            rows.append(row)
    return rows, errors


def _known_runs() -> set[str]:
    with feedback._conn() as c:
        return {str(row[0]) for row in c.execute("SELECT run_id FROM runs").fetchall()}


def _cost_sources() -> dict[str, str]:
    with feedback._conn() as c:
        return {
            str(row[0]): str(row[1] or "")
            for row in c.execute("SELECT run_id, source FROM costs").fetchall()
        }


def _number(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out >= 0 else None


def _usage_from_obj(obj: dict[str, Any]) -> tuple[int, int]:
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else obj
    if not isinstance(usage, dict):
        return 0, 0
    in_value = (
        usage.get("input_tokens")
        or usage.get("prompt_tokens")
        or usage.get("tokens_in")
        or usage.get("input_token_count")
        or 0
    )
    out_value = (
        usage.get("output_tokens")
        or usage.get("completion_tokens")
        or usage.get("tokens_out")
        or usage.get("output_token_count")
        or 0
    )
    total_value = usage.get("total_tokens") or usage.get("tokens_total")
    tokens_in = _number(in_value) or 0
    tokens_out = _number(out_value) or 0
    total = _number(total_value)
    if total and not (tokens_in or tokens_out):
        tokens_in = total
    return int(tokens_in), int(tokens_out)


# A run's header, as text: credential_redaction.RUN_HEADER is the one definition of its shape, and
# it is not anchored to a line start, so a header glued onto the previous run's unterminated last
# line is still found. Its first 24 characters are always `=== <YYYY-MM-DDTHH:MM:SSZ>`.
_RUN_HEADER = re.compile(credential_redaction.RUN_HEADER.pattern.decode("ascii"))
_HEADER_STAMP = slice(4, 24)


def _writers_by_log(rows: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Capacity-ledger rows -> {log file: the run ids recorded as writing it}."""
    index: dict[str, set[str]] = defaultdict(set)
    for row in rows:
        log_file, run_id = row.get("log_file"), row.get("run_id")
        if isinstance(log_file, str) and log_file.strip() and isinstance(run_id, str) and run_id:
            index[str(Path(log_file))].add(run_id)
    return index


def _log_writers(index: dict[str, set[str]], log_file: Path | str, run_id: str) -> set[str] | None:
    """The run ids the capacity ledger records as writing `log_file`, or None when unknown.

    Every run writer records its `start` row, with its log file, before it writes its header, so a
    run that wrote a header into this file is in the set by then. The set is trusted only when it
    holds `run_id` itself: a ledger that does not know this run wrote here does not know who else
    did, and an empty set would turn every later header into this run's output."""
    writers = index.get(str(Path(log_file)))
    return writers if writers and run_id in writers else None


def _completion_writers(log_file: Path, run_id: str) -> set[str] | None:
    """`_log_writers` for one run at its completion, from the capacity ledger; None if unreadable."""
    try:
        rows, _ = _read_ledger(_ledger_path())
    except (OSError, UnicodeDecodeError):
        return None
    return _log_writers(_writers_by_log(rows), log_file, run_id)


def _log_segment(path: Path, run_id: str, writers: set[str] | None = None) -> list[str]:
    """This run's own lines of `path`: from its header up to where the NEXT RUN's header begins.

    Its header is the FIRST one naming it; a later copy is the run printing its own log. The segment
    ends at the first later header that names another run, is not stamped before this run's own,
    and, when `writers` is known (`_log_writers`), names a run the ledger records writing this file.
    Anything else is this run's OUTPUT and stays in it: pytest's `=====` banners, which ended the
    segment at the first `===` line until 2026-10-11, and the whole, valid headers an agent prints
    when it reads a run log, of an older run (stamped earlier) or of another file (not a writer).
    A header glued onto the end of this run's last line still ends it, mid-line."""
    if not path.exists():
        return []
    try:
        text = path.read_text(errors="replace")
    except OSError:
        return []
    headers = list(_RUN_HEADER.finditer(text))
    own = next((m for m in headers if m.group(1) == run_id), None)
    if own is None:
        # A dedicated legacy/external log may have no run delimiter at all. It is safe to use the
        # whole file only when it holds no run header; mixed logs remain fail-closed.
        return text.splitlines() if not headers else []
    stamp = own.group(0)[_HEADER_STAMP]
    end = next(
        (
            m.start()
            for m in headers
            if m.start() > own.start()
            and m.group(1) != run_id
            and m.group(0)[_HEADER_STAMP] >= stamp
            and (writers is None or m.group(1) in writers)
        ),
        len(text),
    )
    start = own.end()
    if text[start : start + 1] == "\n":
        start += 1
    return text[start:end].splitlines()


def _classify_run_log_segment(
    lines: list[str],
    agent: str,
    run_id: str,
    target: str | None = None,
    log_file: Path | None = None,
    *,
    shed: bool = True,
    successful: bool | None = None,
) -> dict | None:
    """Classify only this detached run's bounded log segment (fail-open)."""
    try:
        combined_text = "\n".join(lines)
        # The harness's own refusal event is provider evidence whatever the exit code: the dispatch
        # wrapper handed the claims release's status (0) to all five 2026-09-15 refusals, so the
        # gate below took them for ordinary output, and none recorded an incident or shed the seat.
        refusal = provider_limit_before_work(lines)
        if refusal is not None:
            combined_text = refusal["message"]
        # A FAILED run's log is error evidence, less the agent's own record of its work, which is
        # never the provider talking (rate_incidents.failure_evidence).
        elif successful is False:
            combined_text = "\n".join(rate_incidents.failure_evidence(lines))
        # Successful or provenance-unknown task logs are ordinary model output. Only the strict
        # successful-stdout envelope may promote their text to provider evidence; otherwise test
        # fixtures and reviews that discuss HTTP 429/resource exhaustion become incidents.
        elif not rate_incidents.stdout_carries_capacity_evidence(combined_text):
            return None
        evidence_result = rate_incidents.get_structured_evidence(
            error_text=combined_text,
            agent=agent,
            surface="ledger_reconcile.completion",
            run_id=run_id,
            target=target,
        )
    except Exception as exc:
        print(
            f"warn: rate-incident classification failed for {agent}/{run_id}: {exc}",
            file=sys.stderr,
        )
        return None
    if not evidence_result.get("is_authoritative"):
        return None
    try:
        incident_result = rate_incidents.record_incident(
            agent=agent,
            surface="ledger_reconcile.completion",
            category=evidence_result["category"],
            status="recorded",
            target=target,
            run_id=run_id,
            shed=shed,
            evidence=combined_text,
            # The provider names when it will serve again; shed until then, not 6 h. Read from
            # codex's harness events by the one reader every observer of a run uses, so a limit hit
            # after work carries its reset as a refusal does.
            reset_at=rate_incidents.provider_reset_at(agent, lines),
            extra={
                "subcategory": evidence_result["subcategory"],
                "source": "turn_failed_event" if refusal else "log_segment",
                "log_file": str(log_file) if log_file else None,
            },
        )
        if isinstance(incident_result, dict):
            evidence_result["incident_status"] = incident_result.get("status")
            evidence_result["shed"] = bool(incident_result.get("shed"))
            if incident_result.get("status") == "shed_unfulfilled":
                evidence_result["shed_unfulfilled"] = True
                print(
                    f"warn: rate-incident shed unfulfilled for {agent}/{run_id}: "
                    f"incident_id={incident_result.get('incident_id')}",
                    file=sys.stderr,
                )
    except Exception as exc:
        print(f"warn: rate-incident recording failed for {agent}/{run_id}: {exc}", file=sys.stderr)
    return evidence_result


# The workspace path is written unescaped and may contain spaces: capture up to the next header field.
_HEADER_CWD = re.compile(r"\bcwd=(.*?)(?= process_cwd=| run_id=| ===\s*$|$)")


def _vibe_run_cost(
    run_rows: list[dict],
    log_file: Path | None,
    run_id: str,
    writers: set[str] | None,
    errors: list[str] | None = None,
) -> tuple[int, int, float, str] | None:
    """A Vibe run's tokens and dollars from Vibe's session record, joined by the run header's `cwd=`
    and the run's start/complete window (adapters.vibe_session_cost)."""
    if not any(r.get("agent") == "vibe" for r in run_rows) or log_file is None:
        return None
    try:
        lines = log_file.read_text(errors="replace").splitlines()
    except OSError as exc:
        if errors is not None:
            errors.append(f"{log_file}: {type(exc).__name__}: {exc}"[:240])
        return None
    headers = [line for line in lines if line.startswith("=== ")]
    # A shared per-target log names the run in its header; a dedicated offload log has one header.
    own = next((h for h in headers if f"run_id={run_id}" in h), None)
    if own is None and len(headers) == 1 and "run_id=" not in headers[0]:
        own = headers[0]
    match = _HEADER_CWD.search(own or "")
    cwd = match.group(1) if match else None
    starts = [int(_number(r.get("started_ts") or r.get("ts")) or 0) for r in run_rows]
    starts = [t for t in starts if t]
    ends = [int(_number(r.get("ts")) or 0) for r in run_rows if r.get("event") == "complete"]
    # Priced only once the run is terminal: a pass during a live session would freeze a partial cost
    # behind the protected `vibe-session` source. Until then the run stays unpriced and is re-read.
    if not cwd or not starts or not ends:
        return None
    return adapters.vibe_session_cost(cwd.strip(), min(starts), max(ends), errors)


def _log_usage(path: Path | None, run_id: str, writers: set[str] | None = None) -> tuple[int, int]:
    if path is None:
        return 0, 0
    tokens_in = 0
    tokens_out = 0
    for line in _log_segment(path, run_id, writers):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        tin, tout = _usage_from_obj(obj)
        tokens_in += tin
        tokens_out += tout
    return tokens_in, tokens_out


def _log_cost_usd(path: Path | None, run_id: str, writers: set[str] | None = None) -> float:
    """item 16(j) (2026-07-08): real dollars from the run's own log. claude -p JSON results carry
    total_cost_usd (native telemetry, no OTel collector needed at solo scale — deliberate decision
    over standing up an OTLP pipeline for one Mac); other agents may emit cost_usd. Max over the
    segment (agents print a running figure; the last/largest is the total)."""
    if path is None:
        return 0.0
    best = 0.0
    for line in _log_segment(path, run_id, writers):
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        for key in ("total_cost_usd", "cost_usd", "total_cost"):
            value = _number(obj.get(key))
            if value and value > best:
                best = value
    return round(best, 6)


def _latency_s(rows: list[dict[str, Any]]) -> float:
    starts = [int(r.get("ts") or 0) for r in rows if r.get("event") == "start" and r.get("ts")]
    completes = [
        int(r.get("ts") or 0) for r in rows if r.get("event") == "complete" and r.get("ts")
    ]
    if not starts or not completes:
        return 0.0
    start = min(starts)
    following = [complete for complete in completes if complete >= start]
    return float(min(following) - start) if following else 0.0


def _latest_log_file(rows: list[dict[str, Any]]) -> Path | None:
    for row in reversed(rows):
        value = row.get("log_file")
        if isinstance(value, str) and value.strip():
            return Path(value)
    return None


# item 16f: CLI resume identifiers, harvested from each run's log segment. First match wins;
# patterns are a living registry — extend as agents' output formats reveal themselves.
RESUME_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    (
        "claude_session",
        re.compile(
            r'"session_id"\s*:\s*"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"'
        ),
    ),
    (
        "codex_session",
        re.compile(
            r"session id:?\s+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})",
            re.IGNORECASE,
        ),
    ),
    ("codex_rollout", re.compile(r'"rollout_path"\s*:\s*"([^"]+\.jsonl)"')),
    ("cursor_chat", re.compile(r'"chat_?[iI]d"\s*:\s*"([A-Za-z0-9_-]{8,})"')),
)


def _resume_token_from_segment(lines: list[str]) -> tuple[str, str] | None:
    for line in lines:
        for kind, pattern in RESUME_PATTERNS:
            m = pattern.search(line)
            if m:
                return kind, m.group(1)
    return None


# item 16h: agents record product-level owner questions as a single structured log line and KEEP
# WORKING with their stated default; reconcile harvests them into feedback.owner_questions where
# defaults auto-ratify at expiry (never a blocking backlog).
_OWNER_QUESTION_RE = re.compile(r"OWNER_QUESTION:\s*(\{.*\})\s*$")


def _owner_questions_from_segment(lines: list[str]) -> list[dict]:
    out = []
    for line in lines:
        m = _OWNER_QUESTION_RE.search(line)
        if not m:
            continue
        try:
            obj = json.loads(m.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and obj.get("question") and obj.get("default"):
            out.append(obj)
    return out


def _done_marker(log_file: Path | None, run_id: str) -> dict[str, Any] | None:
    """Read the shell-native completion marker (adapters.done_marker_cmd) for a run whose python
    completion step never ran — observed SIGKILLed mid-write 522x (2026-07-03 audit F2). The
    marker's {"run_id","rc","ts"} lets reconcile recover latency/exit instead of dropping the
    run's telemetry; its "rc_of" says whose status "rc" is, and a marker without it predates the
    dispatch wrapper reading the agent's (see the signal-death rule in reconcile)."""
    if log_file is None:
        return None
    path = log_file.parent / "done" / f"{run_id}.json"
    try:
        obj = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return obj if isinstance(obj, dict) and obj.get("run_id") == run_id else None


def _signal_death_rc(marker: dict[str, Any] | None) -> int | None:
    """The marker's rc when it reads as death by signal (128 + the signal, so 129-255), else None.
    999 is the marker's own sentinel for an rc variable the wrapper never set, not a signal."""
    try:
        rc = int(marker["rc"]) if marker is not None and marker.get("rc") is not None else None
    except (TypeError, ValueError):
        return None
    return rc if rc is not None and 128 < rc < 256 else None


def resolve_unresolved_worker_attempts(*, apply: bool = False, limit: int = 5000) -> dict:
    """Resolve worker attempts that were completed `unresolved` before a reader existed.

    The normal completion path only visits a run ONCE: `reconcile`'s marker branch fires for runs
    with no `complete` event, and after it runs the attempt is `unresolved` forever. So every
    attempt recorded before `adapters.cli_reported_model` existed is stranded with
    `resolved_model_not_reported_by_completion` even though its CLI log is still on disk and still
    says exactly what served it.

    Reads the same single source as the live path and applies the same refusals — a seat whose CLI
    keeps no per-session log stays unresolved with its reason NAMED, and nothing is ever inferred
    from the requested model. Dry-run by default; reports the per-agent breakdown either way, so
    "resolved 37" always arrives next to "16 cannot report and here is why".

    Only TERMINAL attempts are eligible: `status='unresolved'`. An in-flight (`started`)
    attempt is never completed here, and neither is one that never ran (`failed`) — see the
    eligibility comment below for why each exclusion is required and why neither starves the
    drain.
    """
    # TERMINAL ROWS ONLY -- `status='unresolved'` is the whole eligibility rule, and it is doing two
    # jobs. A worker attempt's profile row is written `started` BEFORE the subprocess is spawned
    # (`dispatcher`/`exp_abcd` pre-dispatch), so an IN-FLIGHT attempt matches every other clause
    # here: role worker, profile set, resolved_model still NULL. `cli_reported_model` reads the
    # FIRST model in the session log within a 2h window of `started_ts`, and that log exists as soon
    # as the CLI starts -- so a run still executing probes clean, and `--apply` stamped it
    # `complete` with a resolved model and a `completed_ts` of the sweep's own clock. That is the
    # one row shape allowed to support an exact-model claim, manufactured for a worker that had not
    # finished and could still fall back, retry onto another model, or fail outright.
    # It also excludes `failed` (dispatcher's `profile_process_start_failed`), which is terminal but
    # never ran: there is no served model to recover, so resolving it from a neighbouring session in
    # the window would be pure invention.
    # Not a starved drain (the trap this repo keeps falling into): a `started` row is excluded only
    # while it is in flight. Its own completion closes it to `complete` (resolved -- no sweep
    # needed) or `unresolved` (eligible on the next pass), so the exclusion clears itself without
    # the sweep's help. Measured on the live ledger when this filter landed: 56 candidates before,
    # 56 after -- every genuinely drainable row is already `unresolved`.
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT ea.run_id, ea.profile_id, r.agent, r.target, r.ts "
            "FROM execution_attempts ea JOIN runs r ON r.run_id=ea.run_id "
            "WHERE ea.operation_role='worker' AND ea.status='unresolved' "
            "AND ea.resolved_model IS NULL "
            "AND ea.profile_id IS NOT NULL ORDER BY r.ts DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
        # Counted, not silently narrowed. `candidates: 0` beside `not_terminal: {started: 3}` reads
        # as "wait for those runs to finish"; `candidates: 0` alone reads as "the sweep is broken".
        not_terminal = {
            str(status or "<null>"): int(count)
            for status, count in c.execute(
                "SELECT ea.status, COUNT(*) "
                "FROM execution_attempts ea JOIN runs r ON r.run_id=ea.run_id "
                "WHERE ea.operation_role='worker' AND ea.resolved_model IS NULL "
                "AND ea.profile_id IS NOT NULL "
                "AND (ea.status IS NULL OR ea.status<>'unresolved') GROUP BY ea.status"
            ).fetchall()
        }
    resolved: dict[str, int] = {}
    blocked: dict[str, int] = {}
    failed: dict[str, str] = {}
    # STRUCTURALLY UNRESOLVABLE ROWS ARE NOT A BACKLOG. As first written this swept every unresolved
    # worker attempt, and 23 of 23 candidates belonged to seats whose CLI keeps no per-session log:
    # a candidate set that grows with every offload and can never drain, re-probing the filesystem
    # for each one on every run. The gate's own drain was the capability the seat lacks. Excluding
    # them is what makes the remaining count mean "not yet resolved" instead of "never will be",
    # and it is reported separately below rather than silently dropped.
    unreportable: dict[str, int] = {}
    live_rows = []
    for row in rows:
        capable, reason = adapters.can_report_cli_identity(str(row[2] or ""))
        if capable:
            live_rows.append(row)
        else:
            key = f"{str(row[2] or '').lower()}:{str(reason or 'unknown').split(':')[0]}"
            unreportable[key] = unreportable.get(key, 0) + 1
    rows = live_rows
    for run_id, profile_id, agent, target, ts in rows:
        agent = str(agent or "").lower()
        workspace = (
            str(target)[len("offload:") :] if str(target or "").startswith("offload:/") else None
        )
        probe = adapters.cli_reported_model(agent, workspace, started_ts=int(ts or 0))
        if not probe.get("model"):
            key = f"{agent}:{str(probe.get('reason') or 'unknown').split(':')[0]}"
            blocked[key] = blocked.get(key, 0) + 1
            continue
        if not apply:
            resolved[agent] = resolved.get(agent, 0) + 1
            continue
        try:
            feedback.complete_profile_attempt(
                run_id,
                selected_profile_id=str(profile_id),
                resolved_provider=_provider_for_profile(str(profile_id)),
                resolved_model=probe["model"],
            )
        except Exception as exc:  # noqa: BLE001 - counted, never fatal to the sweep
            failed[run_id] = f"{type(exc).__name__}: {exc}"
            continue
        resolved[agent] = resolved.get(agent, 0) + 1
    # A ROW CANNOT BE BOTH RESOLVED AND FALLEN BACK. `complete_profile_attempt` did not clear
    # `fallback_reason`, so an attempt closed unresolved and later resolved kept the stale string --
    # and `resolved_model_coverage` counts `fallback_reason IS NOT NULL`, so codex-5.6-terra-high
    # reported coverage 1.00 AND fallback_rate 1.00 at the same time. A metric that contradicts
    # itself is not a small blemish here: fallback_rate is how a profile's health is read.
    contradictions = 0
    with feedback._conn() as c:
        stale = c.execute(
            "SELECT COUNT(*) FROM execution_attempts "
            "WHERE resolved_model IS NOT NULL AND fallback_reason IS NOT NULL"
        ).fetchone()[0]
        if stale and apply:
            c.execute(
                "UPDATE execution_attempts SET fallback_reason=NULL "
                "WHERE resolved_model IS NOT NULL AND fallback_reason IS NOT NULL"
            )
        contradictions = int(stale or 0)
    return {
        "applied": apply,
        # DRAINABLE candidates only -- rows a reader could still resolve. This number can reach 0.
        "candidates": len(rows),
        "resolved_rows_with_stale_fallback": contradictions,
        "resolved_by_agent": resolved,
        "blocked_by_reason": blocked,
        # Reported beside it, never inside it: rows excluded because the seat can never report.
        # Naming them keeps the exclusion auditable, and keeps `candidates` an honest backlog.
        "excluded_unreportable": unreportable,
        # Rows excluded as not-terminal, keyed by the status that excluded them. `started` clears
        # itself when the run completes; `failed` never ran and is permanently and correctly out.
        "excluded_not_terminal": not_terminal,
        "failed": failed,
    }


def _profile_id_from_attempt(run_id: str) -> str | None:
    """The profile this run's own worker attempt recorded, when the LEDGER did not carry it.

    The capacity ledger's `start` row has no `selected_profile_id` field at all — its keys are
    (agent, cost_usd, count, event, log_file, mode, model, run_id, started_ts, target, task_type,
    ts). So `profile_ids` below was ALWAYS empty and the resolution branch was structurally dead:
    250 marker backfills, 0 resolved, 0 unresolved, every time. Another gate whose drain could
    never run.

    `execution_attempts` already knows, because `offload` wrote the profile onto the attempt row it
    created. Reading it there needs no dispatcher change AND works retroactively on attempts already
    on record, which a new ledger field could never do.
    """
    with closing(feedback._conn()) as c, c:
        row = c.execute(
            "SELECT profile_id FROM execution_attempts WHERE run_id=? AND operation_role='worker' "
            "AND profile_id IS NOT NULL AND resolved_model IS NULL "
            "ORDER BY attempt_ordinal DESC LIMIT 1",
            (run_id,),
        ).fetchone()
    return str(row[0]) if row and row[0] else None


def _provider_for_profile(profile_id: str) -> str:
    """The profile's own provider. Read from the immutable registry, never guessed from the model
    string -- `complete_profile_attempt` refuses a resolved model with no provider, and inventing
    one would put a fabricated field beside a real one."""
    return str(execution_profiles.get_profile(profile_id)["provider"])


def _workspace_from_rows(run_rows) -> str | None:
    """The run's own workspace, recovered from the `offload:<path>` target it already records.

    `dispatcher.offload` has always written `target = f"offload:{run_cwd}"`, so the join key to the
    agent's session log was in the database the whole time -- 1,614 offload runs carry it. Nothing
    read it, which is why `resolved_model` had no writer outside the quarantined trial bridge.
    """
    for row in run_rows:
        value = str(row.get("target") or "")
        if value.startswith("offload:/"):
            return value[len("offload:") :]
    return None


def _run_routing_metadata(run_id: str) -> dict:
    with closing(feedback._conn()) as c, c:
        row = c.execute("SELECT routing_metadata FROM runs WHERE run_id=?", (run_id,)).fetchone()
    return feedback._routing_metadata_dict(row[0] if row else None)


def _trusted_owner_question_scope(
    run_id: str, run_rows, run_target: str
) -> tuple[str | None, str | None, bool]:
    """Repo/target for harvest. Agent OWNER_QUESTION JSON is never used for routing."""
    target = str(run_target or "")
    if target.startswith("offload:"):
        subject = feedback.work_item_subject(_run_routing_metadata(run_id).get("subject_id"))
        workspace = _workspace_from_rows(run_rows)
        if subject:
            repo = subject.split("#", 1)[0]
            return subject, repo, True
        repo = repo_knowledge._repo_from_git_remote(Path(workspace)) if workspace else ""
        if repo:
            return target, repo, True
        return target, None, False
    question_target = target or None
    question_repo = target.split("#")[0].split(" ")[0] if "/" in (target or "") else None
    if str(question_target or "") in feedback.OWNER_QUESTION_REJUDGE_TARGETS:
        return question_target, question_repo, False
    deliverable = feedback.owner_question_reachable(repo=question_repo, target=question_target)
    return question_target, question_repo, deliverable


def _cli_identity_for_run(run_rows, started_ts: int | None = None, log_file=None) -> dict:
    """CLI-reported identity for a run, or a NAMED reason there is none.

    Never guesses. A seat whose CLI leaves no per-session log returns the reason and the attempt
    stays unresolved -- `fallback_reason` then says which seat and why, instead of the single
    undifferentiated `resolved_model_not_reported_by_completion` that every seat used to get.

    `log_file` is the run's own dispatch log, which is what lets the gemini seat read the model from
    THIS run's agy log instead of matching a conversation store by workspace and window.
    """
    agent = next((str(row.get("agent")) for row in run_rows if row.get("agent")), "")
    if not agent:
        return {"model": None, "cli_version": None, "source": None, "reason": "no_agent_on_run"}
    return adapters.cli_reported_model(
        agent, _workspace_from_rows(run_rows), started_ts=started_ts, log_file=log_file
    )


def _scrub_run_segment(log_file: str | None, run_id: str, started_ts: int | None) -> int:
    """Mask credentials in THIS run's own segment of its log, in place, and say so in the log.

    A detached wrapper sends the agent's stdout straight into the file, so no Python reads it
    before it lands; this step runs right after the agent exits, the first moment the segment can
    be masked. Two experiment arms of 2026-07-09 printed the live GitHub token into exactly such a
    log. The scrub runs from this run's header to the end of the file
    (credential_redaction.segment_span), never over what earlier runs wrote, and a run started
    before CREDENTIAL_SCRUB_SINCE (or with no start at all) is never scrubbed: files that already
    held a token are the owner's to clean, not this step's. Returns how many strings were masked;
    never fatal to the completion step."""
    if not log_file:
        return 0
    if started_ts is None or started_ts < CREDENTIAL_SCRUB_SINCE:
        return 0
    result = credential_redaction.scrub_file(log_file, run_id=run_id)
    if result["status"] == "disabled":
        print(
            f"credential redaction DISABLED by {credential_redaction.REDACTION_DISABLED_ENV}=1: "
            "this run's log segment is unmasked",
            file=sys.stderr,
        )
    elif result["status"] in ("error", "too_large"):
        print(
            f"warn: this run's log segment was not scrubbed ({result['status']}"
            f"{': ' + result['error'] if result.get('error') else ''})",
            file=sys.stderr,
        )
    elif result["redacted"]:
        print(
            "credentials masked in this run's log segment: "
            + credential_redaction.describe(result["kinds"]),
            file=sys.stderr,
        )
    return int(result.get("redacted") or 0)


def record_completion(
    run_id: str,
    agent: str,
    target: str | None = None,
    mode: str | None = None,
    task_type: str | None = None,
    log_file: str | None = None,
    started_ts: int | None = None,
    selected_profile_id: str | None = None,
    requested_model: str | None = None,
    resolved_provider: str | None = None,
    resolved_model: str | None = None,
    policy_version: str | None = None,
    propensity: float | None = None,
    subject_id: str | None = None,
    arm_id: str | None = None,
    exit_code: int | None = None,
    workspace: str | None = None,
    cursor_json_output: bool = False,
) -> None:
    # FIRST, before anything below reads the log: the incident classifier, the reconcile pass and
    # anyone who opens the file all see the masked segment.
    credentials_redacted = _scrub_run_segment(log_file, run_id, started_ts)
    if selected_profile_id:
        probe_reason = None
        target_text = str(target or "")
        probe_workspace = (
            target_text[len("offload:") :]
            if target_text.startswith("offload:/")
            else (str(workspace).strip() if workspace is not None else "")
        )
        if not resolved_model and probe_workspace:
            # Last chance to record real provenance before the attempt completes unresolved
            # forever: ask the agent's own CLI log what served this run. Only fills a field the
            # caller left EMPTY -- an explicitly supplied resolved_model always wins, because the
            # caller may have provenance this reader cannot see.
            probed = adapters.cli_reported_model(
                agent, probe_workspace, started_ts=started_ts, log_file=log_file
            )
            probe_reason = probed.get("reason")
            if probed.get("model"):
                resolved_model = probed["model"]
                resolved_provider = resolved_provider or _provider_for_profile(selected_profile_id)
        if resolved_model:
            if not resolved_provider:
                raise ValueError("resolved_model completion evidence requires resolved_provider")
            feedback.complete_profile_attempt(
                run_id,
                selected_profile_id=selected_profile_id,
                resolved_provider=resolved_provider,
                resolved_model=resolved_model,
                completed_ts=int(time.time()),
            )
        else:
            feedback.complete_profile_attempt_unresolved(
                run_id,
                selected_profile_id=selected_profile_id,
                # NAME THE SEAT. `resolved_model_not_reported_by_completion` was identical for a
                # seat whose CLI cannot report and a seat whose log simply was not found -- one is
                # permanent and one is a bug, and they read the same. The suffix separates them.
                fallback_reason=(
                    f"resolved_model_not_reported_by_completion:{probe_reason}"
                    if probe_reason
                    else "resolved_model_not_reported_by_completion"
                )[:200],
                completed_ts=int(time.time()),
            )
    # Hook: Classify log file for rate-limit/capacity incidents on completion
    if log_file:
        log_path = Path(log_file)
        if log_path.exists():
            seg = _log_segment(log_path, run_id, _completion_writers(log_path, run_id))
            _classify_run_log_segment(
                seg,
                agent,
                run_id,
                target,
                log_path,
                successful=(exit_code == 0 if exit_code is not None else None),
            )
            if agent == "cursor" and cursor_json_output:
                result = adapters.cursor_json_result(seg)
                if result is not None:
                    print("\n" + credential_redaction.redact(result["result"]))
    adapters.record_ledger(
        agent,
        count=0,
        cost_usd=0.0,
        event="complete",
        run_id=run_id,
        target=target,
        mode=mode,
        task_type=task_type,
        log_file=log_file,
        started_ts=started_ts,
        selected_profile_id=selected_profile_id,
        requested_model=requested_model,
        resolved_provider=resolved_provider,
        resolved_model=resolved_model,
        policy_version=policy_version,
        propensity=propensity,
        causal_context={
            key: value
            for key, value in {"subject_id": subject_id, "arm_id": arm_id}.items()
            if value
        }
        or None,
        credentials_redacted=credentials_redacted or None,
    )
    try:
        feedback.record_completion_event(
            run_id,
            event_type="completion",
            phase="execution",
            producer="ledger_reconcile",
            status="succeeded",
            payload={
                "workflow_ids": ["local-execution-ledger"],
                "result": {"status": "complete"},
            },
        )
    except Exception:
        # Capacity accounting must survive a best-effort evidence sink failure.
        pass
    # The branches this run pushed from its own worktree, read NOW because the next `fetch --prune`
    # deletes a merged branch's remote-tracking reflog (pushed_branches.py). Last and best-effort:
    # the accounting above never waits on it, and a failure is reported in the run's own log.
    if workspace:
        try:
            pushed_branches.record_at_completion(run_id, workspace, started_ts)
        except Exception as exc:  # noqa: BLE001 - never fatal to the completion step
            print(f"warn: push record not written for {run_id}: {exc}", file=sys.stderr)
        if task_type == "testgen":
            try:
                import testgen_gate  # noqa: PLC0415

                testgen_gate.record_at_completion(run_id, workspace, started_ts)
            except Exception as exc:  # noqa: BLE001 - never fatal to the completion step
                print(f"warn: gate record not written for {run_id}: {exc}", file=sys.stderr)


OWNER_QUESTION_CHECK_ENV = "ORCH_OWNER_QUESTION_CHECK"
OWNER_QUESTION_CHECK_CANDIDATE_MODELS = ("codex", "gemini", "claude", "cursor")
OWNER_QUESTION_CHECK_TIMEOUT_S = 180
OWNER_QUESTION_ERROR_RETRY_COOLDOWN_S = 3600


def _owner_question_check_enabled() -> bool:
    return os.environ.get(OWNER_QUESTION_CHECK_ENV, "1").strip().lower() not in {
        "0",
        "false",
        "off",
        "no",
    }


def _owner_question_check_prompt(row: dict[str, Any]) -> str:
    created = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(row.get("ts") or 0)))
    return "\n".join(
        [
            "You are checking whether a waiting owner question is already settled or still open.",
            "READ-ONLY ACCESS ONLY: do NOT create, edit, or delete files, and do NOT mutate GitHub "
            "(no comments, labels, merges, pushes, or issue/PR edits).",
            "",
            f"Question ID: {row.get('question_id')}",
            f"Repo: {row.get('repo') or '(none)'}",
            f"Target: {row.get('target') or '(none)'}",
            f"Raised: {created}",
            f"Question: {row.get('question')}",
            f"Default action: {row.get('default_action')}",
            "",
            "Check GitHub (read-only `gh` queries) and local repository/decision records to answer:",
            "Is this question `settled`, `open`, or `unclear`, and what shows it?",
            "",
            "Rules:",
            "- Answer `settled` ONLY if you can name concrete evidence: a merged PR (with PR number), "
            "a closed issue (with issue number), a commit SHA, or a recorded decision (with date/id/doc).",
            "- If the matter is still undecided or still live, answer `open`.",
            "- If you cannot verify either way, answer `unclear`.",
            "",
            "Output STRICT JSON only — no prose, no code fences:",
            '{"verdict": "settled|open|unclear", '
            '"evidence_kind": "merged_pr|closed_issue|commit|recorded_decision|none", '
            '"evidence": "<what shows it — name the merged PR, closed issue, commit, or recorded decision>"}',
        ]
    )


def _parse_owner_question_verdict(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    decoder = json.JSONDecoder()
    for start in (m.start() for m in re.finditer(r"\{", text)):
        try:
            obj, _ = decoder.raw_decode(text, start)
        except ValueError:
            continue
        if isinstance(obj, dict):
            verdict = str(obj.get("verdict") or "").strip().lower()
            if verdict in ("settled", "open", "unclear"):
                kind = str(obj.get("evidence_kind") or "").strip().lower()
                return {
                    "verdict": verdict,
                    "evidence": str(obj.get("evidence") or "").strip() or None,
                    "evidence_kind": (
                        kind if kind in feedback.OWNER_QUESTION_EVIDENCE_KINDS else None
                    ),
                }
    return None


def _owner_question_candidate_models(
    models: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Return eligible distinct read-only verification models in priority order."""
    if models is not None:
        return list(dict.fromkeys(str(m).strip() for m in models if str(m).strip()))
    try:
        import router

        cap = router.load_capacity()
    except Exception:
        router = None  # type: ignore[assignment]
        cap = {}
    chosen: list[str] = []
    for agent in OWNER_QUESTION_CHECK_CANDIDATE_MODELS:
        if router is not None and router._state(cap, agent) == "shed":
            continue
        if not adapters.local_launch(agent).get("launchable"):
            continue
        if adapters.write_boundary_unenforceable(agent) is not None:
            continue
        chosen.append(agent)
    return chosen


def select_owner_question_check_models(
    models: list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Select two distinct models capable of read-only verification."""
    return _owner_question_candidate_models(models)[: feedback.OWNER_QUESTION_SETTLED_MIN_MODELS]


def _run_owner_question_model_check(
    model: str,
    row: dict[str, Any],
    *,
    timeout: int = OWNER_QUESTION_CHECK_TIMEOUT_S,
) -> dict[str, Any]:
    """Ask one model with read-only access whether an owner question is settled, open, or unclear."""
    import dispatcher
    import partitioned_review

    prompt = _owner_question_check_prompt(row)
    subject = feedback.work_item_subject(row.get("target")) or row.get("repo")
    mode = "assess" if model == "codex" else "full"
    boundary = partitioned_review.diff_review_boundary(model)
    with tempfile.TemporaryDirectory(prefix="owner-q-check-") as scratch:
        out = dispatcher.offload(
            model,
            prompt,
            cwd=scratch,
            mode=mode,
            timeout=timeout,
            write_boundary=boundary,
            task_type="review",
            subject_id=subject,
        )
    if out.get("exit") != 0:
        err = out.get("error") or out.get("refused") or f"exit={out.get('exit')}"
        return {"verdict": "error", "evidence": str(err)[:300], "evidence_kind": None}
    parsed = _parse_owner_question_verdict(str(out.get("output") or ""))
    if parsed is None:
        return {
            "verdict": "error",
            "evidence": "unparseable verdict output",
            "evidence_kind": None,
        }
    return parsed


def check_owner_questions(
    *,
    now: int | None = None,
    dry_run: bool = False,
    models: list[str] | tuple[str, ...] | None = None,
    checker: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
    timeout: int = OWNER_QUESTION_CHECK_TIMEOUT_S,
) -> dict[str, Any]:
    """Check the questions `owner_questions_for_session` would offer next that have no verdict
    from the last 24 hours, using two distinct read-only models. At most 8 questions a week are
    checked for the first time, matching `OWNER_QUESTION_WEEKLY_ASKS`."""
    ref_now = int(now if now is not None else time.time())
    weekly_limit = feedback.OWNER_QUESTION_WEEKLY_FIRST_CHECKS
    base: dict[str, Any] = {
        "checked": 0,
        "settled": 0,
        "candidates": 0,
        "skipped_weekly_limit": 0,
        "first_checks_in_week": 0,
        "weekly_limit": weekly_limit,
        "models": [],
        "model_errors": 0,
        "skipped_reason": None,
    }
    if not _owner_question_check_enabled():
        base["skipped_reason"] = f"{OWNER_QUESTION_CHECK_ENV}=0"
        return base
    if not feedback.DB_PATH.exists():
        base["skipped_reason"] = "brain absent"
        return base
    try:
        view = feedback.owner_questions_for_session(ref_now, mark_repeats=not dry_run)
    except Exception as exc:  # noqa: BLE001 - never break reconcile on read failure
        base["skipped_reason"] = f"unreadable: {type(exc).__name__}: {exc}"[:200]
        return base
    selected = list(view.get("selected") or [])
    need_check = [
        row
        for row in selected
        if not feedback.owner_question_has_recent_check(row["question_id"], now=ref_now)
    ]
    base["candidates"] = len(need_check)
    first_checked_week = feedback.owner_question_first_checks_in_window(now=ref_now)
    base["first_checks_in_week"] = first_checked_week
    if not need_check:
        return base

    to_check: list[dict[str, Any]] = []
    skipped_weekly_limit = 0
    planned_first_checks = first_checked_week
    for row in need_check:
        qid = row["question_id"]
        if feedback.owner_question_ever_checked(qid):
            to_check.append(row)
        elif planned_first_checks < weekly_limit:
            planned_first_checks += 1
            to_check.append(row)
        else:
            skipped_weekly_limit += 1
    base["skipped_weekly_limit"] = skipped_weekly_limit
    if dry_run:
        base["would_check"] = len(to_check)
        return base
    if not to_check:
        base["skipped_reason"] = "weekly first-time check limit reached"
        return base

    candidate_models = _owner_question_candidate_models(models)
    if models is not None:
        candidate_models = candidate_models[: feedback.OWNER_QUESTION_SETTLED_MIN_MODELS]
    base["models"] = candidate_models[: feedback.OWNER_QUESTION_SETTLED_MIN_MODELS]
    if len(candidate_models) < feedback.OWNER_QUESTION_SETTLED_MIN_MODELS:
        base["skipped_reason"] = "fewer than 2 read-only models available"
        return base

    run_fn = checker or (lambda m, row: _run_owner_question_model_check(m, row, timeout=timeout))
    checked = 0
    settled = 0
    model_errors = 0
    skipped_error_cooldown = 0
    used_models: list[str] = []
    for row in to_check:
        qid = row["question_id"]
        recent = feedback.owner_question_checks_for(
            qid, now=ref_now, ttl_s=feedback.OWNER_QUESTION_CHECK_TTL_S
        )
        latest_by_model: dict[str, dict[str, Any]] = {}
        for rec in recent:
            mkey = str(rec["model"])
            if mkey not in latest_by_model:
                latest_by_model[mkey] = rec
        valid_models = {
            mkey
            for mkey, rec in latest_by_model.items()
            if rec.get("verdict") in ("settled", "open", "unclear")
        }
        needed = max(0, feedback.OWNER_QUESTION_SETTLED_MIN_MODELS - len(valid_models))
        if needed == 0:
            continue
        ran_for_row = 0
        collected_valid = 0
        for model in candidate_models:
            if collected_valid >= needed:
                break
            if model in valid_models:
                continue
            prev = latest_by_model.get(model)
            if (
                prev is not None
                and prev.get("verdict") == "error"
                and (ref_now - int(prev.get("checked_ts") or 0))
                < OWNER_QUESTION_ERROR_RETRY_COOLDOWN_S
            ):
                continue
            if model not in used_models:
                used_models.append(model)
            ran_for_row += 1
            try:
                res = run_fn(model, row)
                if not isinstance(res, dict):
                    raise ValueError("checker returned non-dict result")
                verdict = str(res.get("verdict") or "error").strip().lower()
                if verdict not in feedback.OWNER_QUESTION_CHECK_VERDICTS:
                    verdict = "error"
                evidence = res.get("evidence")
                evidence_kind = res.get("evidence_kind")
            except Exception as exc:  # noqa: BLE001 - a model failure leaves question eligible
                verdict = "error"
                evidence = f"{type(exc).__name__}: {exc}"[:300]
                evidence_kind = None
            if verdict == "error":
                model_errors += 1
            else:
                collected_valid += 1
                valid_models.add(model)
            feedback.record_owner_question_check(
                qid,
                model,
                verdict,
                evidence,
                evidence_kind=evidence_kind,
                checked_ts=ref_now,
                evaluate=False,
            )
        if ran_for_row == 0:
            skipped_error_cooldown += 1
            continue
        evaluation = feedback.evaluate_owner_question_checks(qid, now=ref_now)
        checked += 1
        if evaluation.get("settled"):
            settled += 1
    if used_models:
        base["models"] = used_models
    base["checked"] = checked
    base["settled"] = settled
    base["model_errors"] = model_errors
    base["skipped_error_cooldown"] = skipped_error_cooldown
    base["first_checks_in_week"] = feedback.owner_question_first_checks_in_window(now=ref_now)
    return base


def reconcile(
    ledger: Path | None = None,
    *,
    dry_run: bool = False,
    strict: bool = False,
    owner_question_check_models: list[str] | tuple[str, ...] | None = None,
    owner_question_checker: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    path = _ledger_path(ledger)
    rows, errors = _read_ledger(path)
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    skipped: dict[str, int] = defaultdict(int)
    vibe_errors_seen: set[str] = set()  # each unreadable session file reported once per pass
    for row in rows:
        run_id = row.get("run_id")
        if not isinstance(run_id, str) or not run_id.strip():
            skipped["missing_run_id"] += 1
            continue
        grouped[run_id].append(row)

    known = _known_runs()
    sources = _cost_sources()
    protected_sources = {"ccusage", "imputed:subscription", adapters.VIBE_SESSION_COST_SOURCE}
    writers_by_log = _writers_by_log(rows)
    written = 0
    marker_backfills = 0
    profile_unresolved_backfills = 0
    profile_resolved_backfills = 0
    infra_classified = 0
    infra_unattributed_marker_rc = 0
    resume_tokens_captured = 0
    owner_questions_recorded = 0
    log_costs_harvested = 0
    telemetry_runs_backfilled = 0
    rate_incident_classified = 0
    # Every key present from the start, so a pass with nothing to classify prints zeros: an absent
    # key would read as "not measured", which is the opposite of good news.
    provider_limit_deaths = {"seen": 0, **{bucket: 0 for bucket in PROVIDER_LIMIT_BUCKETS}}
    prepared: list[dict[str, Any]] = []

    for run_id, run_rows in sorted(grouped.items()):
        if run_id not in known:
            telemetry_rows = [row for row in run_rows if row.get("event") == "telemetry_error"]
            has_run_evidence = any(row.get("event") in {"start", "complete"} for row in run_rows)
            if telemetry_rows and not has_run_evidence:
                skipped["telemetry_error_without_run_evidence"] += 1
                continue
            if telemetry_rows and not dry_run:
                telemetry = telemetry_rows[-1]
                try:
                    feedback.record_run(
                        run_id,
                        telemetry.get("target") or "unknown-target",
                        telemetry.get("task_type") or "delegated",
                        telemetry.get("agent") or "unknown",
                        mode=telemetry.get("mode") or "local",
                        reasoning_level=telemetry.get("reasoning_level"),
                        model=telemetry.get("model"),
                        rationale="ledger telemetry_error decision backfill",
                    )
                    known.add(run_id)
                    telemetry_runs_backfilled += 1
                except Exception:
                    skipped["telemetry_error_backfill_failed"] += 1
                    continue
            elif telemetry_rows:
                skipped["telemetry_error_backfill_ready"] += 1
                continue
            else:
                skipped["unknown_run_id"] += 1
                continue
        log_file = _latest_log_file(run_rows)
        writers = _log_writers(writers_by_log, log_file, run_id) if log_file else None
        # Before the cost-source skip below, on purpose: whether a run did any work has nothing to
        # do with which cost row it got, and that skip ends the run's whole pass.
        if log_file is not None:
            refusal = provider_limit_before_work(_log_segment(log_file, run_id, writers))
            if refusal is not None:
                provider_limit_deaths["seen"] += 1
                bucket = _settle_provider_limit_death(run_id, refusal, dry_run=dry_run)
                provider_limit_deaths[bucket] += 1
        existing_source = sources.get(run_id)
        # Only a PRICED terminal result is protected (completion evidence can arrive after it). An
        # unmeasured one is re-read every pass, so a parser that learns to price it backfills it.
        protected_cursor_cost = existing_source == adapters.CURSOR_CLI_COST_SOURCE
        cursor_json_output = any(
            row.get("agent") == "cursor" and row.get("cursor_json_output") is True
            for row in run_rows
        )
        vibe_run = any(row.get("agent") == "vibe" for row in run_rows)
        if existing_source in protected_sources or (
            existing_source == "langsmith" and not cursor_json_output and not vibe_run
        ):
            skipped[f"{existing_source}_cost_exists"] += 1
            continue
        if log_file is not None and not dry_run:
            seg = _log_segment(log_file, run_id, writers)
            target = next((str(r.get("target")) for r in run_rows if r.get("target")), "")
            if not protected_cursor_cost:
                agent = next((str(r.get("agent")) for r in run_rows if r.get("agent")), "")
                completion_exit = next(
                    (r.get("exit") for r in reversed(run_rows) if r.get("event") == "complete"),
                    None,
                )
                try:
                    successful = int(completion_exit) == 0 if completion_exit is not None else None
                except (TypeError, ValueError):
                    successful = None
                # Hook: Classify log segment for rate-limit/capacity incidents
                rate_evidence = _classify_run_log_segment(
                    seg, agent, run_id, target, log_file, shed=False, successful=successful
                )
                if rate_evidence:
                    rate_incident_classified += 1
                tok = _resume_token_from_segment(seg)
                if tok is not None:
                    kind, token = tok
                    try:
                        feedback.record_resume_token(
                            run_id, agent, kind, token, cwd=str(log_file.parent)
                        )
                        resume_tokens_captured += 1
                    except Exception:
                        pass
            # The decoded Cursor message can reach the log after the result has been priced.
            for q in _owner_questions_from_segment(seg):
                try:
                    question_target, question_repo, deliverable = _trusted_owner_question_scope(
                        run_id, run_rows, target
                    )
                    res = feedback.record_owner_question(
                        q.get("question"),
                        q.get("default"),
                        run_id=run_id,
                        target=question_target,
                        repo=question_repo,
                        options=q.get("options"),
                        expires_days=float(q.get("expires_days") or 7),
                        deliverable=deliverable,
                    )
                    if not res.get("deduped"):
                        owner_questions_recorded += 1
                except Exception:
                    pass
        source = "ledger"
        if protected_cursor_cost:
            # Completion evidence can arrive after the terminal JSON was priced.
            tokens_in, tokens_out, cost_usd = None, None, None
        elif cursor_json_output:
            seg = _log_segment(log_file, run_id, writers) if log_file is not None else []
            result = adapters.cursor_json_result(seg)
            if result is None and existing_source == "langsmith":
                skipped["langsmith_cost_exists"] += 1
                continue
            tokens_in, tokens_out, cost_usd = None, None, None
            if result is not None:
                requested = next(
                    (
                        str(r.get("requested_model") or r.get("model"))
                        for r in run_rows
                        if r.get("event") == "start"
                        and (r.get("requested_model") or r.get("model"))
                    ),
                    None,
                )
                tokens_in, tokens_out, cost_usd, source = adapters.cursor_result_cost(
                    result, requested
                )
                if cost_usd is not None:
                    log_costs_harvested += 1
            if (
                existing_source in adapters.CURSOR_CLI_COST_SOURCES
                and source != adapters.CURSOR_CLI_COST_SOURCE
            ):
                # Still unpriceable: keep the recorded absence rather than rewrite it every pass.
                skipped[f"{existing_source}_cost_exists"] += 1
                continue
        else:
            tokens_in, tokens_out = _log_usage(log_file, run_id, writers)
            cost_usd = sum(float(_number(r.get("cost_usd")) or 0.0) for r in run_rows)
            log_cost = _log_cost_usd(log_file, run_id, writers)
            if log_cost > cost_usd:  # 16(j): the agent's own reported dollars beat ledger zeros
                cost_usd = log_cost
                log_costs_harvested += 1
            vibe_errors: list[str] = []
            vibe = _vibe_run_cost(run_rows, log_file, run_id, writers, vibe_errors)
            fresh = [m for m in dict.fromkeys(vibe_errors) if m not in vibe_errors_seen]
            if fresh:
                vibe_errors_seen.update(fresh)
                skipped["vibe_session_unreadable"] += len(fresh)
                for message in fresh[:3]:
                    print(
                        f"ledger_reconcile: vibe pricing evidence unreadable: {message}",
                        file=sys.stderr,
                    )
            if vibe is not None:  # Vibe's own session record (P3 gap C, 2026-11-27)
                tokens_in, tokens_out, cost_usd, source = vibe
                log_costs_harvested += 1
            elif existing_source == "langsmith":
                skipped["langsmith_cost_exists"] += 1
                continue
        latency_s = _latency_s(run_rows)
        marker = _done_marker(log_file, run_id)
        marker_rc = marker.get("rc") if marker is not None else None
        if marker is not None and not any(r.get("event") == "complete" for r in run_rows):
            # No ndjson complete event — the python completion step was likely killed (audit F2).
            # Fall back to the shell-native done marker for latency/exit before giving up.
            starts = [
                int(r.get("ts") or 0) for r in run_rows if r.get("event") == "start" and r.get("ts")
            ]
            marker_ts = int(_number(marker.get("ts")) or 0)
            if starts and marker_ts:
                latency_s = float(max(0, marker_ts - min(starts)))
            marker_backfills += 1
            profile_ids = {
                str(row.get("selected_profile_id"))
                for row in run_rows
                if row.get("event") == "start" and row.get("selected_profile_id")
            }
            if len(profile_ids) > 1:
                raise ValueError(f"run {run_id} changed selected profile in capacity ledger")
            if not profile_ids:
                # Fall back to what the attempt itself recorded; see _profile_id_from_attempt.
                from_attempt = _profile_id_from_attempt(run_id)
                if from_attempt:
                    profile_ids = {from_attempt}
            if profile_ids and not dry_run:
                # RESOLVE IF THE CLI SAID SO, otherwise stay unresolved with the seat NAMED.
                # This branch used to complete every seat unresolved unconditionally, so
                # `execution_attempts.resolved_model` had no writer at all and
                # `unresolved_model_provenance` was unavoidable on every event in the system.
                started = min(
                    (
                        int(r.get("ts") or 0)
                        for r in run_rows
                        if r.get("event") == "start" and r.get("ts")
                    ),
                    default=None,
                )
                identity = _cli_identity_for_run(run_rows, started_ts=started, log_file=log_file)
                selected = next(iter(profile_ids))
                if identity.get("model"):
                    feedback.complete_profile_attempt(
                        run_id,
                        selected_profile_id=selected,
                        resolved_provider=_provider_for_profile(selected),
                        resolved_model=identity["model"],
                        completed_ts=marker_ts or int(time.time()),
                    )
                    profile_resolved_backfills += 1
                else:
                    feedback.complete_profile_attempt_unresolved(
                        run_id,
                        selected_profile_id=selected,
                        fallback_reason=(
                            f"resolved_model_not_reported_marker_backfill:"
                            f"{identity.get('reason') or 'unknown'}"
                        )[:200],
                        completed_ts=marker_ts or int(time.time()),
                    )
                    profile_unresolved_backfills += 1
        # item 9 two-tier enum: rc>128 means the AGENT process died by SIGNAL — its non-merged
        # outcome is infrastructure noise, not capability evidence; classify so learners skip it.
        # Eventual-consistent: if the outcome row doesn't exist yet, a later daily pass catches it.
        # Only a marker that says its rc is the agent's may say so. A dispatch marker written
        # before 2026-10-04 holds the claims release's status under the same key: all 31 live
        # rc=137 markers were the release SIGKILLed after its agent had finished, and the six rows
        # they classified were every row this rule had ever classified. Such a marker is counted,
        # never classified: unknown is not a signal death.
        signal_rc = _signal_death_rc(marker)
        if signal_rc is not None and (marker or {}).get("rc_of") != adapters.MARKER_RC_OF_AGENT:
            infra_unattributed_marker_rc += 1
        elif signal_rc is not None and not dry_run:
            if feedback.mark_transient_infra(run_id, reason=f"marker rc={signal_rc}"):
                infra_classified += 1
        if protected_cursor_cost:
            if not dry_run and latency_s > 0:
                with closing(feedback._conn()) as c, c:
                    updated = c.execute(
                        "UPDATE costs SET latency_s=? WHERE run_id=? AND source IN (?,?,?) "
                        "AND COALESCE(latency_s,0) < ?",
                        (latency_s, run_id, *adapters.CURSOR_CLI_COST_SOURCES, latency_s),
                    )
                    written += updated.rowcount
            skipped[f"{existing_source}_cost_exists"] += 1
            continue
        if source == "ledger" and not (tokens_in or tokens_out or cost_usd or latency_s):
            skipped["no_measurement"] += 1
            continue
        record = {
            "run_id": run_id,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": round(cost_usd, 6) if cost_usd is not None else None,
            "latency_s": latency_s,
            "source": source,
            "marker_rc": marker_rc,
            "log_file": str(log_file) if log_file else None,
        }
        prepared.append(record)
        if not dry_run:
            feedback.record_cost(
                run_id,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost_usd=cost_usd,
                latency_s=latency_s,
                source=source,
            )
            written += 1

    owner_questions_expired = 0 if dry_run else feedback.expire_owner_questions()
    owner_questions_checked = check_owner_questions(
        dry_run=dry_run,
        models=owner_question_check_models,
        checker=owner_question_checker,
    )
    return {
        "dry_run": dry_run,
        "ledger": str(path),
        "rows_read": len(rows),
        "run_ids_seen": len(grouped),
        "prepared": len(prepared),
        "written_cost_rows": written,
        "marker_backfills": marker_backfills,
        "profile_unresolved_backfills": profile_unresolved_backfills,
        # Reported BESIDE the unresolved count, never instead of it: `resolved 2 /
        # unresolved 1414` is a coverage statement, while either number alone is not.
        "profile_resolved_backfills": profile_resolved_backfills,
        "infra_classified": infra_classified,
        # BESIDE it, never instead: markers whose rc reads as a signal death but is not the agent's
        # (written before the wrapper read the agent's status), so the rule above cannot use them.
        "infra_unattributed_marker_rc": infra_unattributed_marker_rc,
        # Runs whose own log shows the provider refusing them before any work, partitioned by why
        # each was or was not classified transient_infra (PROVIDER_LIMIT_BUCKETS).
        "provider_limit_deaths": provider_limit_deaths,
        "resume_tokens_captured": resume_tokens_captured,
        "owner_questions_recorded": owner_questions_recorded,
        "log_costs_harvested": log_costs_harvested,
        "telemetry_runs_backfilled": telemetry_runs_backfilled,
        "rate_incident_classified": rate_incident_classified,
        "owner_questions_expired": owner_questions_expired,
        "owner_questions_checked": owner_questions_checked,
        "costs": prepared,
        "skipped": dict(sorted(skipped.items())),
        "errors": errors,
        "strict_failed": strict and bool(errors),
    }


def _print_summary(summary: dict[str, Any], *, as_json: bool):
    if as_json:
        print(json.dumps(summary, indent=2, sort_keys=True))
        return
    action = "would write" if summary["dry_run"] else "wrote"
    print(
        f"ledger_reconcile: read {summary['rows_read']} row(s), saw "
        f"{summary['run_ids_seen']} run_id(s), {action} {summary['written_cost_rows']} cost row(s)"
    )
    deaths = summary["provider_limit_deaths"]
    print(
        "provider refusals before any work: "
        + ", ".join(f"{key} {deaths[key]}" for key in ("seen", *PROVIDER_LIMIT_BUCKETS))
    )
    print(
        f"agent signal deaths: classified {summary['infra_classified']}, marker rc not the "
        f"agent's {summary['infra_unattributed_marker_rc']}"
    )
    oq_check = summary.get("owner_questions_checked")
    if isinstance(oq_check, dict):
        skip_note = (
            f", skipped ({oq_check['skipped_reason']})" if oq_check.get("skipped_reason") else ""
        )
        print(
            f"owner questions check: checked {oq_check.get('checked', 0)}, "
            f"settled {oq_check.get('settled', 0)}, "
            f"first-time {oq_check.get('first_checks_in_week', 0)}/"
            f"{oq_check.get('weekly_limit', feedback.OWNER_QUESTION_WEEKLY_FIRST_CHECKS)}"
            f"{skip_note}"
        )
    if summary["skipped"]:
        print(f"skipped: {json.dumps(summary['skipped'], sort_keys=True)}")
    if summary["errors"]:
        print("errors:")
        for error in summary["errors"]:
            print(f"- {error}")


def _selftest():
    tmp = Path(tempfile.mkdtemp(prefix="ledger-reconcile-selftest-"))
    old_db = feedback.DB_PATH
    old_handoff, old_ledger = adapters.HANDOFF, adapters.LEDGER
    old_check_env = os.environ.get(OWNER_QUESTION_CHECK_ENV)
    incident_paths = ("HANDOFF", "INCIDENT_FILE", "LOCK_FILE", "SHED_DIR")
    old_incident_paths = {name: getattr(rate_incidents, name) for name in incident_paths}
    try:
        os.environ[OWNER_QUESTION_CHECK_ENV] = "0"
        feedback.DB_PATH = tmp / "orchestrator.db"
        adapters.HANDOFF = tmp
        adapters.LEDGER = tmp / "capacity-ledger.ndjson"
        # A refusal records an incident and may shed the seat: never in the real handoff dir.
        rate_incidents.HANDOFF = tmp
        rate_incidents.INCIDENT_FILE = tmp / "rate-limit-incidents.ndjson"
        rate_incidents.LOCK_FILE = tmp / "rate-limit-incidents.ndjson.lock"
        rate_incidents.SHED_DIR = tmp / "capacity-shed"
        feedback.record_run("local-1", "stranske/Repo#1", "implement", "codex", mode="local")
        feedback.record_run("remote-1", "stranske/Repo#2", "implement", "codex", mode="remote")
        feedback.record_run("ccusage-1", "stranske/Repo#3", "implement", "codex", mode="local")
        feedback.record_cost("remote-1", tokens_in=10, tokens_out=5, source="langsmith")
        feedback.record_cost("ccusage-1", tokens_in=20, tokens_out=10, source="ccusage")

        log = tmp / "local.log"
        log.write_text(
            "=== 2026-06-16T00:00:00Z dispatch codex/full -> stranske/Repo#1 "
            "[implement] cwd=/tmp run_id=local-1 ===\n"
            + json.dumps(
                {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 50}}
            )
            # A pytest banner is the run's own output, not the end of its segment.
            + "\n"
            + "=" * 30
            + " 3 passed in 0.12s "
            + "=" * 30
            + "\n"
            + json.dumps(
                {
                    "type": "turn.completed",
                    "usage": {"prompt_tokens": 200, "completion_tokens": 100},
                }
            )
            + "\n"
        )
        adapters.record_ledger(
            "codex",
            count=1,
            event="start",
            run_id="local-1",
            target="stranske/Repo#1",
            log_file=str(log),
            ts=100,
        )
        record_completion(
            "local-1", "codex", "stranske/Repo#1", "full", "implement", str(log), started_ts=100
        )
        adapters.record_ledger(
            "codex",
            count=1,
            event="start",
            run_id="remote-1",
            target="stranske/Repo#2",
            log_file=str(log),
            ts=100,
        )
        adapters.record_ledger(
            "codex",
            count=1,
            event="start",
            run_id="ccusage-1",
            target="stranske/Repo#3",
            log_file=str(log),
            ts=100,
        )
        adapters.record_ledger(
            "codex",
            count=1,
            event="start",
            run_id="unknown-1",
            target="stranske/Repo#3",
            log_file=str(log),
            ts=100,
        )

        dry = reconcile(adapters.LEDGER, dry_run=True)
        assert dry["prepared"] == 1 and dry["written_cost_rows"] == 0, dry
        cost = dry["costs"][0]
        assert (
            cost["run_id"] == "local-1" and cost["tokens_in"] == 300 and cost["tokens_out"] == 150
        ), cost
        assert (
            dry["skipped"]["langsmith_cost_exists"] == 1
            and dry["skipped"]["ccusage_cost_exists"] == 1
        ), dry
        assert dry["skipped"]["unknown_run_id"] == 1, dry

        # F2 (2026-07-03 audit): a run whose python completion was SIGKILLed leaves NO complete
        # event — the shell-native done marker (adapters.done_marker_cmd) must still let reconcile
        # recover latency/exit instead of dropping the run's telemetry.
        feedback.record_run("killed-1", "stranske/Repo#4", "implement", "codex", mode="local")
        klog = tmp / "killed.log"
        klog.write_text(
            "=== 2026-06-16T00:00:00Z dispatch codex/full -> stranske/Repo#4 "
            "[implement] cwd=/tmp run_id=killed-1 ===\n"
        )
        adapters.record_ledger(
            "codex",
            count=1,
            event="start",
            run_id="killed-1",
            target="stranske/Repo#4",
            log_file=str(klog),
            ts=100,
        )
        done_dir = klog.parent / "done"
        done_dir.mkdir(exist_ok=True)
        (done_dir / "killed-1.json").write_text(
            json.dumps({"run_id": "killed-1", "rc": 137, "rc_of": "agent", "ts": 160})
        )
        # The same rc in a marker that does not say whose it is: the dispatch wrapper wrote these
        # until 2026-10-04 with its claim release's status, so it is never read as the agent's.
        feedback.record_run("released-1", "stranske/Repo#5", "implement", "cursor", mode="local")
        adapters.record_ledger(
            "cursor",
            count=1,
            event="start",
            run_id="released-1",
            target="stranske/Repo#5",
            log_file=str(klog),
            ts=100,
        )
        (done_dir / "released-1.json").write_text(
            json.dumps({"run_id": "released-1", "rc": 137, "ts": 170})
        )

        # item 9: the killed run's non-merged outcome must get classified transient_infra from
        # the marker's rc=137 during the real (non-dry) reconcile below.
        feedback.record_outcome(
            "killed-1", adjudicated_verdict="FAIL", merged=False, durability="abandoned"
        )
        feedback.record_outcome(
            "released-1", adjudicated_verdict="FAIL", merged=False, durability="abandoned"
        )

        summary = reconcile(adapters.LEDGER)
        assert summary["written_cost_rows"] == 3, summary
        assert summary["marker_backfills"] == 2, summary
        assert summary["infra_classified"] == 1, summary
        assert summary["infra_unattributed_marker_rc"] == 1, summary
        with feedback._conn() as c:
            fc = c.execute(
                "SELECT failure_class, notes FROM outcomes WHERE run_id='killed-1'"
            ).fetchone()
            unattributed = c.execute(
                "SELECT failure_class FROM outcomes WHERE run_id='released-1'"
            ).fetchone()
        assert fc and fc[0] == "transient_infra" and "marker rc=137" in (fc[1] or ""), fc
        assert unattributed == (None,), ("a release's rc classified the agent", unattributed)
        with feedback._conn() as c:
            row = c.execute(
                "SELECT tokens_in, tokens_out, source FROM costs WHERE run_id='local-1'"
            ).fetchone()
            remote = c.execute("SELECT source FROM costs WHERE run_id='remote-1'").fetchone()
            ccusage = c.execute("SELECT source FROM costs WHERE run_id='ccusage-1'").fetchone()
            killed = c.execute(
                "SELECT latency_s, source FROM costs WHERE run_id='killed-1'"
            ).fetchone()
        assert row == (300, 150, "ledger"), row
        assert remote == ("langsmith",), remote
        assert ccusage == ("ccusage",), ccusage
        assert killed == (60.0, "ledger"), killed
        killed_prepared = [r for r in summary["costs"] if r["run_id"] == "killed-1"]
        assert killed_prepared and killed_prepared[0]["marker_rc"] == 137, killed_prepared

        # 16f/16h harvest: the run's log segment yields a resume token and an owner question;
        # the question's default auto-ratifies once expired.
        feedback.record_run("harvest-1", "stranske/Repo#5", "implement", "claude", mode="local")
        hlog = tmp / "harvest.log"
        hlog.write_text(
            "=== 2026-06-16T00:00:00Z dispatch claude/full -> stranske/Repo#5 "
            "[implement] cwd=/tmp run_id=harvest-1 ===\n"
            + json.dumps({"type": "system", "session_id": "0a1b2c3d-1111-2222-3333-444455556666"})
            + "\n"
            + 'OWNER_QUESTION: {"question": "Rename the CLI flag?", "default": "keep old name", "expires_days": -1}\n'
            + json.dumps(
                {
                    "type": "result",
                    "total_cost_usd": 0.4321,
                    "usage": {"input_tokens": 10, "output_tokens": 5},
                }
            )
            + "\n"
        )
        adapters.record_ledger(
            "claude",
            count=1,
            event="start",
            run_id="harvest-1",
            target="stranske/Repo#5",
            log_file=str(hlog),
            ts=100,
        )
        record_completion(
            "harvest-1", "claude", "stranske/Repo#5", "full", "implement", str(hlog), started_ts=100
        )
        hsum = reconcile(adapters.LEDGER)
        assert hsum["resume_tokens_captured"] == 1, hsum
        assert hsum["owner_questions_recorded"] == 1, hsum
        assert hsum["owner_questions_expired"] == 1, hsum  # expires_days=-1 -> ratified same pass
        hint = feedback.resume_hint("harvest-1")
        assert hint and hint["kind"] == "claude_session" and "0a1b2c3d" in hint["command"], hint
        # 16(j): the agent's own reported dollars land in the cost row (ledger rows were $0)
        assert hsum["log_costs_harvested"] == 1, hsum
        with feedback._conn() as c:
            hcost = c.execute("SELECT cost_usd FROM costs WHERE run_id='harvest-1'").fetchone()
        assert hcost and abs(hcost[0] - 0.4321) < 1e-9, hcost
        decisions = feedback.owner_decisions_for(repo="stranske/Repo")
        assert any(
            d["decision"] == "keep old name" and d["source"] == "default_ratified"
            for d in decisions
        ), decisions

        # A run the provider refused before any work (codex exits 0, so no rc>128 marker): its
        # FAIL leaves the learners, a merged PASS is left as recorded, and both are counted.
        refusal = "You've hit your usage limit. Try again at Jan 5th, 2099 3:11 AM."
        for run_id, merged in (("refused-1", False), ("refused-2", True)):
            feedback.record_run(run_id, "stranske/Repo#6", "testgen", "codex", mode="local")
            feedback.record_outcome(
                run_id,
                adjudicated_verdict="PASS" if merged else "FAIL",
                merged=merged,
                durability="durable" if merged else "abandoned",
            )
            rlog = tmp / f"{run_id}.log"
            rlog.write_text(
                f"=== 2026-10-05T00:00:00Z dispatch codex/full -> stranske/Repo#6 [testgen] "
                f"cwd=/tmp run_id={run_id} ===\n"
                + json.dumps({"type": "turn.started"})
                + "\n"
                + json.dumps({"type": "turn.failed", "error": {"message": refusal}})
                + "\n"
            )
            adapters.record_ledger(
                "codex", count=1, event="start", run_id=run_id, log_file=str(rlog), ts=100
            )
        rsum = reconcile(adapters.LEDGER)
        assert rsum["provider_limit_deaths"] == {
            "seen": 2,
            "classified": 1,
            "excluded": 0,
            "merged": 1,
            "predates_rule": 0,
            "no_outcome_row": 0,
        }, rsum["provider_limit_deaths"]
        with feedback._conn() as c:
            refused = dict(
                c.execute(
                    "SELECT run_id, COALESCE(failure_class,'') FROM outcomes "
                    "WHERE run_id LIKE 'refused-%'"
                ).fetchall()
            )
        assert refused == {"refused-1": "transient_infra", "refused-2": ""}, refused
        assert rate_incidents.INCIDENT_FILE.exists(), "the refusal must record an incident"

        # Two-model read-only settlement check closes only on unanimous concrete evidence.
        os.environ[OWNER_QUESTION_CHECK_ENV] = "1"
        q_open = feedback.record_owner_question(
            "Should the legacy sync endpoint stay enabled?",
            "keep enabled",
            repo="stranske/Repo",
            target="stranske/Repo#7",
        )
        csum = check_owner_questions(
            models=["codex", "gemini"],
            checker=lambda model, _row: {
                "verdict": "settled",
                "evidence_kind": "merged_pr",
                "evidence": f"PR #700 merged ({model})",
            },
        )
        assert csum["checked"] == 1 and csum["settled"] == 1, csum
        assert feedback.owner_questions_for_session()["selected"] == []
        with feedback._conn() as c:
            q_row = c.execute(
                "SELECT status, settled_evidence FROM owner_questions WHERE question_id=?",
                (q_open["question_id"],),
            ).fetchone()
        assert q_row and q_row[0] == "settled" and "PR #700 merged" in str(q_row[1]), q_row
        print(
            "ledger_reconcile.py selftest: OK (completion rows, log usage parse, "
            "known-run guard, richer-source-preserving cost write, dry-run, "
            "done-marker backfill for killed completions, provider refusal before any work, "
            "two-model owner-question settlement check)"
        )
    finally:
        if old_check_env is None:
            os.environ.pop(OWNER_QUESTION_CHECK_ENV, None)
        else:
            os.environ[OWNER_QUESTION_CHECK_ENV] = old_check_env
        feedback.DB_PATH = old_db
        adapters.HANDOFF = old_handoff
        adapters.LEDGER = old_ledger
        for name, value in old_incident_paths.items():
            setattr(rate_incidents, name, value)
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str]) -> int:
    if "--selftest" in argv:
        _selftest()
        return 0

    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="cmd")

    complete = sub.add_parser(
        "complete", help="append a completion row to the local capacity ledger"
    )
    complete.add_argument("--run-id", required=True)
    complete.add_argument("--agent", required=True)
    complete.add_argument("--target")
    complete.add_argument("--mode")
    complete.add_argument("--task-type")
    complete.add_argument("--log-file")
    complete.add_argument("--started-ts", type=int)
    complete.add_argument("--selected-profile-id")
    complete.add_argument("--requested-model")
    complete.add_argument("--resolved-provider")
    complete.add_argument("--resolved-model")
    complete.add_argument("--policy-version")
    complete.add_argument("--propensity", type=float)
    complete.add_argument("--subject-id")
    complete.add_argument("--arm-id")
    complete.add_argument("--exit-code", type=int)
    complete.add_argument("--cursor-json-output", action="store_true")
    complete.add_argument("--workspace", help="the run's worktree; its pushes are recorded")

    rec = sub.add_parser(
        "reconcile", help="write feedback.costs rows from local ledger/log evidence"
    )
    rec.add_argument("--ledger", type=Path)
    rec.add_argument("--dry-run", action="store_true")
    rec.add_argument("--strict", action="store_true")
    rec.add_argument("--json", action="store_true")
    res = sub.add_parser(
        "resolve-unresolved",
        help="resolve worker attempts stranded unresolved before a CLI reader existed",
    )
    res.add_argument("--apply", action="store_true", help="write (default: dry run)")
    res.add_argument("--limit", type=int, default=5000)

    args = parser.parse_args(argv)
    if args.cmd == "resolve-unresolved":
        print(
            json.dumps(
                resolve_unresolved_worker_attempts(apply=args.apply, limit=args.limit),
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    if args.cmd == "complete":
        record_completion(
            args.run_id,
            args.agent,
            target=args.target,
            mode=args.mode,
            task_type=args.task_type,
            log_file=args.log_file,
            started_ts=args.started_ts,
            selected_profile_id=args.selected_profile_id,
            requested_model=args.requested_model,
            resolved_provider=args.resolved_provider,
            resolved_model=args.resolved_model,
            policy_version=args.policy_version,
            propensity=args.propensity,
            subject_id=args.subject_id,
            arm_id=args.arm_id,
            exit_code=args.exit_code,
            workspace=args.workspace,
            cursor_json_output=args.cursor_json_output,
        )
        return 0
    if args.cmd == "reconcile":
        summary = reconcile(args.ledger, dry_run=args.dry_run, strict=args.strict)
        _print_summary(summary, as_json=args.json)
        return 2 if summary["strict_failed"] else 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
