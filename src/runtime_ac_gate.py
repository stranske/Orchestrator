#!/usr/bin/env python3
"""Shared runtime-AC gate enforcement for closer PR paths.

This module owns the common requirement detection and active gate execution used
by both autonomous ticks and terminal merge guards. Specs live on local disk by
default so the Dropbox code checkout never holds runtime state.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Mapping
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Any

import capabilities
import claims
import feedback
import runtime_ac
import shard_plan

RUNTIME_AC_REQUIRED_LABELS = {
    "runtime-ac",
    "runtime-verification",
    "acceptance-criteria",
    "verification-spec",
    "verification-plan",
    "ac-checks",
    "runtime-checks",
}
DEFAULT_RUNTIME_AC_SPEC_DIR = Path.home() / ".codex" / "orchestrator" / "runtime-ac"
DEFAULT_BACKLOG_JSON = (
    Path(os.environ.get("HANDOFF_DIR", Path.home() / ".codex" / "handoff")) / "backlog.json"
)
DEFAULT_CRON_LOG = (
    Path(os.environ.get("HANDOFF_DIR", Path.home() / ".codex" / "handoff"))
    / "orchestrator-cron.log"
)


def target_slug(target: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "__", target).strip("_")


def spec_path(
    target: str,
    *,
    spec_dir: str | Path | None = None,
    env: Mapping[str, Any] | None = None,
) -> Path:
    source_env: Mapping[str, Any] = os.environ if env is None else env
    state_root = Path(source_env.get("ORCH_STATE_DIR") or DEFAULT_RUNTIME_AC_SPEC_DIR.parent)
    root = Path(spec_dir or source_env.get("ORCH_RUNTIME_AC_SPEC_DIR") or state_root / "runtime-ac")
    return root / f"{target_slug(target)}.json"


def _all_label_names(item: dict) -> list[str]:
    """The item's own labels PLUS its source issue's labels.

    The gate is closer-only and closer items carry PR labels; verification-relevant metadata lives
    on the source ISSUE. Verified 2026-08-20: 0 PRs in the fleet carry a `risk:*` label, and none
    carries a runtime-AC label either, so reading `labels` alone made the gate unreachable by
    anything except a pre-existing spec file. `backlog.build_backlog` attaches `source_labels`.
    """
    out = []
    for key in ("labels", "source_labels"):
        for label in item.get(key) or []:
            out.append(str(label.get("name") if isinstance(label, dict) else label).strip())
    return out


def retired() -> bool:
    """The owner retired this check on 2026-12-30. `capabilities.DECLARED_RETIREMENTS` is the one
    record: deleting its entry brings every caller below back. Nothing is required while it stands, so
    a labelled PR merges as if unlabelled instead of waiting on a proof that no longer runs."""
    return "runtime-ac-checks" in capabilities.DECLARED_RETIREMENTS


def required(item: dict, path: Path) -> bool:
    if retired():
        return False
    labels = {label.lower() for label in _all_label_names(item)}
    normalized = labels | {label.split(":", 1)[1].strip() for label in labels if ":" in label}
    return bool(normalized & RUNTIME_AC_REQUIRED_LABELS) or _enforcing_spec(path)


def _enforcing_spec(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        return (
            json.loads(path.read_text(encoding="utf-8")).get("verification", {}).get("shadow_only")
            is not True
        )
    except (OSError, ValueError, AttributeError):
        # A broken existing hard-gate spec remains required and fails closed.
        return True


def eligibility(item: dict, path: Path) -> dict:
    """Return exact, target-local evidence that makes a closer gate eligible."""
    if retired():
        return {"required": False, "source": "retired", "refs": []}
    raw_labels = _all_label_names(item)
    matched_labels = []
    for raw in raw_labels:
        lowered = raw.lower()
        normalized = lowered.split(":", 1)[1].strip() if ":" in lowered else lowered
        if normalized in RUNTIME_AC_REQUIRED_LABELS:
            matched_labels.append(raw)
    by_label = bool(matched_labels)
    by_spec = _enforcing_spec(path)
    source = (
        "label+spec"
        if by_label and by_spec
        else "label" if by_label else "spec" if by_spec else "none"
    )
    refs = list(matched_labels)
    if by_spec:
        refs.append(str(path))
    return {
        "required": by_label or by_spec,
        "source": source,
        "refs": refs,
    }


def author_keepalive_spec(
    repo: str, pr: dict, run_id: str, *, issue_fetch_fn, spec_dir=None, env=None
) -> dict:
    """Materialize once at the existing ingest edge, with no merge/outcome writes."""
    target = f"{repo}#{int(pr['number'])}"
    path = spec_path(target, spec_dir=spec_dir, env=env)
    if path.exists():
        return {"status": "existing", "spec_authored": False, "spec_path": str(path)}
    link = re.search(
        r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+"
        r"(?:(?P<ref_repo>[\w.-]+/[\w.-]+)?#(?P<ref_number>[1-9]\d*)"
        r"|https://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/"
        r"(?P<url_number>[1-9]\d*))\b",
        str(pr.get("body") or ""),
        re.I,
    )
    if not link:
        return {"status": "unlinked", "spec_authored": False}
    issue_repo = link["ref_repo"] or link["url_repo"] or repo
    issue_number = int(link["ref_number"] or link["url_number"])
    issue = f"{issue_repo}#{issue_number}"
    try:
        body = issue_fetch_fn(issue_repo, issue_number)
        if not isinstance(body, str) or not body.strip():
            raise ValueError("linked issue body unavailable")
        spec = runtime_ac.author_issue_spec(issue, body, target=target)
        spec["verification"]["repo"] = repo
        spec["verification"]["observed_head_sha"] = pr.get("headRefOid")
        if not _publish_spec(path, spec):
            return {"status": "existing", "spec_authored": False, "spec_path": str(path)}
        event = feedback.record_runtime_ac_gate_event(
            target=target,
            gate_status="materialized",
            required=False,
            dry_run=True,
            eligibility_source="spec",
            eligibility_refs=[str(path)],
            spec_path=str(path),
            spec_hash=spec_sha256(path),
            spec_path_matches_target=True,
            blocking=False,
            closer_run_id=run_id,
            materialization_source="keepalive_issue_author",
            materialization_status="spec_authored",
            shadow_only=True,
            spec_authored=True,
            observed_head_sha=pr.get("headRefOid"),
            terminal_reason="shadow_spec_authored",
        )
        return {
            "status": "authored",
            "spec_authored": True,
            "spec_path": str(path),
            "gate_event": event,
        }
    except Exception as exc:
        return {"status": "error", "spec_authored": False, "error": str(exc)}


def _publish_spec(path: Path, spec: dict) -> bool:
    """Write `spec` at `path` atomically and exclusively; False when a spec is already there."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    staged = Path(stream.name)
    try:
        with stream:
            json.dump(spec, stream, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(
                staged, path
            )  # Exclusive, atomic publication; never overwrite an operator spec.
        except FileExistsError:
            return False
        return True
    finally:
        staged.unlink(missing_ok=True)


# A PR that closes no issue still states its own acceptance claim: an "Acceptance Criteria" section, or
# the Gate's explicit deliberate-break marker (the same key=value form check_deliberate_break.py reads).
_ACCEPTANCE_SECTION = re.compile(r"(?ims)^#{1,6}\s+Acceptance Criteria\s*\n(.*?)(?=^#{1,6}\s|\Z)")
_DELIBERATE_BREAK_MARKER = re.compile(
    r"<!--\s*deliberate-break:\s*(?P<body>.*?)\s*-->", re.I | re.S
)


def pr_body_acceptance(body: str | None) -> str | None:
    """The acceptance claim an unlinked PR makes about itself, as an Acceptance Criteria section.

    stranske/Orchestrator#1415 (2026-11-17): once the Gate's acceptance-criteria label worked, a PR with
    an explicit deliberate-break marker but no closing issue was labelled, merge_guard required runtime
    AC, and nothing could author a spec (specs came only from a closing issue): merge_guard refused it
    until a person wrote one from the PR's own claim. This is that claim, read mechanically.
    """
    text = str(body or "")
    section = _ACCEPTANCE_SECTION.search(text)
    if section and section.group(1).strip():
        return "## Acceptance Criteria\n" + section.group(1)
    for marker in _DELIBERATE_BREAK_MARKER.finditer(text):
        try:
            tokens = shlex.split(marker.group("body"))
        except ValueError:
            continue
        values = {}
        for token in tokens:
            if "=" in token:
                key, value = token.split("=", 1)
                values[key.strip().replace("_", "-").lower()] = value.strip()
        test = values.get("test") or values.get("test-id")
        break_file = values.get("break-file") or values.get("revert-file")
        if test and break_file:
            return (
                "## Acceptance Criteria\n"
                f"- [x] Named test `{test}` passes: `python -m pytest {test} -q`\n"
                f"- [x] Deliberate break → revert, shown in the PR: restore the base version of "
                f"`{break_file}` → `{test}` fails → revert and it passes.\n"
            )
    return None


def author_pr_body_spec(
    target: str, body: str | None, head_sha: str | None, *, spec_dir=None, env=None
) -> dict:
    """Materialize a spec from an unlinked PR's own acceptance claim; never overwrite one."""
    path = spec_path(target, spec_dir=spec_dir, env=env)
    if path.exists():
        return {"status": "existing", "spec_authored": False, "spec_path": str(path)}
    acceptance = pr_body_acceptance(body)
    if acceptance is None:
        return {"status": "no_acceptance_claim", "spec_authored": False, "spec_path": str(path)}
    try:
        spec = runtime_ac.author_issue_spec(target, acceptance, target=target)
        spec["verification"]["repo"] = target.split("#", 1)[0]
        spec["verification"]["observed_head_sha"] = head_sha
        spec["verification"]["source"] = "pr_body"
        if not _publish_spec(path, spec):
            return {"status": "existing", "spec_authored": False, "spec_path": str(path)}
        return {"status": "authored", "spec_authored": True, "spec_path": str(path)}
    except Exception as exc:
        return {
            "status": "error",
            "spec_authored": False,
            "error": str(exc),
            "spec_path": str(path),
        }


SHADOW_BUDGET_FLAG = "ORCH_RUNTIME_AC_SHADOW_BUDGET"
DEFAULT_EXECUTION_BUDGET = 3  # per ingest or sweep when the flag is unset; the tick exports 12


def execution_budget(env=None, *, default: int = DEFAULT_EXECUTION_BUDGET) -> int:
    """Disposable exact-head executions one ingest or one sweep may run; one flag for both.

    Three a day measured 9 of 166 shadow specs in a week (112 PRs refused for budget on
    2026-10-16 alone), so orchestrate.sh exports ORCH_RUNTIME_AC_SHADOW_BUDGET=12. A caller
    without the flag, tests included, keeps the old bound.
    """
    resolved = os.environ if env is None else env
    raw = str(resolved.get(SHADOW_BUDGET_FLAG, "") or "").strip()
    try:
        value = int(raw) if raw else default
    except ValueError:
        value = default
    return max(0, value)


REOPEN_FLAG = "ORCH_RUNTIME_AC_REOPEN"
REOPEN_EXECUTED_FLOOR = 10


def reopen_policy(env=None, summary: dict | None = None) -> dict:
    """Whether a post-merge FAIL may reopen its issue: decided by evidence, not by a date.

    `ORCH_RUNTIME_AC_REOPEN=1` forces on and `=0` is the kill switch. Unset or `auto` allows
    reopening once at least REOPEN_EXECUTED_FLOOR rechecks have EXECUTED (PASS plus FAIL): ten
    runs that reached a verdict show the runner works, and a FAIL caused by the runner itself is
    already classified UNRUNNABLE (commands_disabled, tool_error, ...) rather than FAIL, so the
    FAILs that remain are about the delivery. Until 2026-10-17 this was a flag that expired on a
    calendar date, which timed the decision instead of the evidence (owner, 2026-10-17).
    """
    resolved = os.environ if env is None else env
    raw = str(resolved.get(REOPEN_FLAG, "auto") or "auto").strip().lower()
    section = summary or {}
    executed = int(section.get("passed") or 0) + int(section.get("failed") or 0)
    if raw in {"1", "on", "true", "yes"}:
        mode, allowed = "forced_on", True
    elif raw in {"0", "off", "false", "no"}:
        mode, allowed = "off", False
    else:
        mode, allowed = "auto", executed >= REOPEN_EXECUTED_FLOOR
    return {"mode": mode, "allowed": allowed, "executed": executed, "floor": REOPEN_EXECUTED_FLOOR}


def shadow_summary(*, now: int, events=None) -> dict:
    """Count distinct PRs; retain unknown execution/audit evidence as unknown."""
    try:
        rows = (
            events
            if events is not None
            else feedback.runtime_ac_gate_events(cutoff_ts=now - 7 * 86400, limit=10000)
        )
    except Exception as exc:
        return {"error": str(exc)}
    rows = [row for row in rows if row.get("shadow_only")]
    targets = {row["target"] for row in rows}
    authored = {row["target"] for row in rows if row.get("spec_authored")}
    latest = {}
    for row in sorted(rows, key=lambda row: row.get("created_ts", 0)):
        if row.get("gate_status") == "executed":
            latest[row["target"]] = row
    executed = set(latest)
    # Report observed causes within the weekly window, counting each PR once
    # per reason. A PR may have several causes; any execution removes it from
    # this unmeasured population, even if a later ingest runs out of budget.
    unmeasured_reasons: dict[str, set[str]] = {}
    for row in rows:
        if row["target"] not in executed and row.get("gate_status") == "planned":
            reason = row.get("terminal_reason") or "unrecorded"
            unmeasured_reasons.setdefault(reason, set()).add(row["target"])
    failed = {target for target, row in latest.items() if row.get("verifier_verdict") == "FAIL"}
    # The LATEST observation per unmeasured PR: a window that mixes a pre-fix cause with a
    # later budget refusal reports what stands now beside every cause ever recorded.
    latest_planned: dict[str, str] = {}
    for row in sorted(rows, key=lambda row: row.get("created_ts", 0)):
        if row["target"] not in executed and row.get("gate_status") == "planned":
            latest_planned[row["target"]] = row.get("terminal_reason") or "unrecorded"
    latest_counts: dict[str, int] = {}
    for reason in latest_planned.values():
        latest_counts[reason] = latest_counts.get(reason, 0) + 1
    merged_unmet = {
        row["target"]
        for row in rows
        if row["target"] in failed and row.get("downstream_merged") is True
    }
    audited = [row for row in latest.values() if row.get("false_fail_audit") is not None]
    return {
        "prs": len(targets),
        "specs_authored": len(authored),
        "executed": len(executed),
        "would_fail": len(failed),
        "merged_with_unmet": len(merged_unmet),
        "would_fail_targets": sorted(failed),
        "merged_with_unmet_targets": sorted(merged_unmet),
        "latest_reason_per_pr": dict(sorted(latest_counts.items())),
        "false_fail_count": sum(shadow_false_fail(row) for row in audited),
        "audit_sample": sorted({row["target"] for row in audited}),
        "execution_unmeasured": len(targets - executed),
        "execution_unmeasured_reasons": {
            reason: len(prs) for reason, prs in sorted(unmeasured_reasons.items())
        },
    }


# ORCH-ANCHOR: shadow-execution-slot
# What one of the ingest's disposable exact-head executions is SPENT on (2026-12-15). The budget
# (`execution_budget`) bounds how many heads an ingest may run; this decides which heads deserve a
# slot. Measured over 2026-12-11..15, after #1677 admitted machine-shaped pytest nodes: 685 shadow
# observations were refused for budget while 73 executions covered only 51 distinct heads (22 re-ran
# a head already executed with the same once-authored spec) and 14 ran specs holding no executable
# check at all (every criterion `manual`, nothing to run). The renewal probe read "executed 30 of 241
# PRs since 2026-12-11". The slots went to the population already measured, which is how a budget
# starves its own drain. Two reasons free a slot without spending it:
SHADOW_NO_EXECUTABLE_CHECK = "shadow_no_executable_check"
SHADOW_HEAD_ALREADY_EXECUTED = "shadow_head_already_executed"
# ORCH-ANCHOR: shadow-derived-break (owner decision 2026-12-17, "Consumer + derive checks").
# A spec with no executable check still gets one when the PR changes source AND test functions: the
# PR's own changed tests must fail against the pre-change code (`break_premerge`'s fallback, one
# implementation with two callers). Measured 2026-12-17: of 62 PRs whose shadow spec had no
# executable check after the #1871 deploy, 52 changed test files and 32 changed tests and Python
# source; spec authoring emits a deliberate break only for issue text naming "break ... revert".
# The derived check lives in the observation's copy of the spec, never in the once-authored file.
# A head whose derivation found nothing is recorded with SHADOW_NO_DERIVABLE_CHECK and indexed like
# an executed head, so it does not take a slot again (a new head is a new key).
SHADOW_DERIVED_BREAK_FLAG = "ORCH_RUNTIME_AC_DERIVED_BREAK"
SHADOW_NO_DERIVABLE_CHECK = "shadow_no_derivable_check"
# A head already on main has no known pre-change code to break against, and never will: indexed too.
SHADOW_HEAD_ALREADY_ON_MAIN = "shadow_head_already_on_main"
SHADOW_FINAL_UNRUN_REASONS = frozenset({SHADOW_NO_DERIVABLE_CHECK, SHADOW_HEAD_ALREADY_ON_MAIN})
SHADOW_DERIVED_FROM = "pr_tests"
# How far back an earlier execution of the same head is looked for. Older than this, a head is run
# again once: a bounded cost, never a latch.
SHADOW_EXECUTED_INDEX_DAYS = 30
EVIDENCE_REASON_CHARS = 160
# Result rows that carry no test result: the runner skipped, could not finish (a timeout, a runner
# error, local_verify unable to compare), or refused the command. The shadow grades a head that
# fails only on these as NEEDS_REVIEW (unrunnable); the post-merge recheck reads SKIP/ERROR the same
# way. After the #1871 deploy, 5 Counter_Risk heads graded FAIL on four 120 s timeouts each.
SHADOW_UNRUNNABLE_STATUSES = frozenset({"SKIP", "ERROR", "UNSAFE"})
# A false FAIL is a named test graded FAIL whose own output said it passed. A deliberate-break check
# is the one kind whose FAIL is DEFINED by its tests passing: FAIL_HOLLOW says they still pass
# against the base implementation, so they do not discriminate. Counting that as a false FAIL turned
# every hollow-test finding into a reason the renewal probe could never pass (all 5 false FAILs in
# its window on 2026-12-16 were FAIL_HOLLOW: Manager-Database x3, Trend_Model_Project x2).
FALSE_FAIL_EXEMPT_TYPES = frozenset({"deliberate_break"})


def _false_fail_exempt(row: dict) -> bool:
    """Is this result or evidence row a deliberate break (its passing output IS its finding)?"""
    return row.get("type") in FALSE_FAIL_EXEMPT_TYPES or "local_verify.py" in str(
        row.get("command") or ""
    )


# local_verify's reason for FAIL_HOLLOW (local_verify.py), read for evidence stored before
# `break_verdict` was recorded (2026-12-17).
HOLLOW_REASON = "candidate tests still pass against the base implementation"


def break_verdict(row: dict) -> str | None:
    """A deliberate-break evidence row's local_verify verdict, or None when it cannot be told."""
    if not (isinstance(row, dict) and _false_fail_exempt(row)):
        return None
    if row.get("break_verdict"):
        return str(row["break_verdict"])
    reason = str(row.get("reason") or "")
    if row.get("status") == "FAIL" and reason.startswith(HOLLOW_REASON):
        return "FAIL_HOLLOW"
    if row.get("status") == "PASS":
        return "NOT_APPLICABLE" if reason.startswith("not applicable") else "PASS"
    return None


def shadow_false_fail(event: dict) -> bool:
    """Is this stored shadow event a false FAIL, deliberate breaks excepted?

    Read-time as well as write-time, so events stored before the exemption are counted the same way.
    An event whose evidence names no passing named FAIL row keeps its stored flag (unknown is not
    false).
    """
    if event.get("false_fail_audit") is not True:
        return False
    flagged = [
        row
        for row in event.get("audit_evidence") or []
        if isinstance(row, dict) and row.get("status") == "FAIL" and row.get("passing_named_test")
    ]
    return not flagged or any(not _false_fail_exempt(row) for row in flagged)


def shadow_spec_executable(spec: dict, *, allow_command_checks: bool) -> bool:
    """Does `spec` hold a check the runner will execute (not manual, admitted under the flags)?"""
    return any(
        check.get("type") != "manual"
        and runtime_ac.command_check_admitted(check, allow_command_checks=allow_command_checks)
        for criterion in spec.get("acceptance_criteria") or []
        for check in criterion.get("checks") or []
    )


def shadow_executed_heads(*, now: int | None = None, events=None) -> dict | None:
    """(lower-case target, head) -> audit evidence of its latest shadow execution in the window.

    A head that was looked at and can give no other answer (SHADOW_FINAL_UNRUN_REASONS: nothing to
    break, or already on main) is indexed with no evidence.

    None when the event plane cannot be read: the caller then spends slots as before (fail toward
    motion), never refuses a head on an unread index. A head whose latest execution was graded
    FAIL only because a check SKIPped (`shadow_stale_skip_fail`) is left out, so it is run once more
    and `shadow_verdict` regrades it; the new latest row is then not stale and dedup holds.
    """
    try:
        rows = (
            events
            if events is not None
            else feedback.runtime_ac_gate_events(
                cutoff_ts=int(now if now is not None else time.time())
                - SHADOW_EXECUTED_INDEX_DAYS * 86400,
                limit=20000,
            )
        )
    except Exception as exc:  # noqa: BLE001 - an unread index refuses nothing
        print(
            f"runtime_ac_gate: shadow executed-heads read failed, slots spent as before: "
            f"{type(exc).__name__}: {str(exc)[:EVIDENCE_REASON_CHARS]}",
            file=sys.stderr,
        )
        return None
    index: dict[tuple[str, str], tuple[int, dict]] = {}
    for row in rows or []:
        if not row.get("shadow_only"):
            continue
        settled = row.get("terminal_reason") in SHADOW_FINAL_UNRUN_REASONS
        if row.get("gate_status") != "executed" and not settled:
            continue
        head = str(row.get("observed_head_sha") or "")
        if not head:
            continue
        key = (str(row.get("target") or "").lower(), head)
        ts = int(row.get("created_ts") or 0)
        if key not in index or ts >= index[key][0]:
            index[key] = (ts, row)
    return {
        key: list(row.get("audit_evidence") or [])
        for key, (_ts, row) in index.items()
        if not shadow_stale_skip_fail(row)
    }


def shadow_stale_skip_fail(event: dict) -> bool:
    """Was this executed shadow event graded FAIL only because a check did not run?

    Rows written before `shadow_verdict` existed failed a required SKIP closed (47 of the 196 heads
    in the live 30-day index on 2026-12-15), and before 2026-12-16 an ERROR or UNSAFE row too (7 of
    205). A FAIL with any FAIL row is a real failure and stays a FAIL.
    """
    statuses = [
        row.get("status") for row in event.get("audit_evidence") or [] if isinstance(row, dict)
    ]
    return (
        event.get("verifier_verdict") == "FAIL"
        and any(status in SHADOW_UNRUNNABLE_STATUSES for status in statuses)
        and all(status == "PASS" or status in SHADOW_UNRUNNABLE_STATUSES for status in statuses)
    )


def shadow_execution_skip(
    target: str,
    head: str | None,
    *,
    spec_dir=None,
    env=None,
    executed_heads: dict | None = None,
) -> str | None:
    """Why this observation should not spend an execution slot, or None to spend one.

    A head executed before is run again only when that run left a check SKIPped which the current
    admission would now execute (the 148 heads #1677 un-skipped stay re-runnable). A spec that
    cannot be read, or is not a shadow spec, is left to `observe_shadow_spec` as before.
    """
    resolved = os.environ if env is None else env
    path = spec_path(target, spec_dir=spec_dir, env=resolved)
    try:
        spec = runtime_ac.parse_spec_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None  # no spec yet: observe_shadow_spec reports it as before
    except Exception as exc:  # noqa: BLE001 - unreadable specs keep their existing handling
        print(
            f"runtime_ac_gate: shadow spec read failed for {target}, left to the observer: "
            f"{type(exc).__name__}: {str(exc)[:EVIDENCE_REASON_CHARS]}",
            file=sys.stderr,
        )
        return None
    if spec.get("verification", {}).get("shadow_only") is not True:
        return None
    allow = env_flag(resolved, "ORCH_RUNTIME_AC_ALLOW_COMMANDS")
    if not shadow_spec_executable(spec, allow_command_checks=allow):
        return SHADOW_NO_EXECUTABLE_CHECK
    if not head or executed_heads is None:
        return None
    previous = executed_heads.get((str(target).lower(), str(head)))
    if previous is None:
        return None
    newly_admitted = any(
        isinstance(row, dict)
        and row.get("status") == "SKIP"
        and runtime_ac.command_check_admitted(
            {"type": row.get("type") or "command", "command": row.get("command")},
            allow_command_checks=allow,
        )
        for row in previous
    )
    return None if newly_admitted else SHADOW_HEAD_ALREADY_EXECUTED


def derived_break_enabled(env: Mapping[str, Any] | None = None) -> bool:
    """The derived break is ON unless SHADOW_DERIVED_BREAK_FLAG is 0 (the kill switch)."""
    resolved = os.environ if env is None else env
    return str(resolved.get(SHADOW_DERIVED_BREAK_FLAG, "1")).strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def derivable_change(files: list[str]) -> bool:
    """Does a PR that changes `files` change both a Python test file and a source file?"""
    import break_premerge
    import local_verify

    return bool(break_premerge.pr_test_files(files)) and bool(local_verify.source_paths(files))


def shadow_derived_slot(
    target: str,
    head: str | None,
    *,
    files: list[str] | None,
    executed_heads: dict | None,
) -> str | None:
    """For a shadow spec with no executable check: None to spend a slot deriving a break from the
    PR's own tests, else why not. An unread file list keeps the old answer (no slot): the read is
    retried by the next ingest, and the ingest counts it as `derive_files_unread`."""
    if files is None or not derivable_change(files):
        return SHADOW_NO_EXECUTABLE_CHECK
    if head and executed_heads is not None and (str(target).lower(), str(head)) in executed_heads:
        return SHADOW_HEAD_ALREADY_EXECUTED
    return None


def derive_pr_break(spec: dict, worktree: str | Path, head: str) -> tuple[dict | None, str | None]:
    """`spec` plus a deliberate break of the PR's own changed test functions, or (None, why not).

    The break is measured against the merge base of the head with origin/main (the pre-change
    code), never origin/main's tip, which may hold other work.
    """
    import break_premerge
    import local_verify
    import worktree_git

    base = _merge_base(worktree)
    changed = subprocess.run(
        worktree_git.hardened_argv(
            worktree, ["diff", "--name-only", "-z", "--no-renames", base, head, "--"]
        ),
        capture_output=True,
        timeout=120,
        check=True,
    ).stdout
    files = [os.fsdecode(path) for path in changed.split(b"\0") if path]
    if not local_verify.source_paths(files):
        return None, "the PR changes no source file"
    present = [f for f in break_premerge.pr_test_files(files) if (Path(worktree) / f).is_file()]
    if not present:
        return None, "the PR changes no Python test file it keeps"
    nodes = break_premerge.pr_test_nodes(worktree, base, head, present)
    if not nodes:
        return None, "the PR's test files change no test function"
    derived = copy.deepcopy(spec)
    break_premerge._pr_tests_criterion(derived, nodes)
    check = derived["acceptance_criteria"][-1]["checks"][0]
    check["base_ref"] = base
    check["derived_from"] = SHADOW_DERIVED_FROM
    return derived, None


def shadow_verdict(spec: dict, run: dict) -> str | None:
    """The shadow's grade of one run: a check the runner did not run is UNRUNNABLE, never a FAIL.

    `evaluate_results` fails a required SKIP closed, which is right for the enforcing merge gate (a
    check that could not run must not pass a merge) and wrong for an advisory observation of a PR
    head: before #1677 every one of 150 shadow heads whose named tests were SKIPped by the command
    opt-in graded FAIL with no test run. Here a row with no test result (SHADOW_UNRUNNABLE_STATUSES:
    a SKIP, a timeout or runner ERROR, an UNSAFE refusal) grades as NEEDS_REVIEW with its reason; a
    FAIL row still fails the head.
    """
    gate = run.get("gate") or {}
    verdict = gate.get("verdict")
    rows = run.get("check_results") or []
    if verdict != "FAIL" or not any(
        row.get("status") in SHADOW_UNRUNNABLE_STATUSES for row in rows
    ):
        return verdict
    # The row's `type` is dropped from a regraded row only: evaluate_results blocks ANY non-PASS
    # row whose type is non_regression, and per-criterion grading reads the type from the spec.
    regraded = [
        (
            {
                **{key: value for key, value in row.items() if key != "type"},
                "status": "NEEDS_REVIEW",
                "reason": f"unrunnable: {row.get('reason') or str(row.get('status')).lower()}",
            }
            if row.get("status") in SHADOW_UNRUNNABLE_STATUSES
            else row
        )
        for row in rows
    ]
    return runtime_ac.evaluate_results(spec, {"check_results": regraded})["verdict"]


def pin_break_base(spec: dict, base_ref: str, worktree: str | Path) -> int:
    """Measure every deliberate break in `spec` against `base_ref`, the pre-change code; returns how
    many there are. An authored spec says `origin/main`, which already CONTAINS the change once the PR
    has merged: the tests then pass on both sides and read hollow. On 2026-12-22 at least 6 of the
    shadow's 11 hollow PRs were false for that reason. Every path that runs a spec uses this one."""
    breaks = [
        check
        for criterion in spec.get("acceptance_criteria", [])
        for check in criterion.get("checks", [])
        if check.get("type") == "deliberate_break"
    ]
    for check in breaks:
        check["base_ref"] = base_ref
        check["worktree"] = str(worktree)
    return len(breaks)


def observe_shadow_spec(
    target: str,
    run_id: str,
    *,
    spec_dir=None,
    env=None,
    worktree=None,
    head_sha=None,
    unavailable_reason: str | None = None,
    keep_verdict_on_brain_lock: bool = False,
    derive_break: bool = False,
) -> dict:
    """Shadow execution needs the existing opt-in and an exact PR checkout.

    `derive_break` (the ingest passes it for a slot `shadow_derived_slot` granted): a spec with no
    executable check gets the PR's own changed tests as a deliberate break (`derive_pr_break`), in
    this observation's copy only. When none can be derived the head is recorded as planned with
    SHADOW_NO_DERIVABLE_CHECK, which the executed-heads index reads, and nothing runs.

    An ingest's mirror checkout is never a substitute for the delivered PR.
    No outcome is patched, and no result feeds merge guard.

    `keep_verdict_on_brain_lock` is for a caller that keeps its OWN record of the verdict (the
    pre-merge run): the Brain event waits `PREMERGE_BRAIN_BUSY_S` for a held write lock, and if it
    still cannot be written the observation is returned with `brain_event_error` instead of being
    discarded. Other callers keep the default: for them the event is the only record, so a lost
    write must raise and be retried, never pass silently.
    """
    resolved = os.environ if env is None else env
    path = spec_path(target, spec_dir=spec_dir, env=resolved)
    if not path.exists():
        return {"status": "missing_spec", "blocks": False}
    spec = runtime_ac.parse_spec_json(path.read_text(encoding="utf-8"))
    if spec.get("verification", {}).get("shadow_only") is not True:
        return {"status": "operator_spec", "blocks": False}
    status, reason, verdict, audit = "planned", "shadow_execution_disabled", None, None
    head_failure = None
    evidence = []
    incomplete: list[dict] | None = None
    executed_passed = 0
    executable_passed = None
    unproven: list[dict] | None = None
    run, environment_error = None, None
    derived_ids: list[str] = []
    derivation: str | None = None
    if env_flag(resolved, "ORCH_RUN_RUNTIME_AC"):
        reason = unavailable_reason or "shadow_exact_checkout_missing"
        # The authored head is historical context; every observation independently
        # pins the current PR checkout, without rewriting the once-authored spec.
        if unavailable_reason is None and worktree and head_sha:
            current = subprocess.run(
                ["git", "-C", str(worktree), "rev-parse", "HEAD"],
                capture_output=True,
                text=True,
                check=False,
            )
            if current.returncode == 0 and current.stdout.strip() == head_sha:
                context = spec.setdefault("runtime_context", {})
                context["worktree"] = str(worktree)
                # ORCH-ANCHOR: shadow-repo-interpreter
                # The same repository environment the post-merge recheck runs in. Without it the
                # checks ran on whatever `python3` the scheduler had: 2026-12-10, 2 of 3 live PR
                # heads read FAIL on a missing package / collection error, not on the delivery.
                allow = env_flag(resolved, "ORCH_RUNTIME_AC_ALLOW_COMMANDS")
                # ORCH-ANCHOR: shadow-derived-break
                if derive_break and not shadow_spec_executable(spec, allow_command_checks=allow):
                    try:
                        derived, derivation = derive_pr_break(spec, worktree, head_sha)
                    except Exception as exc:  # noqa: BLE001 - an underivable head runs nothing
                        derived = None
                        derivation = f"derivation failed: {type(exc).__name__}: " + str(exc)[
                            :EVIDENCE_REASON_CHARS
                        ].replace("\n", " ")
                    if derived is not None:
                        spec = derived
                        derived_ids = [
                            check["id"]
                            for criterion in spec["acceptance_criteria"]
                            for check in criterion["checks"]
                            if check.get("derived_from") == SHADOW_DERIVED_FROM
                        ]
                # Provision only for a check the runner will actually execute.
                executable = shadow_spec_executable(spec, allow_command_checks=allow)
                try:
                    if derive_break and not executable:
                        # Nothing to run: recorded below, and indexed so this head takes no slot again.
                        reason = SHADOW_NO_DERIVABLE_CHECK
                    elif executable:
                        # ORCH-ANCHOR: shadow-break-base
                        if any(
                            check.get("type") == "deliberate_break"
                            for criterion in spec["acceptance_criteria"]
                            for check in criterion["checks"]
                        ):
                            base = _merge_base(worktree)
                            if base == head_sha:
                                reason = SHADOW_HEAD_ALREADY_ON_MAIN
                            else:
                                pin_break_base(spec, base, worktree)
                        if reason != SHADOW_HEAD_ALREADY_ON_MAIN and not context.get(
                            "python_interpreter"
                        ):
                            context["python_interpreter"] = _worktree_interpreter(
                                worktree, deadline_s=SHADOW_SETUP_DEADLINE_S
                            )
                except Exception as exc:
                    reason = "shadow_environment_unavailable"
                    # Bounded and sanitized: the exception type, and the message only for the
                    # resolver's own RuntimeErrors (never installer output or argv).
                    environment_error = type(exc).__name__ + (
                        f": {str(exc)[:160]}" if isinstance(exc, RuntimeError) else ""
                    )
                else:
                    if reason not in SHADOW_FINAL_UNRUN_REASONS:
                        run = runtime_ac.run_verification(
                            spec, confirm_run=True, allow_command_checks=allow
                        )
            if run is not None:
                verdict = shadow_verdict(spec, run)
                status, reason = "executed", "shadow_only_no_merge_authority"
                results = [
                    row for row in run["check_results"] if "pytest" in str(row.get("command", ""))
                ]
                passed = [
                    row
                    for row in results
                    if re.search(r"\b[1-9]\d* passed\b", str(row.get("stdout_tail", "")))
                    and not re.search(
                        r"\b[1-9]\d* (?:failed|errors?)\b", str(row.get("stdout_tail", ""))
                    )
                ]
                if passed:
                    audit = any(
                        row["status"] == "FAIL" and not _false_fail_exempt(row) for row in passed
                    )
                # ORCH-ANCHOR: shadow-head-failure
                # The named tests that FAIL on this head, confirmed by a second run and checked
                # against what CI collects (2026-12-12). The closer's pre-merge hold reads it
                # (`head_failure_state`), and so does the renewal probe's real-defect count.
                head_failure = _head_failure(
                    run,
                    worktree,
                    target=target,
                    head=head_sha,
                    rerun=lambda ids: runtime_ac.run_verification(
                        spec, confirm_run=True, allow_command_checks=allow, check_ids=ids
                    ),
                )
                # Only identifiers/counts travel to the canonical event, never raw stdout.
                evidence = _check_evidence(
                    run["check_results"], worktree, passing_named_tests=passed
                )
                for row in evidence:
                    if row.get("id") in derived_ids:
                        row["derived_from"] = SHADOW_DERIVED_FROM
                incomplete, executed_passed = _incomplete_checks(run["gate"])
                executable_passed = executable_checks_passed(run)
                unproven = unproven_checks(run)
    event_kwargs = dict(
        target=target,
        gate_status=status,
        required=False,
        dry_run=True,
        eligibility_source="spec",
        eligibility_refs=[str(path)],
        spec_path=str(path),
        spec_hash=spec_sha256(path),
        spec_path_matches_target=True,
        blocking=False,
        closer_run_id=run_id,
        verifier_verdict=verdict,
        shadow_only=True,
        observed_head_sha=head_sha,
        false_fail_audit=audit,
        audit_evidence=evidence,
        terminal_reason=reason,
        **({"head_failure": head_failure} if head_failure is not None else {}),
    )
    brain_event_error = None
    pending_brain_event = None
    event = None
    if keep_verdict_on_brain_lock:
        # The detached pre-merge run publishes its verdict before waiting on Brain audit I/O.
        # A held write lock can outlast PREMERGE_RUN_TIMEOUT_S; publishing first keeps a
        # confirmed failure from being drained as `lost` and discarded (issue #1818).
        pending_brain_event = event_kwargs
    else:
        event = feedback.record_runtime_ac_gate_event(**event_kwargs)
    result = {
        "status": status,
        "blocks": False,
        "gate_event": event,
        "verdict": verdict,
        "head_failure": head_failure,
    }
    result["reason"] = reason
    # The ingest's hollow-test route reads the same evidence the event stores (runtime_ac_hollow).
    result["audit_evidence"] = evidence
    if incomplete is not None:
        result["incomplete"] = incomplete
        result["executed_passed"] = executed_passed
        result["executable_passed"] = executable_passed
        result["unproven"] = unproven
    if brain_event_error:
        result["brain_event_error"] = brain_event_error
    if pending_brain_event is not None:
        result["pending_brain_event"] = pending_brain_event
    if environment_error:
        result["environment_error"] = environment_error
    if derive_break:
        result["derived_check_ids"] = derived_ids
        result["derivation"] = derivation
    return result


def _sqlite_locked(exc: BaseException) -> bool:
    """SQLITE_BUSY / SQLITE_LOCKED, by code where sqlite gives one (the dispatcher's test)."""
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 255) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
        return True
    text = str(exc).lower()
    return "database is locked" in text or "database table is locked" in text


def record_gate_event_waiting(
    fields: dict, *, deadline_s: float, attempt_s: float | None = None, sleep=time.sleep
) -> dict:
    """Write one runtime-AC gate event, retrying only a held lock until `deadline_s` has passed.

    One busy wait was not enough: the Brain runs in rollback-journal mode, and a tick write can
    hold every other writer out for longer than any single wait chosen in advance. Retrying is
    safe because a locked INSERT or COMMIT rolls back its whole transaction (the connection's
    context manager), so no attempt leaves a row behind. Any other error raises at once; a lock
    still held at the deadline raises the last OperationalError.
    """
    attempt_s = PREMERGE_BRAIN_ATTEMPT_S if attempt_s is None else attempt_s
    deadline = time.monotonic() + max(0.0, float(deadline_s))
    while True:
        remaining = deadline - time.monotonic()
        try:
            return feedback.record_runtime_ac_gate_event(
                busy_timeout_s=max(0.1, min(float(attempt_s), remaining)), **fields
            )
        except sqlite3.OperationalError as exc:
            if not _sqlite_locked(exc) or deadline - time.monotonic() <= 0:
                raise
        sleep(min(1.0, max(0.0, deadline - time.monotonic())))


def _incomplete_checks(gate: dict) -> tuple[list[dict], int]:
    """The checks a run left unjudged (MISSING, SKIP, NEEDS_REVIEW), each with its type and reason,
    and how many checks of a type other than `manual` PASSED. A `manual` check is never executed,
    so only a non-manual incomplete check can hide a failure."""
    incomplete, executed_passed = [], 0
    for criterion in gate.get("criteria") or []:
        for check in criterion.get("checks") or []:
            status = str(check.get("status") or "")
            if status == "PASS" and check.get("type") != "manual":
                executed_passed += 1
            elif status in runtime_ac.INCOMPLETE_STATUSES:
                incomplete.append(
                    {
                        "id": check.get("id"),
                        "type": check.get("type"),
                        "status": status,
                        "reason": str(check.get("reason") or "")[:120] or None,
                    }
                )
    return incomplete, executed_passed


# The extras CI installs (Workflows reusable-10-ci-python.yml installs `-e .[app,dev]`); test/tests kept
# for repositories that name their test extra that way.
CI_INSTALLED_EXTRAS = frozenset({"app", "dev", "test", "tests"})
SETUP_TIMEOUT_S = 120
SETUP_TIMEOUT_LOCK_S = 900
# The keepalive ingest provisions shadow environments serially, up to its shadow budget per ingest, so
# a shadow setup has ONE total deadline across venv creation and install, never the post-merge
# recheck's 900 s lock allowance per step.
SHADOW_SETUP_DEADLINE_S = SETUP_TIMEOUT_S
# CI installs with `uv pip install`; pip cannot resolve some universal uv locks on this machine
# (2026-11-17, Inv-Man-Intake requirements.lock: ResolutionImpossible on stranske-pdf-extract, while
# `uv pip install -r requirements.lock` succeeds and the acceptance tests pass, 93/93).
UV_SEARCH_DIRS = (
    "/opt/homebrew/bin",
    str(Path.home() / ".local/bin"),
    str(Path.home() / ".cargo/bin"),
    "/opt/anaconda3/bin",
)


_VERSION = re.compile(r"(\d+)\.(\d+)")


def _version_tuple(text: str) -> tuple[int, int] | None:
    match = _VERSION.search(text or "")
    return (int(match[1]), int(match[2])) if match else None


def _bootstrap_python(root: Path, project: dict) -> str:
    """The interpreter that creates the repository venv.

    The scheduler's own Python, unless the repository's `requires-python` excludes it: then an
    INSTALLED interpreter of the version the repository pins (`.python-version`, else the lower
    bound). Never downloads one. 2026-12-10: trip-planner requires >=3.15,<3.16, the venv was built
    with 3.14, and every shadow and post-merge check on it was unrunnable by construction.
    """
    spec = str(project.get("project", {}).get("requires-python") or "")
    current = sys.version_info[:2]
    lower = _version_tuple(spec.split(">=", 1)[1]) if ">=" in spec else None
    upper = _version_tuple(spec.split("<", 1)[1]) if "<" in spec.replace("<=", "") else None
    if (lower is None or current >= lower) and (upper is None or current < upper):
        return sys.executable
    pin = root / ".python-version"
    want = _version_tuple(pin.read_text(encoding="utf-8")) if pin.is_file() else None
    want = want or lower
    if want is None:
        return sys.executable
    name = f"python{want[0]}.{want[1]}"
    found = shutil.which(name) or shutil.which(name, path=os.pathsep.join(UV_SEARCH_DIRS))
    if not found:
        raise RuntimeError(
            f"repository requires Python {want[0]}.{want[1]} ({spec}); {name} is not installed here"
        )
    return found


def _uv() -> str | None:
    """The uv binary CI's installer corresponds to: PATH first, then the usual install locations."""
    return shutil.which("uv") or shutil.which("uv", path=os.pathsep.join(UV_SEARCH_DIRS))


# The env files reusable-10-ci-python.yml sources, in its order (a later file overrides), and the test
# tools it always installs from them (pytest-cov only with coverage, which no shadow command needs).
CI_VERSION_ENV_FILES = ("ci-python-versions.env", "autofix-versions.env")
CI_TEST_TOOL_PINS = (("PYTEST_VERSION", "pytest"), ("PYTEST_XDIST_VERSION", "pytest-xdist"))
_ENV_ASSIGNMENT = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)=[\"']?([^\"'#\s]*)")


def _ci_test_tool_pins(root: Path) -> list[str]:
    """`pytest==X` / `pytest-xdist==Y` as the repository's CI installs them, or [] when no env file
    in `.github/workflows` names them (the caller then installs an unpinned pytest). A file that
    exists but cannot be read raises RuntimeError naming it."""
    values: dict[str, str] = {}
    for name in CI_VERSION_ENV_FILES:
        try:
            text = (root / ".github" / "workflows" / name).read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except OSError as exc:
            # Unreadable is not absent: falling back to another pin would install a different
            # pytest than CI's. Setup fails, named, and the check is recorded unrunnable.
            raise RuntimeError(
                f"CI pin file .github/workflows/{name} is unreadable: {type(exc).__name__}"
            ) from exc
        for line in text.splitlines():
            found = _ENV_ASSIGNMENT.match(line)
            if found and found.group(2):
                values[found.group(1)] = found.group(2)
    return [f"{package}=={values[key]}" for key, package in CI_TEST_TOOL_PINS if values.get(key)]


def _worktree_interpreter(worktree: str | Path, *, deadline_s: float | None = None) -> str:
    """Use a repository venv, provisioning one from this checkout when absent.

    Disposable git worktrees do not inherit the canonical checkout's untracked
    environment. Bootstrap with the scheduler's interpreter, but never run checks
    with it or expose its site-packages to the repository.
    """
    root = Path(worktree).resolve()
    for name in (".venv", "venv"):
        environment = root / name
        interpreter = environment / "bin" / "python"
        if interpreter.is_file():
            return str(interpreter)
        if environment.exists() or environment.is_symlink():
            raise RuntimeError(f"selected repository interpreter is unavailable: {interpreter}")
    environment = root / ".venv"
    interpreter = environment / "bin" / "python"
    metadata = root / "pyproject.toml"
    project = tomllib.loads(metadata.read_text(encoding="utf-8")) if metadata.is_file() else {}
    distribution = any(key in project for key in ("project", "build-system")) or bool(
        project.get("tool", {}).get("poetry")
    )
    distribution = distribution or any(
        (root / name).is_file() for name in ("setup.py", "setup.cfg")
    )
    # Install what the repository's CI installs (Workflows reusable-10-ci-python.yml: `-r requirements.lock`
    # when present, then `-e .[app,dev]`), so a check fails only where CI would. 2026-11-17,
    # Inv-Man-Intake#1083: this setup skipped requirements.lock (compiled with the extraction-doc-lineage
    # extra), 69 of 93 acceptance tests failed on a missing optional package, and the post-merge check
    # reopened an issue whose merge commit CI had passed with 1324 tests.
    lock = (root / "requirements.lock").is_file()
    if lock:
        # ORCH-ANCHOR: ci-install-set
        # With a lock, CI's set exactly: its pytest pins (the consumer env files reusable-10 sources),
        # the lock and the extras, in one resolve as CI does. Never requirements*.txt, which CI does
        # not install: 2026-12-13, Counter_Risk's requirements.txt pinned pytest==9.0.3 against the
        # dev extra's 9.2.0, so uv found the set unsatisfiable and every Counter_Risk check was
        # unrunnable while its CI was green.
        requirements = [
            *(_ci_test_tool_pins(root) or ["pytest"]),
            "-r",
            str(root / "requirements.lock"),
        ]
    else:
        requirements = ["pytest"]
        for name in ("requirements.txt", "requirements-dev.txt", "requirements-test.txt"):
            if (root / name).is_file():
                requirements.extend(["-r", str(root / name)])
    if distribution:
        extras = project.get("project", {}).get("optional-dependencies", {})
        selected = sorted(set(extras) & CI_INSTALLED_EXTRAS)
        requirements.append(".[" + ",".join(selected) + "]" if selected else ".")
    setup_env = os.environ.copy()
    # Scheduler install destinations can redirect pip outside this venv or force
    # an unsupported user install. Retain index settings for repository dependencies.
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "PIP_TARGET", "PIP_PREFIX", "PIP_USER"):
        setup_env.pop(key, None)
    # Build backends and dependency installers can launch Python by name too.
    # Keep their children in this venv, just like the subsequent command checks.
    setup_env["PATH"] = str(interpreter.parent) + os.pathsep + setup_env.get("PATH", "")
    try:
        uv = _uv() if lock else None
        install = (
            [uv, "pip", "install", "--python", str(interpreter), *requirements]
            if uv
            else [
                str(interpreter),
                "-m",
                "pip",
                "install",
                "--disable-pip-version-check",
                *requirements,
            ]
        )
        started = time.monotonic()
        bootstrap = _bootstrap_python(root, project)
        for command in ([bootstrap, "-m", "venv", str(environment)], install):
            step_timeout: float = SETUP_TIMEOUT_LOCK_S if lock else SETUP_TIMEOUT_S
            if deadline_s is not None:
                remaining = deadline_s - (time.monotonic() - started)
                if remaining <= 0:
                    raise RuntimeError("repository environment setup exceeded its deadline")
                step_timeout = min(step_timeout, remaining)
            completed = subprocess.run(
                command,
                cwd=str(root),
                env=setup_env,
                capture_output=True,
                text=True,
                # A full CI lock (e.g. docling, torch) takes minutes to install; a timeout here is an
                # unrunnable check (setup failed), never a delivery FAIL.
                timeout=step_timeout,
                check=False,
            )
            if completed.returncode:
                raise RuntimeError("repository environment setup failed")
    except Exception:
        # A partially installed environment must never be selected by a retry.
        shutil.rmtree(environment, ignore_errors=True)
        raise
    return str(interpreter)


def _deliberate_break_proof(row):
    """Read the runner's bounded result; old complete display JSON is legacy only."""
    if "deliberate_break_result" in row:
        proof = row["deliberate_break_result"]
        normalized = runtime_ac.bounded_deliberate_break_result(proof)
        return normalized if normalized is not None and normalized == proof else None
    text = row.get("stdout_tail")
    if not isinstance(text, str) or len(text) > runtime_ac.TAIL_CHARS:
        return None
    try:
        proof = json.loads(text)
    except ValueError:
        return None
    return runtime_ac.bounded_deliberate_break_result(proof)


# pytest names a failing node in its short summary ("FAILED tests/x.py::test_a - KeyError: ...")
# and in its -v progress line ("tests/x.py::test_a FAILED [ 50%]"). Paths and parametrize IDs may
# contain spaces, so capture up to pytest's " - " message separator or trailing FAILED marker.
# A parametrize ID may itself contain " - " ("test_a[a - b]"), so the bracket group is taken whole:
# it ends at the first "]" that is followed by the message separator or the end of the line.
FAILED_NODE = re.compile(
    r"^FAILED[ \t]+([^\r\n]+?::[^\s\[]+(?:\[.*?\](?=\s+-\s|\s*$))?)(?:\s+-\s.*|\s*)$"
    r"|^([^\r\n]+?::[^\s\[]+(?:\[.*?\])?)[ \t]+FAILED\b",
    re.M,
)
FAILED_COUNT = re.compile(r"\b([1-9]\d*) failed\b")


def _failed_nodes(row) -> set[str] | None:
    """Every failing pytest node a run names, or None when it cannot name all of them.

    "2 failed" with one named node, or a unittest run that names none, is unknown: a set
    that may be missing a failure cannot say CI ran every failing test.
    """
    if not isinstance(row, dict):
        return None
    output = "\n".join(str(row.get(key) or "") for key in ("stdout_tail", "stderr_tail"))
    nodes = {first or second for first, second in FAILED_NODE.findall(output)}
    counts = [int(n) for n in FAILED_COUNT.findall(output)]
    if not nodes or not counts or max(counts) > len(nodes):
        return None
    return nodes


def _failing_source(row) -> dict | None:
    """The run that failed: the command itself, or a deliberate break's green half on the merge."""
    if row.get("type") == "deliberate_break":
        proof = _deliberate_break_proof(row)
        return (proof or {}).get("green") if isinstance(proof, dict) else None
    return row


def _pytest_settings(root: Path) -> tuple[list[str], list[str]]:
    """(testpaths, python_files) from the repository's pytest config; pytest's defaults otherwise."""
    testpaths: list[str] = []
    patterns: list[str] = []
    try:
        project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
        options = project.get("tool", {}).get("pytest", {}).get("ini_options", {})
    except (OSError, ValueError):
        options = {}
    for key, target in (("testpaths", testpaths), ("python_files", patterns)):
        value = options.get(key)
        target.extend(value.split() if isinstance(value, str) else list(value or []))
    ini = root / "pytest.ini"
    if ini.is_file():
        import configparser

        parser = configparser.ConfigParser()
        try:
            parser.read(ini, encoding="utf-8")
        except configparser.Error:
            pass
        if parser.has_section("pytest"):
            testpaths = parser.get("pytest", "testpaths", fallback="").split() or testpaths
            patterns = parser.get("pytest", "python_files", fallback="").split() or patterns
    return testpaths, patterns or ["test_*.py", "*_test.py"]


def _ci_collects(worktree: str | Path, node: str) -> bool:
    """Whether a plain `pytest` run on the merged tree collects this node's file.

    CI green on the merge commit then means CI collected and PASSED it. A node outside the
    tree, outside `testpaths`, or in a file pytest would not collect is unknown, never assumed.
    """
    from fnmatch import fnmatch
    from pathlib import PurePosixPath

    root = Path(worktree)
    relative = PurePosixPath(node.split("::", 1)[0])
    if relative.is_absolute() or ".." in relative.parts or not (root / relative).is_file():
        return False
    testpaths, patterns = _pytest_settings(root)
    if not any(fnmatch(relative.name, pattern) for pattern in patterns):
        return False
    return not testpaths or any(
        relative == PurePosixPath(path) or PurePosixPath(path) in relative.parents
        for path in testpaths
    )


ASSERTION_FAILED = re.compile(r"\b[1-9]\d* failed\b|\bFAILED \(failures=[1-9]\d*")
HEAD_FAILURE_SUMMARY_LINES = 5


def _assertion_failed(row) -> bool:
    """pytest exit 1 with a failure count: a test ran and failed. Exit 2/4/5 and launchers are not."""
    if not isinstance(row, dict) or row.get("returncode") != 1:
        return False
    output = "\n".join(str(row.get(key) or "") for key in ("stdout_tail", "stderr_tail"))
    return bool(ASSERTION_FAILED.search(output))


def _named_pytest_failures(run) -> list[dict]:
    """The named pytest `command` checks of a run that failed an assertion (not hollow, not unrunnable)."""
    return [
        row
        for row in (run or {}).get("check_results") or []
        if isinstance(row, dict)
        and row.get("type") == "command"
        and runtime_ac._invokes_pytest(row.get("command"))
        and row.get("status") == "FAIL"
        and _assertion_failed(row)
    ]


def _head_ci_modules(worktree: str | Path, target: str) -> set[str] | None:
    """Read the explicit module list used by Orchestrator's two PR pytest workflows."""
    if target.split("#", 1)[0].lower() != "stranske/orchestrator":
        return None
    root = Path(worktree)
    try:
        ci = (root / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        gate = (root / ".github/workflows/pr-00-gate.yml").read_text(encoding="utf-8")
        resolver_matrix = "shard_plan.resolve(" in gate
        if (
            "src/verify.py --pytest-shard" not in ci
            or not (resolver_matrix or 'Path("config/test-shards.json")' in gate)
            or "pytest_args: ${{ matrix.pytest_args }}" not in gate
        ):
            return None
        if resolver_matrix:
            # Pins plus every unpinned tests/ module, exactly as the shard runner resolves them.
            shards = shard_plan.resolve(root)
        else:
            # A head from before registration-free sharding runs only what the list names.
            shards = json.loads((root / "config/test-shards.json").read_text(encoding="utf-8"))[
                "shards"
            ]
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if not isinstance(shards, list) or len(shards) != 6:
        return None
    modules: set[str] = set()
    for shard in shards:
        if not isinstance(shard, list) or not shard:
            return None
        for module in shard:
            if not isinstance(module, str):
                return None
            path = PurePosixPath(module)
            if resolver_matrix:
                if (
                    not module.startswith("tests/")
                    or not module.endswith(".py")
                    or path.as_posix() != module
                ):
                    return None
            elif not re.fullmatch(r"tests/(?:[\w.-]+/)*[\w.-]+\.py", module):
                return None
            if ".." in path.parts or module in modules or not (root / path).is_file():
                return None
            modules.add(module)
    return modules


# ----------------------------------------------------------------- CI collection, other repos
#
# What CI ran on a PR head, for repositories whose CI declares no module list (every fleet repo
# but Orchestrator; 2026-12-12). The fleet's Gate and ci.yml call Workflows' reusable Python CI,
# whose test job writes `pytest-junit.xml` (every test case pytest ran, with its outcome) into an
# artifact `<prefix>coverage-<python>-<attempt>`. The evidence counts only when it is COMPLETE:
# every successful pull_request run on the exact head is read, every job of it that executed a
# test step (CI_TEST_STEP) must be matched, by python version, by a junit artifact of that run's
# latest attempt, each junit artifact must carry pytest-resources.json attesting the git HEAD pytest
# actually ran on (`context.tested_sha`), matching the requested PR head, and the junit test cases
# must map onto this checkout's files. A workflow run's `head_sha` alone is not proof of checkout.
# Anything less is `unknown` with its reason, and unknown never confirms (it is counted apart in the
# arrival line).
# Read only when a failure REPRODUCED, so a passing head costs no API call; one failure costs one
# runs call, one jobs call per successful run, one artifacts call and one download per test run.
# Kill switch: ORCH_RUNTIME_AC_CI_JUNIT=0 answers `unknown` (the pre-2026-12-12 behaviour).
CI_JUNIT_FLAG = "ORCH_RUNTIME_AC_CI_JUNIT"
# Kill switch for the job-log reader alone: 0 makes a test job without junit `unknown` again.
CI_LOG_FLAG = "ORCH_RUNTIME_AC_CI_LOGS"
CI_JUNIT_ARTIFACT = re.compile(r"coverage-(\d+\.\d+)-([1-9]\d*)$")
# A step that RUNS tests: names pytest or tests, and is not one of the preparation verbs the fleet's
# workflows use around a test run (measured 2026-12-12 over the latest merged head of each of the
# 15 repos: "Install ... test dependencies", "Detect optional script test suites", "Install
# test-quality dependencies", "Check test quality and secret diff" run no test). A test step this
# misses (a test run whose step name says neither) is the residual risk: its nodes would read as
# not collected. Every step it matches must be covered by a junit, so an over-match only costs an
# `unknown`.
CI_TEST_STEP = re.compile(r"pytest|\btests?\b", re.I)
CI_NON_TEST_STEP = re.compile(
    r"^\s*(?:install|detect|validate|cache|select|set ?up|restore|upload|download|post)\b"
    r"|\btest[- ]quality\b",
    re.I,
)
CI_JOB_PYTHON = re.compile(r"\bpython (\d+\.\d+)\s*$", re.I)
CI_JUNIT_MAX_BYTES = 64 * 1024 * 1024
CI_JUNIT_MIN_RESOLVED = 0.95
CI_RUNS_PAGE = 100
# GitHub may cut a compare response at this many files; treat that as unknown (#2354 / #2364).
CI_MAIN_DRIFT_COMPARE_CEILING = 300
_CI_COLLECTION_BASENAMES = frozenset(
    {"conftest.py", "pyproject.toml", "pytest.ini", "tox.ini", "setup.cfg"}
)
# Not a CI gap: the failing node names a file this checkout does not hold, so no CI record could
# settle it either way. Classed `unconfirmed`, never `unknown`.
CI_NODE_NOT_IN_CHECKOUT = "a failing node's file is not in this checkout"


def _attested_tested_sha(raw: object) -> str | None:
    """A lowercase git object name from a pytest-resources receipt, or None if absent or malformed."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip().lower()
    if len(candidate) not in (40, 64) or not all(c in "0123456789abcdef" for c in candidate):
        return None
    return candidate


def _path_changes_test_collection(filename: str) -> bool:
    path = filename.replace("\\", "/")
    if path.split("/")[-1] in _CI_COLLECTION_BASENAMES:
        return True
    return path == "tests" or path.startswith("tests/")


def _tested_sha_trust_reason(
    repo: str,
    head: str,
    attested: str,
    fetch,
    *,
    commit_cache: dict[str, dict | None],
) -> str | None:
    """Why attested must not count as CI evidence for `head`, or None when it may."""
    if attested == head:
        return None
    if attested not in commit_cache:
        try:
            commit_cache[attested] = json.loads(fetch(f"repos/{repo}/git/commits/{attested}"))
        except Exception:
            commit_cache[attested] = None
    commit = commit_cache.get(attested)
    if not isinstance(commit, dict):
        return f"tested_sha {attested} commit unreadable"
    parents = [
        str((parent or {}).get("sha") or "").strip().lower()
        for parent in commit.get("parents") or []
    ]
    if len(parents) != 2 or parents[1] != head:
        return f"tested_sha {attested} differs from requested head {head}"
    base_sha = parents[0]
    try:
        cmp = json.loads(fetch(f"repos/{repo}/compare/{head}...{base_sha}"))
    except Exception:
        return f"main drift since branch point ({head[:8]}...{base_sha[:8]}) unreadable"
    if not isinstance(cmp, dict):
        return f"main drift since branch point ({head[:8]}...{base_sha[:8]}) unreadable"
    if not isinstance(cmp.get("files"), list):
        return f"main drift since branch point ({head[:8]}...{base_sha[:8]}) unreadable"
    files = cmp["files"]
    if len(files) >= CI_MAIN_DRIFT_COMPARE_CEILING:
        return (
            f"main drift since branch point may be incomplete "
            f"({len(files)} files, ceiling {CI_MAIN_DRIFT_COMPARE_CEILING})"
        )
    for fr in files:
        name = str((fr or {}).get("filename") or "")
        if _path_changes_test_collection(name):
            return f"main changed {name} since branch point"
        prev = (fr or {}).get("previous_filename")
        if isinstance(prev, str) and _path_changes_test_collection(prev):
            return f"main changed {prev} since branch point"
    return None


# A GitHub answer that a second ask usually gets (2 of 30 heads read on 2026-12-13 failed one jobs
# call that answered at once when asked again). Anything else, a 404 included, is not retried;
# explicit HTTP 404 takes precedence even when stderr also contains transport-looking text.
CI_GH_NOT_FOUND = re.compile(rb"\bHTTP 404\b", re.I)
CI_GH_TRANSIENT = re.compile(
    rb"HTTP (?:5\d\d|429)|secondary rate limit|timed? ?out|EOF|reset", re.I
)
CI_GH_ATTEMPTS = 3


def _gh_api_bytes(path: str, *, attempts: int = CI_GH_ATTEMPTS, sleep=time.sleep) -> bytes:
    for attempt in range(1, attempts + 1):
        try:
            return subprocess.run(  # noqa: S603 - fixed argv
                ["gh", "api", path], capture_output=True, timeout=120, check=True
            ).stdout
        except subprocess.TimeoutExpired:
            if attempt == attempts:
                raise
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr or b""
            if (
                attempt == attempts
                or CI_GH_NOT_FOUND.search(stderr)
                or not CI_GH_TRANSIENT.search(stderr)
            ):
                raise
        sleep(2 * attempt)
    raise AssertionError("unreachable")


def _junit_cases(xml_bytes: bytes) -> dict[tuple[str, str], str] | None:
    """(classname, name) -> passed / skipped / failed for one pytest junit file; None if unsafe or
    unreadable. A DOCTYPE or ENTITY declaration is refused before parsing (entity expansion)."""
    import xml.etree.ElementTree as ElementTree

    if len(xml_bytes) > CI_JUNIT_MAX_BYTES or b"<!DOCTYPE" in xml_bytes or b"<!ENTITY" in xml_bytes:
        return None
    try:
        root = ElementTree.fromstring(xml_bytes)
    except ElementTree.ParseError:
        return None
    cases: dict[tuple[str, str], str] = {}
    for case in root.iter("testcase"):
        key = (str(case.get("classname") or ""), str(case.get("name") or ""))
        if case.find("failure") is not None or case.find("error") is not None:
            outcome = "failed"
        elif case.find("skipped") is not None:
            outcome = "skipped"
        else:
            outcome = "passed"
        cases[key] = _merge_outcome(cases.get(key), outcome)
    return cases


def _merge_outcome(old: str | None, new: str) -> str:
    """One case seen in several runs: any failure wins, then any pass, then skipped."""
    for outcome in ("failed", "passed", "skipped"):
        if outcome in (old, new):
            return outcome
    return new


def _artifact_junits(zip_bytes: bytes) -> list[dict] | None:
    """Every `pytest-junit.xml` in an artifact zip, read in memory (nothing is extracted), with the
    `pytest-collection.json` and `pytest-resources.json` beside it when present. None when the zip
    is unreadable or too big."""
    import io
    import zipfile

    if len(zip_bytes) > CI_JUNIT_MAX_BYTES:
        return None
    try:
        archive = zipfile.ZipFile(io.BytesIO(zip_bytes))
        infos = {info.filename: info for info in archive.infolist()}
        found = []
        for name, info in infos.items():
            if not name.endswith("pytest-junit.xml") or info.file_size > CI_JUNIT_MAX_BYTES:
                continue
            cases = _junit_cases(archive.read(info))
            if cases is None:
                return None
            files = None
            sibling = name[: -len("pytest-junit.xml")] + "pytest-collection.json"
            if sibling in infos and infos[sibling].file_size <= CI_JUNIT_MAX_BYTES:
                try:
                    collection = json.loads(archive.read(infos[sibling]))
                    per_file = collection.get("per_file") if collection.get("complete") else None
                    files = set(per_file) if isinstance(per_file, dict) else None
                except (ValueError, AttributeError):
                    files = None
            tested_sha = None
            resources = name[: -len("pytest-junit.xml")] + "pytest-resources.json"
            if resources in infos and infos[resources].file_size <= CI_JUNIT_MAX_BYTES:
                try:
                    receipt = json.loads(archive.read(infos[resources]))
                    tested_sha = _attested_tested_sha(
                        (receipt.get("context") or {}).get("tested_sha")
                    )
                except (ValueError, AttributeError):
                    tested_sha = None
            found.append({"cases": cases, "files": files, "tested_sha": tested_sha})
        return found
    except (zipfile.BadZipFile, OSError, ValueError):
        return None


# ------------------------------------------------- CI collection from a job's own pytest report
#
# A fleet job that runs tests but publishes no junit (an integration, golden, e2e or LangGraph job:
# 7 of the 11 unknown heads read on 2026-12-13) still prints pytest's report in its log. The log
# counts only when every pytest session in it is COMPLETE: a `collected N items` (or xdist's
# `N workers [N items]`) header, then per-file progress lines (`tests/x.py ..s [ 40%]`, wrapped
# continuations belong to the file above) or per-node verbose lines (`tests/x.py::t PASSED`) whose
# outcomes add up to exactly N, then pytest's summary line. A summary with no complete session
# before it (a `-q` run prints no file names), a session cut short, a rootdir other than the
# checkout, or fewer complete sessions than the job has test steps makes the log `None`: unknown.
CI_LOG_PREFIX = re.compile(r"^\d{4}-\d\d-\d\dT[\d:.]+Z ?")
CI_LOG_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
CI_LOG_SESSION_START = re.compile(r"^=+\s*test session starts\s*=+$")
CI_LOG_COLLECTED = re.compile(
    r"(?:^|\.\.\. |\s)collected (\d+) items?(?: / (\d+) deselected)?(?: / (\d+) selected)?\s*$"
)
CI_LOG_XDIST = re.compile(r"^\d+ workers? \[(\d+) items?\]\s*$")
CI_LOG_FILE_LINE = re.compile(r"^(\S+\.py) ([.sFExX]+)\s*(?:\[\s*\d+%\])?\s*$")
CI_LOG_CONTINUATION = re.compile(r"^([.sFExX]+)\s*\[\s*\d+%\]\s*$")
CI_LOG_VERBOSE = re.compile(
    r"^(?:\[gw\d+\] \[\s*\d+%\] (PASSED|FAILED|SKIPPED|XFAIL|XPASS|ERROR) (\S+\.py::.+)"
    r"|(\S+\.py::.+?) (PASSED|FAILED|SKIPPED|XFAIL|XPASS|ERROR)(?:\s.*)?)$"
)
CI_LOG_SUMMARY = re.compile(
    r"^=*\s*(?:no tests ran|\d+ (?:passed|failed|skipped|xfailed|xpassed|errors?|deselected"
    r"|warnings?|rerun)\b.*?) in [\d.]+s\b"
)
CI_LOG_ROOTDIR = re.compile(r"^rootdir: (\S+)")
CI_LOG_OUTCOME = {
    ".": "passed", "s": "skipped", "F": "failed", "E": "failed", "x": "skipped", "X": "passed",
    "PASSED": "passed", "FAILED": "failed", "SKIPPED": "skipped", "XFAIL": "skipped",
    "XPASS": "passed", "ERROR": "failed",
}  # fmt: skip


def _job_log_collection(log: bytes, *, repo_name: str, test_steps: int) -> dict | None:
    """{"cases": {(classname, name): outcome}, "nodes": {node: outcome}, "files": {file: outcome},
    "sessions": n} from one job's log, or None unless every pytest session in it is complete with a
    verified checkout rootdir (see the block comment)."""
    if len(log) > CI_JUNIT_MAX_BYTES:
        return None
    cases: dict[tuple[str, str], str] = {}
    nodes: dict[str, str] = {}
    files: dict[str, str] = {}
    sessions = 0
    current: dict | None = None
    session_rootdir: str | None = None
    checkout = f"/{repo_name}/{repo_name}"
    for raw in log.decode("utf-8", "replace").splitlines():
        line = CI_LOG_ANSI.sub("", CI_LOG_PREFIX.sub("", raw)).rstrip()
        if CI_LOG_SESSION_START.match(line):
            if current is not None or session_rootdir is not None:
                return None
            continue
        rootdir = CI_LOG_ROOTDIR.match(line)
        if rootdir:
            if current is not None or session_rootdir is not None:
                return None
            path = rootdir.group(1).replace("\\", "/").rstrip("/")
            if not path.endswith(checkout):
                return None
            session_rootdir = path
            continue
        header = CI_LOG_COLLECTED.search(line) or CI_LOG_XDIST.match(line)
        if header:
            if current is not None or session_rootdir is None:
                return None  # second header before first ended, or missing verified rootdir
            groups = [g for g in header.groups() if g is not None]
            expected = int(groups[-1]) if len(groups) == 3 else int(groups[0])
            current = {
                "expected": expected,
                "seen": 0,
                "file": None,
                "cases": {},
                "nodes": {},
                "files": {},
                "rootdir": session_rootdir,
            }
            session_rootdir = None
            continue
        if CI_LOG_SUMMARY.match(line):
            if (
                current is None
                or not current.get("rootdir")
                or current["seen"] != current["expected"]
            ):
                return None
            for key, outcome in current["cases"].items():
                cases[key] = _merge_outcome(cases.get(key), outcome)
            for node, outcome in current["nodes"].items():
                nodes[node] = _merge_outcome(nodes.get(node), outcome)
            for file, outcome in current["files"].items():
                files[file] = _merge_outcome(files.get(file), outcome)
            sessions += 1
            current = None
            session_rootdir = None
            continue
        if current is None:
            continue
        verbose = CI_LOG_VERBOSE.match(line)
        if verbose:
            word = verbose.group(1) or verbose.group(4)
            node = verbose.group(2) or verbose.group(3)
            outcome = CI_LOG_OUTCOME[word]
            key = _junit_address(node)
            current["cases"][key] = _merge_outcome(current["cases"].get(key), outcome)
            current["nodes"][node] = _merge_outcome(current["nodes"].get(node), outcome)
            file = node.split("::", 1)[0]
            current["files"][file] = _merge_outcome(current["files"].get(file), outcome)
            current["seen"] += 1
            current["file"] = None
            continue
        progress = CI_LOG_FILE_LINE.match(line)
        chars = None
        if progress:
            current["file"], chars = progress.group(1), progress.group(2)
        else:
            continuation = CI_LOG_CONTINUATION.match(line)
            if continuation:
                if current["file"]:
                    chars = continuation.group(1)
            else:
                current["file"] = None
        if chars:
            file = current["file"]
            for char in chars:
                current["files"][file] = _merge_outcome(
                    current["files"].get(file), CI_LOG_OUTCOME[char]
                )
            current["seen"] += len(chars)
    if current is not None or session_rootdir is not None or sessions == 0 or sessions < test_steps:
        return None
    return {"cases": cases, "nodes": nodes, "files": files, "sessions": sessions}


def ci_junit_collection(repo: str, head: str, *, gh=None) -> dict:
    """The test cases CI ran on `repo` at exactly `head`, or why that cannot be known.

    Returns {"source": "ci_junit", "cases": {(classname, name): outcome}, "files": set | None,
    "log_files": {file: outcome}, "log_nodes": {node: outcome}, "runs": [run ids], "junits": n,
    "logs": n} when the evidence is complete, else {"source": None, "unknown": reason}. A test job
    that publishes no junit (or every job of a python version with a junit shortfall) is read from
    its own log (`_job_log_collection`) and adds to `log_nodes` (verbose runs) and `log_files`.
    Never raises."""
    fetch = gh or _gh_api_bytes
    if str(os.environ.get(CI_JUNIT_FLAG, "1")).strip() == "0":
        return {"source": None, "unknown": f"{CI_JUNIT_FLAG}=0"}
    head = head.strip().lower()
    if len(head) not in (40, 64) or not all(c in "0123456789abcdef" for c in head):
        return {"source": None, "unknown": "requested head is not a git object name"}
    try:
        listing = json.loads(
            fetch(
                f"repos/{repo}/actions/runs?head_sha={head}&event=pull_request"
                f"&per_page={CI_RUNS_PAGE}"
            )
        )
        if int(listing.get("total_count") or 0) > CI_RUNS_PAGE:
            return {"source": None, "unknown": "more pull_request runs on this head than one page"}
        commit_cache: dict[str, dict | None] = {}
        cases: dict[tuple[str, str], str] = {}
        files: set[str] | None = set()
        runs: list[int] = []
        junits = 0
        logs = 0
        log_files: dict[str, str] = {}  # file -> outcome, from jobs that publish no junit
        log_nodes: dict[str, str] = {}  # raw node -> outcome, from verbose/xdist job logs
        repo_name = repo.split("/", 1)[-1]
        logs_enabled = str(os.environ.get(CI_LOG_FLAG, "1")).strip() != "0"
        for run in listing.get("workflow_runs") or []:
            run_head = str(run.get("head_sha") or "").strip().lower()
            if run_head != head or run.get("conclusion") != "success":
                continue
            jobs = json.loads(fetch(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100"))
            if int(jobs.get("total_count") or 0) > 100:
                return {"source": None, "unknown": f"run {run['id']}: more than 100 jobs"}
            need: dict[str, list[tuple[int | None, str, int]]] = {}
            from_logs = 0
            for job in jobs.get("jobs") or []:
                test_steps = sum(
                    1
                    for step in job.get("steps") or []
                    if step.get("conclusion") == "success"
                    and CI_TEST_STEP.search(str(step.get("name") or ""))
                    and not CI_NON_TEST_STEP.search(str(step.get("name") or ""))
                )
                if not test_steps:
                    continue
                version = CI_JOB_PYTHON.search(str(job.get("name") or ""))
                if version is None:
                    # ORCH-ANCHOR: ci-job-log-evidence
                    read = None
                    if job.get("id") is not None and logs_enabled:
                        read = _job_log_collection(
                            fetch(f"repos/{repo}/actions/jobs/{job['id']}/logs"),
                            repo_name=repo_name,
                            test_steps=test_steps,
                        )
                    if read is None:
                        return {
                            "source": None,
                            "unknown": f"run {run['id']} job {str(job.get('name'))[:60]!r} ran "
                            "tests, publishes no junit, and its log shows no complete pytest report",
                        }
                    for node, outcome in read["nodes"].items():
                        log_nodes[node] = _merge_outcome(log_nodes.get(node), outcome)
                    for file, outcome in read["files"].items():
                        log_files[file] = _merge_outcome(log_files.get(file), outcome)
                    logs += 1
                    from_logs += 1
                    continue
                need.setdefault(version.group(1), []).append(
                    (job.get("id"), str(job.get("name") or ""), test_steps)
                )
            if not need:
                if from_logs:
                    runs.append(int(run["id"]))
                continue
            listing_art = json.loads(
                fetch(f"repos/{repo}/actions/runs/{run['id']}/artifacts?per_page=100")
            )
            have: dict[str, int] = {}
            for art in listing_art.get("artifacts") or []:
                match = CI_JUNIT_ARTIFACT.search(str(art.get("name") or ""))
                if (
                    not match
                    or int(match.group(2)) != int(run.get("run_attempt") or 1)
                    or art.get("expired")
                ):
                    continue
                if int(art.get("size_in_bytes") or 0) > CI_JUNIT_MAX_BYTES:
                    return {"source": None, "unknown": f"artifact {art.get('name')} too large"}
                payload = _artifact_junits(fetch(f"repos/{repo}/actions/artifacts/{art['id']}/zip"))
                if payload is None:
                    return {"source": None, "unknown": f"artifact {art.get('name')} unreadable"}
                if not payload:
                    continue
                have[match.group(1)] = have.get(match.group(1), 0) + 1
                for item in payload:
                    attested = item.get("tested_sha")
                    if not attested:
                        return {
                            "source": None,
                            "unknown": f"artifact {art.get('name')!r} does not attest tested_sha",
                        }
                    untrust = _tested_sha_trust_reason(
                        repo, head, attested, fetch, commit_cache=commit_cache
                    )
                    if untrust:
                        return {
                            "source": None,
                            "unknown": f"artifact {art.get('name')!r} {untrust}",
                        }
                    junits += 1
                    for key, outcome in item["cases"].items():
                        cases[key] = _merge_outcome(cases.get(key), outcome)
                    files = files | item["files"] if (files is not None and item["files"]) else None
            short = {
                v: version_jobs
                for v, version_jobs in need.items()
                if have.get(v, 0) < len(version_jobs)
            }
            uncovered: list[str] = []
            for v in sorted(short):
                if not logs_enabled:
                    uncovered.append(v)
                    continue
                # Without a job-level artifact mapping, any job of a short version could be the
                # uncovered one: require complete log evidence for every job of that version.
                version_reads: list[dict] = []
                for job_id, _job_name, job_test_steps in short[v]:
                    if job_id is None:
                        version_reads = []
                        break
                    read = _job_log_collection(
                        fetch(f"repos/{repo}/actions/jobs/{job_id}/logs"),
                        repo_name=repo_name,
                        test_steps=job_test_steps,
                    )
                    if read is None:
                        version_reads = []
                        break
                    version_reads.append(read)
                if len(version_reads) != len(short[v]):
                    uncovered.append(v)
                    continue
                for read in version_reads:
                    for node, outcome in read["nodes"].items():
                        log_nodes[node] = _merge_outcome(log_nodes.get(node), outcome)
                    for file, outcome in read["files"].items():
                        log_files[file] = _merge_outcome(log_files.get(file), outcome)
                    logs += 1
            if uncovered:
                return {
                    "source": None,
                    "unknown": f"run {run['id']}: test jobs without a junit artifact for python "
                    + ", ".join(uncovered),
                }
            runs.append(int(run["id"]))
        if not junits and not logs:
            return {"source": None, "unknown": "no CI test run on this head published a junit"}
        return {
            "source": "ci_junit",
            "cases": cases,
            "files": files if junits else set(),
            "log_files": log_files,
            "log_nodes": log_nodes,
            "runs": runs,
            "junits": junits,
            "logs": logs,
        }
    except Exception as exc:  # noqa: BLE001 - unreadable CI evidence is unknown, never "not run"
        return {"source": None, "unknown": f"{type(exc).__name__}: {str(exc)[:120]}"}


def _junit_address(node: str) -> tuple[str, str]:
    """pytest's own junit mapping of a node id (`_pytest.junitxml.mangle_test_address`)."""
    path, bracket, params = node.partition("[")
    names = path.split("::")
    names[0] = re.sub(r"\.py$", "", names[0].replace("/", "."))
    names[-1] += bracket + params
    return ".".join(names[:-1]), names[-1]


def _classname_resolves(classname: str, root: Path) -> bool:
    parts = classname.split(".")
    return any(
        (root / Path(*parts[:i])).with_suffix(".py").is_file() for i in range(len(parts), 0, -1)
    )


CI_CHECKOUT_SKIP_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "node_modules",
        ".eggs",
    }
)


def _checkout_py_files(root: Path) -> list[tuple[str, tuple[str, ...]]]:
    """Every `.py` file inside `root` as `(posix_relpath, path_parts)`, skipping tool/venv dirs."""
    resolved_root = root.resolve()
    found: list[tuple[str, tuple[str, ...]]] = []
    for dirpath, dirnames, filenames in os.walk(resolved_root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in CI_CHECKOUT_SKIP_DIRS)
        base = Path(dirpath)
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            candidate = base / name
            try:
                if not candidate.is_file() or not candidate.resolve().is_relative_to(resolved_root):
                    continue
            except OSError:
                continue
            rel = candidate.relative_to(resolved_root)
            found.append((rel.as_posix(), rel.parts))
    return found


def _resolve_log_path(
    raw_path: str, checkout_files: list[tuple[str, tuple[str, ...]]]
) -> str | None:
    """Resolve a pytest terminal path to a unique checkout `.py` file by component suffix.

    Pytest prints terminal paths relative to its invocation cwd even when `rootdir` is the repo
    checkout. Without cwd proof, a path is usable only when it matches exactly one checkout file
    by path-component suffix; missing or ambiguous matches return None (unknown).
    """
    from pathlib import PurePosixPath

    if not isinstance(raw_path, str) or not raw_path.strip():
        return None
    norm = raw_path.replace("\\", "/")
    if Path(raw_path).is_absolute() or norm.startswith("/"):
        return None
    parts = PurePosixPath(norm).parts
    if not parts or ".." in parts or ":" in parts[0]:
        return None
    depth = len(parts)
    matches = [
        rel
        for rel, candidate_parts in checkout_files
        if len(candidate_parts) >= depth and candidate_parts[-depth:] == parts
    ]
    return matches[0] if len(matches) == 1 else None


def _ci_junit_verdict(nodes, evidence: dict, worktree) -> tuple[bool | None, dict[str, str]]:
    """(ci_collected, per-node reading) from complete junit evidence. Per node: `passed` (CI ran it
    and it passed: CI disagrees), `not_collected` (no case of its file ran in CI), or a reason it is
    neither (`skipped`, `failed`, `file_collected` when its file ran but the node is not found).
    ci_collected is False only when every node is `not_collected`, True only when every node is
    `passed`, None otherwise; also None when the junit cases or log paths do not map uniquely onto
    this checkout."""
    from pathlib import PurePosixPath

    junit_cases = evidence.get("cases") or {}
    raw_log_files = evidence.get("log_files") or {}
    raw_log_nodes = evidence.get("log_nodes") or {}
    root = Path(worktree)
    resolvable = {}
    for classname, _name in junit_cases:
        if classname not in resolvable:
            resolvable[classname] = _classname_resolves(classname, root)
    if not junit_cases and not raw_log_files and not raw_log_nodes:
        return None, {}
    if junit_cases and sum(resolvable[c] for c, _ in junit_cases) < CI_JUNIT_MIN_RESOLVED * len(
        junit_cases
    ):
        return None, {}
    all_cases: dict[tuple[str, str], str] = dict(junit_cases)
    resolved_log_files: dict[str, str] = {}
    if raw_log_files or raw_log_nodes:
        checkout_files = _checkout_py_files(root)
        resolved_paths: dict[str, str] = {}

        def _canonical(raw_file: str) -> str | None:
            if raw_file not in resolved_paths:
                found = _resolve_log_path(raw_file, checkout_files)
                if found is None:
                    return None
                resolved_paths[raw_file] = found
            return resolved_paths[raw_file]

        for raw_file, outcome in raw_log_files.items():
            canonical = _canonical(raw_file)
            if canonical is None:
                return None, {}
            resolved_log_files[canonical] = _merge_outcome(
                resolved_log_files.get(canonical), outcome
            )
        for raw_node, outcome in raw_log_nodes.items():
            raw_file, sep, rest = raw_node.partition("::")
            if not sep:
                return None, {}
            canonical = _canonical(raw_file)
            if canonical is None:
                return None, {}
            key = _junit_address(f"{canonical}::{rest}")
            all_cases[key] = _merge_outcome(all_cases.get(key), outcome)
            resolved_log_files[canonical] = _merge_outcome(
                resolved_log_files.get(canonical), outcome
            )
    prefixes: set[str] = set()
    for classname in resolvable:
        parts = classname.split(".")
        prefixes.update(".".join(parts[:i]) for i in range(1, len(parts) + 1))
    files = evidence.get("files")
    reading: dict[str, str] = {}
    for node in sorted(nodes):
        outcome = all_cases.get(_junit_address(node))
        file = PurePosixPath(node.split("::", 1)[0]).as_posix()
        module = _junit_address(file + "::x")[0]
        if outcome is not None:
            reading[node] = outcome
        elif (
            module in prefixes
            or (files is not None and file in files)
            or file in resolved_log_files
        ):
            reading[node] = "file_collected"
        else:
            reading[node] = "not_collected"
    values = set(reading.values())
    if values == {"not_collected"}:
        return False, reading
    if values == {"passed"}:
        return True, reading
    return None, reading


def _head_failure(
    run, worktree, *, rerun, target: str = "", head: str | None = None, ci_reader=None
) -> dict | None:
    """What a shadow run on a PR head says about its named tests, or None when none failed.

    Two observations, never one: the failing checks are run a second time on the same checkout
    (`reproduced`), and each failing node is checked against the PR's CI module list
    (`ci_collected`). CI is green when the closer reaches a merge, so a node CI collects there was
    run and passed by CI: a local failure on it is the machine disagreeing with CI (#1156), not a
    defect. `reproduced` requires the same failing pytest nodes per check id on the rerun, not
    merely another FAIL. `ci_collected` is False only when every node is outside CI collection,
    True when every node is collected, and None when the set is mixed or unknown. `failing_nodes`
    is None when pytest's output cannot name every failure.

    The CI record read (`ci_evidence`): Orchestrator's declared shard list (`pr_shards`), or, for
    every other repository, the junit test cases CI published for this exact `head`
    (`ci_junit`, read by `ci_reader`, default `ci_junit_collection`, only once the failure
    reproduced; a test job without a junit contributes its log's complete pytest report). There a node counts as collected only if CI ran AND passed it; a skipped or
    unmatched node is neither. When no record can be read, `ci_unknown` says why.
    """
    failed = _named_pytest_failures(run)
    if not failed:
        return None
    ids = [str(row.get("id")) for row in failed]
    nodes_by_check: dict[str, list[str]] = {}
    collected: set[str] = set()
    nodes: set[str] | None = collected
    for row in failed:
        found = _failed_nodes(row)
        cid = str(row.get("id"))
        if found is None:
            nodes = None
            break
        nodes_by_check[cid] = sorted(found)
        collected |= found
    node_mismatch = False
    try:
        again = {str(r.get("id")): r for r in (rerun(ids) or {}).get("check_results") or []}
        reproduced: bool | None = True
        for row in failed:
            cid = str(row.get("id"))
            ar = again.get(cid) or {}
            if ar.get("status") != "FAIL" or not _assertion_failed(ar):
                reproduced = False
                break
            initial = _failed_nodes(row)
            reran = _failed_nodes(ar)
            if initial is None or reran is None or initial != reran:
                reproduced = False
                node_mismatch = True
                break
    except Exception:  # noqa: BLE001 - an unrunnable rerun confirms nothing
        reproduced = None
        node_mismatch = False
    ci_collected = None
    ci_evidence: str | None = None  # which CI record was READ (a mixed reading still has one)
    ci_unknown: str | None = None  # why no CI record could be read
    ci_nodes: dict[str, str] | None = None
    ci_runs: list[int] | None = None
    if nodes and worktree:
        modules = _head_ci_modules(worktree, target)
        files = {Path(node.split("::", 1)[0]) for node in nodes}
        root_path = Path(worktree).resolve()
        in_tree = all(
            not file.is_absolute()
            and ".." not in file.parts
            and (root_path / file).is_file()
            and (root_path / file).resolve() == root_path / file
            for file in files
        )
        if not in_tree:
            ci_unknown = CI_NODE_NOT_IN_CHECKOUT
        elif modules is not None:
            ci_evidence = "pr_shards"
            paths = {file.as_posix() for file in files}
            if paths.isdisjoint(modules):
                ci_collected = False
            elif paths <= modules:
                ci_collected = True
        elif reproduced is not True:
            ci_unknown = "not read: the failure did not reproduce"
        elif not head or "#" not in str(target):
            ci_unknown = "no exact head to read CI evidence for"
        else:
            # ORCH-ANCHOR: ci-junit-evidence
            read_ci = ci_reader or ci_junit_collection
            evidence = read_ci(str(target).split("#", 1)[0], str(head))
            if evidence.get("source") == "ci_junit":
                ci_collected, ci_nodes = _ci_junit_verdict(nodes, evidence, root_path)
                ci_runs = list(evidence.get("runs") or [])
                if ci_nodes:
                    ci_evidence = "ci_junit"
                else:
                    ci_unknown = "the CI junit cases do not map onto this checkout"
            else:
                ci_unknown = str(evidence.get("unknown") or "unknown")[:200]
    root = str(worktree or "")
    summary: list[str] = []
    for row in failed:
        for line in str(row.get("stdout_tail") or "").splitlines():
            if line.startswith("FAILED ") and len(summary) < HEAD_FAILURE_SUMMARY_LINES:
                summary.append(line[:240])
    return {
        "check_ids": ids,
        # The worktree path is a disposable checkout: the command is shown relative to its root.
        "commands": [
            str(row.get("command") or "").replace(root + "/", "").replace(root, ".")[:240]
            for row in failed
        ],
        "command_hashes": [_pytest_command_hash(row.get("command"), worktree) for row in failed],
        "failing_nodes": sorted(nodes) if nodes else None,
        "nodes_by_check": nodes_by_check if nodes else None,
        "reproduced": reproduced,
        "node_mismatch": node_mismatch if reproduced is False else False,
        "ci_collected": ci_collected,
        "ci_collection_source": ci_evidence if ci_collected is not None else None,
        "ci_evidence": ci_evidence,
        "ci_unknown": ci_unknown if ci_evidence is None else None,
        "ci_nodes": ci_nodes,
        "ci_runs": ci_runs,
        "summary": summary,
    }


HEAD_FAILURE_STATES = ("confirmed", "flaky", "ci_disagrees", "unconfirmed")


def head_failure_state(head_failure: dict | None) -> str | None:
    """One word for a shadow head failure; only `confirmed` is evidence of an unmet criterion.

    confirmed     failed twice on the head, and CI's own record shows it ran none of the failing
                  nodes (Orchestrator: outside the PR's CI shards; other repos: absent from the
                  junit CI published for this head)
    flaky         the second run passed
    ci_disagrees  CI collects every failing node, so CI green at merge ran and passed them
    unconfirmed   the rerun could not run, nodes cannot all be named, CI collection is mixed or
                  UNKNOWN (no complete CI record: see `ci_failure_class`), or the rerun's failing
                  nodes differ by check id
    """
    if not isinstance(head_failure, dict):
        return None
    if head_failure.get("node_mismatch"):
        return "unconfirmed"
    if head_failure.get("reproduced") is False:
        return "flaky"
    if head_failure.get("ci_collected") is True:
        return "ci_disagrees"
    if (
        head_failure.get("reproduced") is True
        and head_failure.get("ci_collected") is False
        and head_failure.get("ci_collection_source") in CI_COLLECTION_SOURCES
    ):
        return "confirmed"
    return "unconfirmed"


CI_COLLECTION_SOURCES = ("pr_shards", "ci_junit")


def ci_failure_class(head_failure: dict | None) -> str | None:
    """confirmed / unknown / unconfirmed for a head failure, as the arrival line counts it.

    unknown  reproduced, every node named, and no CI record could be read (`ci_unknown`): the
             repository's CI exposes no collected-test list for this head. Never confirms, and is
             counted apart so it is never mistaken for zero.
    """
    if not isinstance(head_failure, dict):
        return None
    state = head_failure_state(head_failure)
    if state is None:
        return None
    if state == "confirmed":
        return "confirmed"
    if (
        state == "unconfirmed"
        and head_failure.get("reproduced") is True
        and head_failure.get("failing_nodes")
        and not head_failure.get("node_mismatch")
        and not head_failure.get("ci_evidence")
        and head_failure.get("ci_collection_source") is None
        and head_failure.get("ci_unknown")
        and head_failure.get("ci_unknown") != CI_NODE_NOT_IN_CHECKOUT
    ):
        return "unknown"
    return "unconfirmed"


def head_failure_on(target: str, head: str, *, events=None) -> dict | None:
    """The latest executed shadow observation of `target` at exactly `head`, with its head failure.

    Returns {"state": ..., "head_failure": ..., "event_id": ..., "created_ts": ...}; `state` is None
    when the observation found no failing named test. None when no execution observed that head:
    the head moved since, or the shadow budget never reached it. Never raises.
    """
    try:
        rows = (
            events
            if events is not None
            else feedback.runtime_ac_gate_events(
                cutoff_ts=int(time.time()) - 30 * 86400, limit=20000
            )
        )
    except Exception:  # noqa: BLE001 - an unread event plane is no observation
        return None
    found = None
    for row in rows:
        if (
            row.get("shadow_only")
            and row.get("gate_status") == "executed"
            and str(row.get("target") or "").lower() == str(target).lower()
            and row.get("observed_head_sha") == head
            and (found is None or row.get("created_ts", 0) >= found.get("created_ts", 0))
        ):
            found = row
    if found is None:
        return None
    hf = found.get("head_failure")
    return {
        "state": head_failure_state(hf),
        "head_failure": hf,
        "event_id": found.get("event_id"),
        "created_ts": found.get("created_ts"),
    }


def _failed_nodes_in_run(run) -> set[str] | None:
    """Failing nodes parsed from a stored recheck transcript."""
    nodes: set[str] = set()
    rows = run.get("check_results") if isinstance(run, dict) else None
    for row in rows or []:
        if isinstance(row, dict) and row.get("status") == "FAIL":
            found = _failed_nodes(_failing_source(row))
            if found is None:
                return None
            nodes |= found
    return nodes or None


def _previous_failure(issue: str, nodes: set[str]) -> bool:
    """Whether an earlier post-merge recheck FAILed this issue on exactly these nodes.

    That FAIL already reopened the issue (or found it open) once; a second one on the same nodes
    is the machine disagreeing with CI again, not a new broken delivery (#1156: three reopens).
    """
    if not issue or not nodes:
        return False
    try:
        with feedback._conn() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM completion_events "
                "WHERE producer='runtime_ac_gate' AND phase='post_merge_recheck'"
            ).fetchall()
    except Exception as exc:
        # Unreadable history keeps the FAIL; it never invents a repeat.
        print(
            f"runtime_ac_gate: post-merge history read failed for {issue}: {exc}",
            file=sys.stderr,
        )
        return False
    for (raw,) in rows:
        try:
            stored = json.loads(raw).get("runtime_ac_post_merge")
        except (ValueError, TypeError, AttributeError):
            continue
        if not isinstance(stored, dict) or stored.get("result") != "FAIL":
            continue
        if str(stored.get("issue") or "").lower() != issue.lower():
            continue
        previous = None
        transcript_loaded = False
        transcript_path = stored.get("transcript_path")
        if isinstance(transcript_path, str) and transcript_path:
            try:
                transcript = json.loads(Path(transcript_path).read_text("utf-8"))
                if not isinstance(transcript, dict):
                    raise TypeError("transcript payload is not an object")
            except (OSError, ValueError, TypeError):
                transcript = None
            else:
                transcript_loaded = True
                previous = _failed_nodes_in_run(transcript)
        if not transcript_loaded:
            # Persisted `failing_nodes` is bounded by feedback's completion sanitizer (32 items,
            # 256 chars each, plus secret redaction). Only trust it as complete when it is
            # strictly below every sanitizer ceiling so a truncated set never matches a subset.
            stored_nodes = stored.get("failing_nodes")
            if (
                isinstance(stored_nodes, list)
                and len(stored_nodes) < feedback.MAX_COMPLETION_LIST_ITEMS
                and all(
                    isinstance(node, str)
                    and len(node) < feedback.MAX_COMPLETION_STRING_CHARS
                    and node != "[REDACTED]"
                    for node in stored_nodes
                )
            ):
                previous = set(stored_nodes)
        if previous == nodes:
            return True
    return False


def recheck_merged(
    spec: dict,
    merged_worktree: str | Path,
    *,
    allow_command_checks: bool | None = None,
    merge_ci_green: bool = False,
    base_ref: str = "HEAD^",
    propagate_errnos: frozenset[int] = frozenset(),
) -> dict:
    """Run the existing named-check/break runner; manual or missing evidence is unknown.

    A FAIL names its failing checks in `failed_checks` ({id, type, failing_nodes}), which
    `main_tip_check` reruns.

    `base_ref` is the pre-delivery code a deliberate break is measured against: the merge
    parent (`HEAD^`) for a merged commit, the merge base with the default branch for an
    unmerged PR head (`gate_status`).

    The caller provisions and pins the merge commit. Never mutate the authored spec
    or consume this observation as merge authority. An UNRUNNABLE result carries its
    `reason` (one of UNRUNNABLE_REASONS), because "cannot run" has four causes and only one
    of them — `manual_only`, a spec with no executable check — is about the delivery.
    `ci_disagrees` is a local assertion FAIL on a CI-green merge (CI passed the failing nodes,
    or the same nodes already failed this issue once); it is commented and never reopens.
    Callers can opt in to handling selected OS failures with `propagate_errnos`.
    """
    allow = (
        post_merge_commands_allowed(os.environ)
        if allow_command_checks is None
        else bool(allow_command_checks)
    )
    interpreter = None
    try:
        current = copy.deepcopy(spec)
        context = current.setdefault("runtime_context", {})
        context["worktree"] = str(merged_worktree)
        interpreter = _worktree_interpreter(merged_worktree)
        context["python_interpreter"] = interpreter
        pin_break_base(current, base_ref, merged_worktree)
        verify = runtime_ac.run_verification
        if propagate_errnos:
            verify = partial(verify, propagate_errnos=propagate_errnos)
        run = verify(
            current,
            confirm_run=True,
            allow_command_checks=allow,
            timeout=env_int(os.environ, "ORCH_RUNTIME_AC_TIMEOUT", 120),
        )
        checks = run["check_results"]
        executable = [r for r in checks if r.get("type") != "manual"]

        # A failed assertion is evidence of a broken delivery. A tool error,
        # skipped command, missing break or manual-only spec is not that evidence.
        def assertion_failed(row):
            output = "\n".join(str(row.get(key) or "") for key in ("stdout_tail", "stderr_tail"))
            return row.get("returncode") == 1 and bool(
                re.search(r"\b[1-9]\d* failed\b|\bFAILED \(failures=[1-9]\d*", output)
            )

        def delivery_failed(row):
            if row.get("status") != "FAIL" or environment_mismatch(row):
                return False
            if row.get("type") == "deliberate_break":
                proof = _deliberate_break_proof(row)
                # local_verify distinguishes a broken candidate from a hollow
                # comparison. Confirm the candidate's assertion failure too:
                # FAIL_BROKEN alone can also describe a failed test launcher.
                return (
                    isinstance(proof, dict)
                    and proof.get("verdict") == "FAIL_BROKEN"
                    and not proof.get("error")
                    and assertion_failed(proof.get("green") or {})
                )
            # pytest exit 1 with a failure count proves assertion failure. Exit 2
            # (collection/import), 4 (bad invocation), 5 (no tests) and launcher
            # failures must not reopen a delivered issue.
            return assertion_failed(row)

        def environment_mismatch(row):
            """Recognize the runner's child-Python import failure, not a product assertion."""
            if not merge_ci_green or row.get("status") != "FAIL":
                return False
            candidate = row
            if row.get("type") == "deliberate_break":
                proof = _deliberate_break_proof(row)
                if not isinstance(proof, dict) or proof.get("verdict") != "FAIL_BROKEN":
                    return False
                candidate = proof.get("green") or {}
            if not isinstance(candidate, dict) or not assertion_failed(candidate):
                return False
            output = "\n".join(
                str(candidate.get(key) or "") for key in ("stdout_tail", "stderr_tail")
            )
            # A real failed assertion wins when both signals occur in one test run. The
            # environment classification is only for the isolated child-launcher failure.
            if re.search(r"\bAssertionError\b|\bassert(?:ion)?\s", output, re.I):
                return False
            return bool(
                re.search(
                    r"CalledProcessError[^\n]*(?:python|Python)|"
                    r"(?:subprocess\.|sys\.executable)[\s\S]*ModuleNotFoundError",
                    output,
                    re.I,
                )
            )

        if any(delivery_failed(r) for r in executable):
            result = "FAIL"
        elif executable_checks_passed(run):
            result = "PASS"
        else:
            result = "UNRUNNABLE"
        reason = None
        failing_nodes: set[str] | None = None
        ci_disagrees = None
        if result == "FAIL":
            failing_nodes = set()
            for row in executable:
                if delivery_failed(row):
                    found = _failed_nodes(_failing_source(row))
                    if found is None:
                        failing_nodes = None
                        break
                    failing_nodes |= found
            # A merge whose own CI is green collected and passed every node pytest collects
            # there: a local assertion failure on those nodes is the machine disagreeing with CI
            # (2026-11-23, #1156: KeyError 'active_status' on two tests CI's six shards passed).
            # Unknown CI coverage keeps the FAIL, but the same failing nodes on the same issue
            # never reopen it twice. A merge whose CI was not green keeps every FAIL.
            if merge_ci_green and failing_nodes:
                if all(_ci_collects(merged_worktree, node) for node in failing_nodes):
                    ci_disagrees = "ci_passed_nodes"
                elif _previous_failure(
                    str((spec.get("verification") or {}).get("source_issue") or ""),
                    failing_nodes,
                ):
                    ci_disagrees = "repeat_failure"
            if ci_disagrees:
                result, reason = "UNRUNNABLE", "ci_disagrees"
        check_evidence = _check_evidence(executable, merged_worktree)
        if result == "UNRUNNABLE" and reason is None:

            def hollow(row):
                if row.get("type") != "deliberate_break":
                    return False
                proof = _deliberate_break_proof(row)
                return isinstance(proof, dict) and proof.get("verdict") == "FAIL_HOLLOW"

            if not executable:
                reason = "manual_only"
            elif any(
                r.get("status") == "SKIP" and "allow-command-checks" in str(r.get("reason") or "")
                for r in executable
            ):
                reason = "commands_disabled"
            elif any(hollow(r) for r in executable):
                reason = "hollow_break"
            elif any(_tests_skipped(r) for r in executable):
                reason = "tests_skipped"
            elif any(environment_mismatch(r) for r in executable):
                reason = "environment_mismatch"
            else:
                reason = "incomplete"
        unproven = None
        if result == "UNRUNNABLE" and isinstance(run, dict):
            by_id = {str(row.get("id")): row for row in checks if isinstance(row, dict)}
            unproven = []
            for row in unproven_checks(run):
                match = by_id.get(str(row.get("id"))) or {}
                unproven.append(
                    {
                        **row,
                        "command": match.get("command"),
                    }
                )
        return {
            "result": result,
            "reason": reason,
            "unproven": unproven,
            "failed_checks": (
                [
                    {
                        "id": str(r.get("id")),
                        "type": str(r.get("type")),
                        "failing_nodes": _sorted_nodes(_failing_source(r)),
                    }
                    for r in executable
                    if delivery_failed(r)
                ]
                if result == "FAIL"
                else None
            ),
            "failing_nodes": sorted(failing_nodes) if failing_nodes else None,
            "check_evidence": check_evidence or None,
            "ci_disagrees": ci_disagrees,
            "interpreter": context["python_interpreter"],
            "transcript": json.dumps(run, indent=2, default=str),
        }
    except Exception as exc:
        if isinstance(exc, OSError) and exc.errno in propagate_errnos:
            raise
        message = str(exc)
        return {
            "result": "UNRUNNABLE",
            "reason": "tool_error",
            "interpreter": interpreter,
            "transcript": message,
            "tool_error_tail": message[-500:],
            "unproven": None,
        }


MAIN_TIP_VERDICTS = ("reproduces", "superseded", "unknown")


def main_tip_check(spec: dict, worktree: str | Path, failed_checks: list[dict] | None) -> dict:
    """Rerun a post-merge FAIL's own failing checks on the default branch's current tip.

    PAEM#2570 (2026-12-09): a recheck FAILed on #2571's merge commit, the issue was reopened, and
    #2572 had already repaired it on main four days before. The reopen cost an agent PR closed
    unmerged and a strong-judge call. A FAIL is still true about its merge commit; this asks
    whether it is still true about the issue. Only `command` checks are rerun (a deliberate
    break's base is the merge parent, which means nothing on another commit), so any other
    failing check reads `unknown`, and `unknown` reopens as before.

    reproduces  every failing check fails an assertion again on the tip, and a pytest check fails
                on exactly the nodes it failed on the merge (#1763: case A failing on the merge and
                case B on the tip under one check ID are two defects, not one reproduced)
    superseded  every failing check passes on the tip, with no skipped tests
    unknown     anything else (unrunnable, skipped, not a command check, tool error)
    """
    checks = failed_checks or []
    if not checks or any(
        not isinstance(c, dict) or c.get("type") != "command" or not c.get("id") for c in checks
    ):
        return {"verdict": "unknown", "reason": "only command checks can be rerun on the tip"}
    ids = list(dict.fromkeys(str(c["id"]) for c in checks))
    try:
        current = copy.deepcopy(spec)
        context = current.setdefault("runtime_context", {})
        context["worktree"] = str(worktree)
        context["python_interpreter"] = _worktree_interpreter(worktree)
        run = runtime_ac.run_verification(
            current,
            confirm_run=True,
            allow_command_checks=post_merge_commands_allowed(os.environ),
            timeout=env_int(os.environ, "ORCH_RUNTIME_AC_TIMEOUT", 120),
            check_ids=ids,
        )
    except Exception as exc:  # noqa: BLE001 - a tip that cannot run says nothing either way
        return {"verdict": "unknown", "reason": f"tool_error: {type(exc).__name__}"}
    rows = {
        str(row.get("id")): row
        for row in run.get("check_results") or []
        if isinstance(row, dict) and row.get("type") == "command"
    }
    selected = [rows.get(cid, {}) for cid in ids]
    merge_nodes = {str(c["id"]): c.get("failing_nodes") for c in checks}
    if all(
        row.get("status") == "FAIL"
        and _assertion_failed(row)
        and _same_failing_nodes(row, merge_nodes.get(cid))
        for cid, row in zip(ids, selected, strict=True)
    ):
        return {"verdict": "reproduces", "reason": None, "reproduced_check_ids": ids}
    if all(_clean_pass(row) for row in selected):
        return {"verdict": "superseded", "reason": None}
    return {
        "verdict": "unknown",
        "reason": "the failing checks did not reach a uniform verdict on the tip",
    }


def _sorted_nodes(row) -> list[str] | None:
    nodes = _failed_nodes(row)
    return sorted(nodes) if nodes else None


def _same_failing_nodes(tip_row: dict, merge_nodes) -> bool:
    """Whether a tip FAIL is the merge's FAIL: for pytest, the same nodes, each side naming all.

    A check with no pytest nodes (a script) has nothing finer than its ID to compare. A pytest
    check whose merge or tip nodes are unnamed cannot be shown to be the same failure.
    """
    if not runtime_ac._invokes_pytest(tip_row.get("command")):
        return True
    tip_nodes = _failed_nodes(tip_row)
    return bool(tip_nodes) and isinstance(merge_nodes, list) and tip_nodes == set(merge_nodes)


def failed_checks_from_transcript(raw: bytes) -> list[dict]:
    """Recover assertion-failing check IDs from a verified legacy execution transcript."""
    try:
        rows = json.loads(raw).get("check_results")
    except (ValueError, AttributeError):
        return []
    if not isinstance(rows, list):
        return []
    return [
        {
            "id": row["id"],
            "type": row["type"],
            "failing_nodes": _sorted_nodes(_failing_source(row)),
        }
        for row in rows
        if isinstance(row, dict)
        and row.get("status") == "FAIL"
        and row.get("type") in {"command", "deliberate_break"}
        and row.get("id")
        and _assertion_failed(_failing_source(row))
    ]


def _clean_pass(row: dict) -> bool:
    output = "\n".join(str(row.get(key) or "") for key in ("stdout_tail", "stderr_tail"))
    code = row.get("returncode")
    return (
        row.get("status") == "PASS"
        and type(code) is int
        and code == 0
        and not SKIPPED_TESTS.search(output)
        and (
            not runtime_ac._invokes_pytest(row.get("command"))
            or bool(re.search(r"\b[1-9]\d* passed\b", output))
        )
    )


def _pytest_command_hash(command: Any, worktree: str | Path) -> str | None:
    """Identify the full pytest invocation independently of checkout and interpreter paths."""
    if not runtime_ac._invokes_pytest(command):
        return None
    argv = shlex.split(command)
    args = argv[3:] if argv[1:3] == ["-m", "pytest"] else argv[1:]
    prefix = str(worktree) + "/"
    normalized = [arg.removeprefix(prefix) for arg in args]
    return hashlib.sha256(json.dumps(normalized).encode()).hexdigest()


def _check_evidence(
    rows: list[dict], worktree: str | Path, *, passing_named_tests: list[dict] | None = None
) -> list[dict]:
    """Record non-manual check outcomes and execution codes without retaining raw output."""
    evidence = []
    for row in rows:
        if row.get("type") == "manual":
            continue
        nodes = _failed_nodes(row) if row.get("status") == "FAIL" else None
        evidence.append(
            {
                "id": row.get("id"),
                "type": row.get("type"),
                "status": row.get("status"),
                "command": row.get("command"),
                "command_hash": _pytest_command_hash(row.get("command"), worktree),
                "returncode": row.get("returncode"),
                "clean_pass": _clean_pass(row),
                "failing_nodes": sorted(nodes) if nodes else None,
                "passing_named_test": row in (passing_named_tests or []),
                # local_verify's own verdict for a deliberate break (FAIL_HOLLOW, FAIL_BROKEN, ...):
                # the defect audit reads a confirmed hollow test from it.
                "break_verdict": (row.get("deliberate_break_result") or {}).get("verdict"),
                # The check whose execution this row reused (runtime_ac runs a command once a run).
                "same_run_as": row.get("same_run_as"),
                # WHY a check did not pass, bounded: the runner's own one-line cause (the admission
                # refusal, a timeout, an unsafe marker), never its output. Until 2026-12-15 it was
                # dropped here, so 565 SKIP rows on 150 shadow heads carried no reason at all.
                "reason": (
                    None
                    if row.get("status") == "PASS"
                    else str(row.get("reason") or row.get("error") or "")[:EVIDENCE_REASON_CHARS]
                    or None
                ),
            }
        )
    return evidence


def _original_checks_passed(original: dict[str, str], evidence: list[dict]) -> bool:
    passed = {
        (row.get("id"), row.get("command_hash"))
        for row in evidence
        if isinstance(row, dict)
        and row.get("type") == "command"
        and row.get("status") == "PASS"
        and type(row.get("returncode")) is int
        and row["returncode"] == 0
        and row.get("clean_pass") is True
    }
    return bool(original) and original.items() <= passed


def _false_fail_count(*, rows: list[dict], since: int, now: int) -> int:
    """Every false FAIL in the window, not only the latest observation per PR."""
    return sum(
        1
        for row in rows
        if since <= int(row.get("created_ts") or 0) <= now
        and row.get("shadow_only")
        and row.get("gate_status") == "executed"
        and shadow_false_fail(row)
    )


def _post_merge_rows(since: int, now: int) -> list[dict]:
    with feedback._conn() as conn:
        rows = conn.execute(
            "SELECT created_ts, payload_json FROM completion_events WHERE producer='runtime_ac_gate' "
            "AND phase='post_merge_recheck' AND created_ts BETWEEN ? AND ?",
            (int(since), int(now)),
        ).fetchall()
    out = []
    for ts, raw in rows:
        try:
            result = json.loads(raw).get("runtime_ac_post_merge")
        except (ValueError, TypeError, AttributeError):
            continue
        if isinstance(result, dict):
            out.append({**result, "created_ts": int(ts)})
    return out


def _confirmed_hollow_tests(shadow: list[dict], merged: list[dict]) -> set[str]:
    """PRs whose hollow deliberate break later PASSED on another head or on the merge commit.

    `shadow` is the window's executed shadow rows in time order; `merged` its post-merge rechecks.
    """
    found: set[str] = set()
    for i, r in enumerate(shadow):
        target = str(r.get("target") or "").lower()
        head = r.get("observed_head_sha")
        if not target or not head or r["target"] in found:
            continue
        hollow = {
            row.get("id")
            for row in r.get("audit_evidence") or []
            if break_verdict(row) == "FAIL_HOLLOW" and row.get("id")
        }
        if not hollow:
            continue
        ts = int(r.get("created_ts") or 0)

        def strengthened(evidence) -> bool:
            passed = {row.get("id") for row in evidence or [] if break_verdict(row) == "PASS"}
            return hollow <= passed

        if any(
            str(later.get("target") or "").lower() == target
            and later.get("observed_head_sha")
            and later["observed_head_sha"] != head
            and int(later.get("created_ts") or 0) > ts
            and strengthened(later.get("audit_evidence"))
            for later in shadow[i + 1 :]
        ) or any(
            str(row.get("pr") or "").lower() == target
            and row.get("result") == "PASS"
            and int(row.get("created_ts") or 0) > ts
            and strengthened(row.get("check_evidence"))
            for row in merged
        ):
            found.add(r["target"])
    return found


def defect_audit(*, since: int, now: int, events=None, post_merge=None) -> dict:
    """Real defects this capability caught, and its false FAILs, from `since` to `now`.

    THE TRUTH SOURCE (owner decision 2026-12-12). A FAIL counts as a REAL defect only when two
    independent observations agree; one execution is never enough:
      post-merge  a recheck FAILed an assertion on the merge commit (CI-disputed FAILs are already
                  UNRUNNABLE `ci_disagrees`) AND the same failing checks fail again on the default
                  branch's tip (`main_tip` reproduces). A FAIL whose checks pass on the tip is
                  `superseded` (PAEM#2570) and is not one.
      pre-merge   a shadow run's named tests failed on a PR head twice, on nodes CI does not
                  collect (`head_failure_state` confirmed), AND a later observation of the same PR
                  passed those tests: a shadow run on a later head, or the post-merge recheck of
                  its merge commit. Something changed in the code and the criterion then passed.
      hollow      (owner decision 2026-12-17) a shadow run's deliberate break found the PR's tests
                  hollow (FAIL_HOLLOW: they pass against the base too), AND a later head of the
                  same PR, or its merge commit's recheck, PASSED that same break check: the tests
                  were changed until they discriminate. One hollow finding alone never counts
                  (56 of 63 PRs with a deliberate-break FAIL merged with nothing acting on it).
    A FALSE FAIL is a FAIL the runner graded on a named test whose own output said it passed
    (`false_fail_audit`), counting every executed shadow row in the window, not only the latest per PR.

    Until 2026-12-12 the renewal probe read `audit_sample - false_fail_count` as "real": the PRs
    whose named tests PASSED. Its "real 7" of 2026-12-11 was seven correct passes.
    Returns None-valued counts with `error` when the event plane cannot be read.
    """
    try:
        rows = (
            events
            if events is not None
            else feedback.runtime_ac_gate_events(cutoff_ts=since, limit=1_000_000)
        )
        merged = post_merge if post_merge is not None else _post_merge_rows(since, now)
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"[:300]}
    rows = [r for r in rows if since <= int(r.get("created_ts") or 0) <= now]
    merged = [r for r in merged if since <= int(r.get("created_ts") or 0) <= now]
    post_real, superseded, post_unknown = set(), set(), set()
    for r in merged:
        issue = str(r.get("issue") or "")
        if r.get("result") != "FAIL":
            continue
        tip = r.get("main_tip") or {}
        verdict = tip.get("verdict")
        original_ids = {
            c["id"]
            for c in r.get("failed_checks") or []
            if isinstance(c, dict) and c.get("type") == "command" and isinstance(c.get("id"), str)
        }
        reproduced_ids = tip.get("reproduced_check_ids")
        if (
            verdict == "reproduces"
            and re.fullmatch(r"[a-fA-F0-9]{40}", str(tip.get("sha") or ""))
            and original_ids
            and len(original_ids) == len(r.get("failed_checks") or [])
            and isinstance(reproduced_ids, list)
            and all(isinstance(cid, str) for cid in reproduced_ids)
            and set(reproduced_ids) == original_ids
        ):
            post_real.add(issue)
        elif verdict == "superseded":
            superseded.add(issue)
        else:
            post_unknown.add(issue)
    shadow = sorted(
        (r for r in rows if r.get("shadow_only") and r.get("gate_status") == "executed"),
        key=lambda r: int(r.get("created_ts") or 0),
    )
    states: dict[str, int] = {}
    pre_real: set[str] = set()
    for i, r in enumerate(shadow):
        state = head_failure_state(r.get("head_failure"))
        if state is None:
            continue
        states[state] = states.get(state, 0) + 1
        if state != "confirmed" or r["target"] in pre_real:
            continue
        hf = r.get("head_failure") or {}
        ids, commands = hf.get("check_ids") or [], hf.get("command_hashes") or []
        if not ids or len(ids) != len(commands) or len(set(ids)) != len(ids):
            continue
        original = dict(zip(ids, commands, strict=True))
        if not all(original.values()):
            continue
        target = str(r.get("target") or "").lower()
        head = r.get("observed_head_sha")
        if not target or not head:
            continue
        ts = int(r.get("created_ts") or 0)
        repaired_at_head = any(
            str(later.get("target") or "").lower() == target
            and later.get("observed_head_sha")
            and later["observed_head_sha"] != head
            and int(later.get("created_ts") or 0) > ts
            and _original_checks_passed(original, later.get("audit_evidence") or [])
            for later in shadow[i + 1 :]
        )
        repaired_at_merge = any(
            str(row.get("pr") or "").lower() == target
            and re.fullmatch(r"[a-fA-F0-9]{40}", str(row.get("merge_sha") or ""))
            and row.get("result") == "PASS"
            and int(row.get("created_ts") or 0) > ts
            and _original_checks_passed(original, row.get("check_evidence") or [])
            for row in merged
        )
        if repaired_at_head or repaired_at_merge:
            pre_real.add(r["target"])
    hollow_real = _confirmed_hollow_tests(shadow, merged) - pre_real
    summary = shadow_summary(now=now, events=rows)
    if "error" in summary:
        return {"error": summary["error"]}
    return {
        "real": len(post_real) + len(pre_real) + len(hollow_real),
        "real_post_merge": sorted(post_real),
        "real_pre_merge": sorted(pre_real),
        "real_hollow_confirmed": sorted(hollow_real),
        "false": _false_fail_count(rows=rows, since=since, now=now),
        "superseded": sorted(superseded),
        "post_merge_fail_unconfirmed": sorted(post_unknown),
        "head_failures": dict(sorted(states.items())),
        "executed_prs": summary.get("executed"),
        "prs": summary.get("prs"),
    }


def post_merge_summary() -> dict:
    """Read the existing event plane, including successful and unknown rechecks."""
    try:
        with feedback._conn() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM completion_events "
                "WHERE producer='runtime_ac_gate' AND phase='post_merge_recheck'"
            ).fetchall()
    except Exception as exc:
        return {"error": str(exc)}
    results = []
    malformed = 0
    for row in rows:
        try:
            payload = json.loads(row[0])
            result = payload.get("runtime_ac_post_merge", {})
            if not isinstance(result, dict) or result.get("result") not in {
                "PASS",
                "FAIL",
                "UNRUNNABLE",
            }:
                raise ValueError("post-merge result is missing a valid execution verdict")
        except (ValueError, TypeError, AttributeError):
            malformed += 1
            continue
        results.append(result)
    reasons: dict[str, int] = {}
    for r in results:
        if r.get("result") == "UNRUNNABLE":
            key = str(r.get("reason") or "unclassified")
            reasons[key] = reasons.get(key, 0) + 1
    summary = {
        "rechecked": len(results),
        # PASS is printed, not implied: a drained line reads "passed N ... unrunnable 0".
        "passed": sum(r.get("result") == "PASS" for r in results),
        "failed": sum(r.get("result") == "FAIL" for r in results),
        "reopened": sum(r.get("reopened") is True for r in results),
        "unrunnable": sum(r.get("result") == "UNRUNNABLE" for r in results),
        # Every cause counted beside the total, so "unrunnable 3" cannot read as "3 broken
        # deliveries" when it means the runner's own switch was off.
        "unrunnable_reasons": dict(sorted(reasons.items())),
    }
    if malformed:
        summary["malformed"] = malformed
    return summary


def format_post_merge_summary(section: dict) -> str:
    if section.get("error"):
        return f"runtime-AC post-merge: unmeasured ({section['error']})"
    # The reopen policy is a function of the switch and this section's executed count; it is
    # computed here, where it is printed, so the summary dict keeps the shape its readers pin.
    policy = reopen_policy(os.environ, section)
    reasons = section.get("unrunnable_reasons") or {}
    reason_bit = (
        " (" + ", ".join(f"{name} {count}" for name, count in sorted(reasons.items())) + ")"
        if reasons
        else ""
    )
    return (
        f"runtime-AC post-merge: rechecked {section['rechecked']}, "
        f"passed {section.get('passed', 0)}, "
        f"failed {section['failed']}, reopened {section['reopened']}, "
        f"unrunnable {section['unrunnable']}{reason_bit}"
        + (f", malformed {section['malformed']}" if section.get("malformed") else "")
        + f", reopen {policy['mode']} (executed {policy['executed']} of {policy['floor']})"
    )


def format_shadow_summary(section: dict) -> str:
    if section.get("error"):
        return f"runtime-AC shadow: unmeasured — {section['error']}"
    sample = section["audit_sample"]
    audit = (
        f"{section['false_fail_count']} of {len(sample)} ({', '.join(sample)})"
        if sample
        else "unmeasured (0 audited PRs)"
    )
    reasons = section.get("execution_unmeasured_reasons", {})
    reason_text = (
        "; recorded reasons (PRs per reason): "
        + ", ".join(f"{reason} {count}" for reason, count in sorted(reasons.items()))
        if reasons
        else ""
    )
    targets = section.get("would_fail_targets") or []
    unmet = " (unmet ACs: " + ", ".join(targets) + ")" if targets else " (unmet ACs)"
    latest = section.get("latest_reason_per_pr") or {}
    latest_text = (
        "; latest unmeasured state (PRs): "
        + ", ".join(f"{reason} {count}" for reason, count in sorted(latest.items()))
        if latest and latest != reasons
        else ""
    )
    return (
        f"runtime-AC shadow: PRs {section['prs']}, specs authored {section['specs_authored']}, "
        f"executed {section['executed']}, would-FAIL {section['would_fail']}{unmet}, "
        f"merged with unmet ACs {section['merged_with_unmet']}, false-FAIL audit {audit}; "
        f"execution unmeasured {section['execution_unmeasured']}{reason_text}{latest_text}"
    )


def spec_sha256(path: Path) -> str | None:
    try:
        return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _latest_closer_run(target: str, latest_run_fn=None) -> tuple[str | None, str | None]:
    lookup = latest_run_fn or feedback.latest_run_id_for_target
    try:
        return lookup(target, mode="remote"), None
    except Exception as exc:
        return None, str(exc)


def _record_gate_event(
    *,
    target: str,
    status: str,
    required_gate: bool,
    dry_run: bool,
    eligibility_info: dict,
    path: Path,
    blocks: bool,
    closer_run_id: str | None,
    terminal_reason: str | None = None,
    verifier_run_id: str | None = None,
    verifier_verdict: str | None = None,
    materialization_source: str | None = None,
    materialization_status: str | None = None,
    materialization_run_id: str | None = None,
) -> dict:
    """Write gate telemetry fail-open so observability never changes gate safety."""
    try:
        return feedback.record_runtime_ac_gate_event(
            target=target,
            gate_status=status,
            required=required_gate,
            dry_run=dry_run,
            eligibility_source=eligibility_info.get("source") or "none",
            eligibility_refs=eligibility_info.get("refs") or [],
            spec_path=str(path),
            spec_hash=spec_sha256(path),
            spec_path_matches_target=path == spec_path(target, spec_dir=path.parent),
            blocking=blocks,
            terminal_reason=terminal_reason,
            closer_run_id=closer_run_id,
            verifier_run_id=verifier_run_id,
            verifier_verdict=verifier_verdict,
            materialization_source=materialization_source,
            materialization_status=materialization_status,
            materialization_run_id=materialization_run_id,
        )
    except Exception as exc:
        return {"recorded": False, "error": str(exc)}


def env_flag(env: Mapping[str, Any], name: str) -> bool:
    return str(env.get(name, "")).strip().lower() in {"1", "true", "yes", "on"}


def env_int(env: Mapping[str, Any], name: str, default: int) -> int:
    try:
        return int(env.get(name, default))
    except (TypeError, ValueError):
        return default


POST_MERGE_COMMANDS_FLAG = "ORCH_RUNTIME_AC_POST_MERGE_COMMANDS"
# Three of these are about the SPEC or the delivery and are said on the issue: `manual_only` (no
# executable check at all), `hollow_break` (the deliberate break ran and the named test did not
# fail on the broken base, so the test proves nothing) and `tests_skipped` (the named test skipped
# or xfailed, so it did not run its proof). The other three are about the runner —
# `commands_disabled`, `tool_error`, `incomplete` (launcher, collection or invocation failures the
# verdict already refuses to count) — and are recorded without a comment. An UNRUNNABLE with no
# reason (rows written before this field) is unknown and is commented as before.
UNRUNNABLE_REASONS = (
    "commands_disabled",
    "manual_only",
    "hollow_break",
    # A named acceptance test that SKIPPED (or xfailed) exited 0 and read as PASS. 2026-11-09:
    # stranske/Workflows#4432 and Trend_Model_Project#6194 were closed as delivered from a bootstrap
    # placeholder's head because their canary test skips when its CLI is absent; the criterion (a real
    # pinned-CLI run, no skips) was never on main. A skipped test proves nothing about the delivery.
    "tests_skipped",
    "tool_error",
    "incomplete",
    "environment_mismatch",
    # A local assertion FAIL on a merge whose own CI is green: either CI collected and passed the
    # failing nodes (`ci_passed_nodes`), or the same nodes already FAILed this issue once
    # (`repeat_failure`). Said on the issue with its transcript; never reopens it (#1156, reopened
    # three times for two tests that read machine state).
    "ci_disagrees",
)
# pytest's summary ("1 passed, 2 skipped", "1 xfailed"), its -rs lines ("SKIPPED [1] ..."), and unittest's
# "OK (skipped=2)". Deliberately not "deselected": -k/-m selection is the command's own choice.
SKIPPED_TESTS = re.compile(
    r"\b[1-9]\d* (?:skipped|xfailed)\b|^SKIPPED \[|\(skipped=[1-9]\d*\)", re.M
)
RUNNER_SIDE_UNRUNNABLE = frozenset(
    {"commands_disabled", "tool_error", "incomplete", "environment_mismatch"}
)


def _tests_skipped(row) -> bool:
    """A command whose test runner reports skipped or xfailed tests did not run its proof."""
    if row.get("type") == "command":
        source = row
    elif row.get("type") == "deliberate_break":
        # the break's green half runs the same named test on the merge; a skip there proves nothing
        proof = _deliberate_break_proof(row)
        source = (proof or {}).get("green") or {}
    else:
        return False
    output = "\n".join(str(source.get(key) or "") for key in ("stdout_tail", "stderr_tail"))
    return bool(SKIPPED_TESTS.search(output))


def _break_not_applicable(row) -> bool:
    """A deliberate break that had nothing to break: the change edits no source file.

    `local_verify` answers NOT_APPLICABLE there and `runtime_ac` maps it to a non-blocking PASS (owner
    decision 2026-12-12). It is no proof either, so it is passed over, never counted as one."""
    if row.get("type") != "deliberate_break" or row.get("status") != "PASS":
        return False
    proof = _deliberate_break_proof(row)
    return (
        proof is not None
        and proof["verdict"] == "NOT_APPLICABLE"
        and not proof["error"]
        and proof["green"]["returncode"] in (None, 0)
    )


def _only_not_applicable(executable) -> bool:
    """Nothing but breaks that had nothing to break: no check of the run proved anything."""
    return all(_break_not_applicable(r) for r in executable)


def executable_checks_passed(run) -> bool:
    """Every executable check of a verification run PASSED and ran its proof: the one PASS rule of
    the post-merge recheck and the pre-merge check.

    Manual criteria cannot be supplied to a machine run, so the gate's own verdict reads
    NEEDS_REVIEW for every spec that mixes named tests with manual items (three rechecks of
    2026-10-16; eleven pre-merge checks of 2026-12-13). A gate verdict other than PASS or that
    manual NEEDS_REVIEW keeps a run from PASS, and so does a test the runner reports skipped or
    xfailed, a failed or hollow deliberate break, or no executable check at all. A check whose
    status reads PASS can still be one of the last three, so the gate's per-check statuses alone
    do not decide it. A break that does not apply (`_break_not_applicable`) neither blocks nor
    proves: another executable check has to pass.
    """
    if not isinstance(run, dict):
        return False
    executable = [
        r
        for r in run.get("check_results") or []
        if isinstance(r, dict) and r.get("type") != "manual"
    ]
    return bool(
        executable
        and not _only_not_applicable(executable)
        and all(
            r.get("status") == "PASS"
            and (
                r.get("type") != "deliberate_break"
                or _break_not_applicable(r)
                or (
                    (proof := _deliberate_break_proof(r)) is not None
                    and proof["verdict"] == "PASS"
                    and not proof["error"]
                    and proof["green"]["returncode"] in (None, 0)
                )
            )
            for r in executable
        )
        and (run.get("gate") or {}).get("verdict") in {"PASS", "NEEDS_REVIEW"}
        and not any(_tests_skipped(r) for r in executable)
    )


UNPROVEN_SKIPPED = "skipped tests"
UNPROVEN_BREAK_GREEN_FAILED = "deliberate break: its unchanged run failed"
UNPROVEN_BREAK_HOLLOW = "deliberate break: the break changed nothing"
UNPROVEN_BREAK_UNRECORDED = "deliberate break: its proof was not recorded"


def unproven_checks(run) -> list[dict]:
    """Each executable check that keeps `executable_checks_passed` from PASS, with its cause.

    The same conditions as that rule, check by check, so a no-verdict record can name what supplied
    no proof instead of a fixed sentence (2026-12-13: Orchestrator#1817 and Travel-Plan-Permission
    #1826 each needed a sandboxed rerun to find out). Causes: `status <S>`, a deliberate break whose
    proof was not recorded, whose unchanged run failed (FAIL_BROKEN, or its green half exited
    non-zero), that changed nothing (FAIL_HOLLOW*), or other proof verdict/error; and skipped or
    xfailed tests in the command, or in the break's unchanged run. Identifiers and causes only."""
    if not isinstance(run, dict):
        return []
    found: list[dict] = []
    executable = [
        r
        for r in run.get("check_results") or []
        if isinstance(r, dict) and r.get("type") != "manual"
    ]
    nothing_proved = _only_not_applicable(executable)
    for r in executable:
        causes: list[str] = []
        if r.get("status") != "PASS":
            causes.append(f"status {r.get('status')}")
        if r.get("type") == "deliberate_break":
            proof = _deliberate_break_proof(r)
            if proof is None:
                causes.append(UNPROVEN_BREAK_UNRECORDED)
            else:
                verdict = str(proof.get("verdict") or "")
                green_rc = (proof.get("green") or {}).get("returncode")
                if verdict == "FAIL_BROKEN" or green_rc not in (None, 0):
                    causes.append(UNPROVEN_BREAK_GREEN_FAILED)
                elif verdict.startswith("FAIL_HOLLOW"):
                    causes.append(UNPROVEN_BREAK_HOLLOW)
                elif verdict != "PASS" and (nothing_proved or not _break_not_applicable(r)):
                    causes.append(f"deliberate break: verdict {verdict or 'none'}")
                if proof.get("error"):
                    causes.append(f"deliberate break: error {str(proof['error'])[:80]}")
        if _tests_skipped(r):
            causes.append(UNPROVEN_SKIPPED)
        if causes:
            found.append({"id": str(r.get("id")), "cause": "; ".join(causes)})
    return found


def _unproven_text(unproven) -> str:
    return "; ".join(f"{u.get('id')} ({u.get('cause')})" for u in unproven or [])


def post_merge_commands_allowed(env: Mapping[str, Any]) -> bool:
    """Command checks are ON by default in the post-merge recheck; `=0` is its own kill switch.

    The recheck exists to run the issue's NAMED TEST on the merged tip, in a disposable exact-head
    checkout, through `shlex.split` with no shell. The keepalive ingest's shadow execution keeps its
    separate `ORCH_RUNTIME_AC_ALLOW_COMMANDS` opt-in because it runs on open PRs the fleet is still
    writing. Measured 2026-10-16: the first three rechecks were UNRUNNABLE because the sweep's
    environment never set the ingest's flag — the mechanism's drain was a switch its own run never
    set, so every command check was SKIP and the verdict could never be PASS or FAIL.
    """
    return str(env.get(POST_MERGE_COMMANDS_FLAG, "1")).strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


# A closer PR is armed for this gate when Gate finds a deliberate-break marker in it
# (pr-00-gate.yml "Apply runtime acceptance-criteria label"). The question it must answer is
# whether the PR's own executable proof holds on the code that will merge: its named commands
# pass and its deliberate break fails against the pre-change code and passes once restored.
# Until 2026-11-12 the gate ran the spec outside any checkout (the break failed "not a git
# repository") and required a 100% pass ratio over manual items it can never grade, so a
# labelled PR could not pass (stranske/Orchestrator#1356: 1 of 12, FAIL). Manual criteria are
# graded by the closer's judge; a manual-only spec is reported, never a block.
#
# The checks run state-free, exactly as CI runs the suite (ORCH_STATE_DIR and ORCH_LOCAL_RUNTIME
# pointed at empty directories; .github/workflows/ci.yml explains why both knobs). Run against
# this machine's live ledger, a test that CI passes failed on every commit, main included
# (stranske/Orchestrator#1354, 2026-11-12: test_new_capabilities_carry_all_required_parts). Run
# state-free, such a test skips exactly as it does in CI, so a skip here is a CI-documented
# machine-state skip: its proof cannot be shown before merge. Owner decision 2026-11-15: that is
# reported as UNVERIFIABLE_BEFORE_MERGE for the closer's judge, never a block. Real failures, and
# hollow breaks whose tests did run, still block.
NON_BLOCKING_VERDICTS = frozenset({"PASS", "MANUAL_ONLY", "UNVERIFIABLE_BEFORE_MERGE"})


@contextlib.contextmanager
def _state_free_environment():
    """CI's state-free run for the checks: empty state dirs, skip reasons in the transcript."""
    keys = ("ORCH_STATE_DIR", "ORCH_LOCAL_RUNTIME", "PYTEST_ADDOPTS")
    saved = {key: os.environ.get(key) for key in keys}
    with tempfile.TemporaryDirectory(prefix="runtime-ac-state-free-") as root:
        os.environ["ORCH_STATE_DIR"] = str(Path(root) / "state")
        os.environ["ORCH_LOCAL_RUNTIME"] = str(Path(root) / "runtime")
        # `-rfEs`, never a bare `-rs`: `-r` REPLACES pytest's default `-rfE`, so `-rs` alone drops
        # the "FAILED <node>" summary lines FAILED_NODE reads (verify.py learned this first). Under
        # `-rs` every check here named no failing node (failing_nodes None), and a PR's tests that
        # assert those nodes failed here while CI passed them: break_premerge recorded FAIL_BROKEN
        # on stranske/Orchestrator#1853 twice (2026-12-15), 2 failed / 105 passed under `-rs`,
        # 107 passed under `-rfEs`.
        os.environ["PYTEST_ADDOPTS"] = " ".join(filter(None, [saved["PYTEST_ADDOPTS"], "-rfEs"]))
        try:
            yield
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def _skipped_rows(transcript: str | None) -> list[dict]:
    """Executable check rows whose test run (a break's green half included) reported skips."""
    try:
        rows = json.loads(transcript or "{}").get("check_results") or []
    except (TypeError, ValueError):
        return []
    skipped = []
    for row in rows:
        if row.get("type") == "command":
            source = row
        elif row.get("type") == "deliberate_break":
            source = (_deliberate_break_proof(row) or {}).get("green") or {}
        else:
            continue
        text = "\n".join(str(source.get(key) or "") for key in ("stdout_tail", "stderr_tail"))
        if SKIPPED_TESTS.search(text):
            skipped.append(
                {
                    "check_id": row.get("check_id"),
                    "type": row.get("type"),
                    "skips": [ln for ln in text.splitlines() if ln.startswith("SKIPPED")][:10],
                }
            )
    return skipped


def _merge_base(worktree: str | Path) -> str:
    for ref in ("origin/main", "origin/HEAD"):
        out = subprocess.run(
            ["git", "-C", str(worktree), "merge-base", ref, "HEAD"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if out.returncode == 0 and re.fullmatch(r"[0-9a-f]{40}", out.stdout.strip()):
            return out.stdout.strip()
    raise RuntimeError("cannot resolve the merge base of the PR head with origin/main")


def _exact_head_gate(
    spec: dict,
    target: str,
    head: str,
    *,
    allow_command_checks: bool,
    worktree_fn=None,
    recheck_fn=None,
) -> dict:
    """Run `spec` in a disposable checkout of exactly `head`, grade only executable checks."""
    if worktree_fn is None:
        import provision

        worktree_fn = provision.temporary_exact_head_worktree
    recheck_fn = recheck_fn or recheck_merged
    with worktree_fn(target, head) as worktree:
        actual = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if actual.returncode or actual.stdout.strip() != head:
            raise RuntimeError("runtime-AC checkout does not match the PR head")
        base = _merge_base(worktree)
        with _state_free_environment():
            checked = recheck_fn(
                spec, worktree, allow_command_checks=allow_command_checks, base_ref=base
            )
    try:
        gate = dict(json.loads(checked.get("transcript") or "{}").get("gate") or {})
    except (TypeError, ValueError):
        gate = {}
    result = str(checked.get("result") or "UNRUNNABLE").upper()
    reason = checked.get("reason")
    if result == "PASS":
        verdict = "PASS"
    elif result == "UNRUNNABLE" and reason == "manual_only":
        verdict = "MANUAL_ONLY"
    elif result == "FAIL":
        verdict = "FAIL"
    elif result == "UNRUNNABLE" and (skipped := _skipped_rows(checked.get("transcript"))):
        verdict = "UNVERIFIABLE_BEFORE_MERGE"
        gate["unverifiable_before_merge"] = skipped
    else:
        verdict = "UNRUNNABLE"
    gate.update(
        verdict=verdict,
        executable_result=result,
        executable_reason=reason,
        head=head,
        base_ref=base,
    )
    if verdict not in NON_BLOCKING_VERDICTS:
        gate.setdefault("blocking", [])
        gate["blocking"] = [
            {
                "status": result,
                "reason": f"executable checks {result.lower()}: {reason or 'failed'}",
            }
        ]
    return gate


def gate_status(
    item: dict,
    *,
    dry_run: bool,
    env: Mapping[str, Any] | None = None,
    spec_dir: str | Path | None = None,
    run_fn=None,
    latest_run_fn=None,
    record_fn=None,
    worktree_fn=None,
    recheck_fn=None,
) -> dict | None:
    """Return and persist runtime-AC gate truth for closer PRs.

    The gate remains a hard opt-in safety gate: a required active closer blocks
    on a missing spec, disabled execution, errors, or any verdict except PASS.
    """
    if item.get("lane") != "closer" or retired():
        return None
    resolved_env: Mapping[str, Any] = os.environ if env is None else env
    target = str(item.get("target") or "")
    if not target:
        return None
    path = spec_path(target, spec_dir=spec_dir, env=resolved_env)
    eligibility_info = eligibility(item, path)
    closer_run_id, closer_lookup_error = _latest_closer_run(target, latest_run_fn)
    if not eligibility_info["required"]:
        _record_gate_event(
            target=target,
            status="skipped",
            required_gate=False,
            dry_run=dry_run,
            eligibility_info=eligibility_info,
            path=path,
            blocks=False,
            closer_run_id=closer_run_id,
            terminal_reason="closer_not_runtime_ac_eligible",
        )
        return None

    base = {
        "target": target,
        "spec_path": str(path),
        "spec_hash": spec_sha256(path),
        "required": True,
        "eligibility_source": eligibility_info["source"],
        "eligibility_refs": eligibility_info["refs"],
        "closer_run_id": closer_run_id,
    }
    if closer_lookup_error:
        base["closer_run_lookup_error"] = closer_lookup_error
    capabilities.production_heartbeat(
        "runtime-ac-checks",
        "match",
        ref=target,
        metadata={
            "spec_path": str(path),
            "spec_hash": base["spec_hash"],
            "eligibility_source": eligibility_info["source"],
        },
    )
    if dry_run:
        if path.exists():
            result = {**base, "status": "planned", "blocks": False}
            result["gate_event"] = _record_gate_event(
                target=target,
                status="planned",
                required_gate=True,
                dry_run=True,
                eligibility_info=eligibility_info,
                path=path,
                blocks=False,
                closer_run_id=closer_run_id,
                terminal_reason="dry_run_plan_only",
            )
            return result
        result = {
            **base,
            "status": "missing_spec",
            "blocks": False,
            "detail": "runtime AC is required, but no verification spec exists yet",
        }
        result["gate_event"] = _record_gate_event(
            target=target,
            status="missing_spec",
            required_gate=True,
            dry_run=True,
            eligibility_info=eligibility_info,
            path=path,
            blocks=False,
            closer_run_id=closer_run_id,
            terminal_reason="required_spec_not_materialized",
        )
        return result

    if not path.exists():
        result = {
            **base,
            "status": "missing_spec",
            "blocks": True,
            "detail": "runtime AC is required before this closer can proceed",
        }
        result["gate_event"] = _record_gate_event(
            target=target,
            status="missing_spec",
            required_gate=True,
            dry_run=False,
            eligibility_info=eligibility_info,
            path=path,
            blocks=True,
            closer_run_id=closer_run_id,
            terminal_reason="required_spec_not_materialized",
        )
        return result
    if not env_flag(resolved_env, "ORCH_RUN_RUNTIME_AC"):
        result = {
            **base,
            "status": "required_but_not_run",
            "blocks": True,
            "detail": "set ORCH_RUN_RUNTIME_AC=1 to execute the runtime AC gate for required closer PRs",
        }
        result["gate_event"] = _record_gate_event(
            target=target,
            status="required",
            required_gate=True,
            dry_run=False,
            eligibility_info=eligibility_info,
            path=path,
            blocks=True,
            closer_run_id=closer_run_id,
            terminal_reason="runtime_ac_execution_disabled",
        )
        return result

    record_fn = record_fn or runtime_ac.record_gate_verdict
    try:
        spec = runtime_ac.parse_spec_json(path.read_text(encoding="utf-8"))
        declared_target = str((spec.get("verification") or {}).get("target") or "").strip()
        if declared_target and declared_target != target:
            raise ValueError(
                f"runtime AC spec target {declared_target!r} does not match closer target {target!r}"
            )
        capabilities.production_heartbeat(
            "runtime-ac-checks",
            "invocation",
            ref=target,
            metadata={"spec_path": str(path), "spec_hash": spec_sha256(path)},
        )
        head = str(item.get("head") or "")
        if run_fn is None and re.fullmatch(r"[0-9a-f]{40}", head):
            gate = _exact_head_gate(
                spec,
                target,
                head,
                allow_command_checks=env_flag(resolved_env, "ORCH_RUNTIME_AC_ALLOW_COMMANDS"),
                worktree_fn=worktree_fn,
                recheck_fn=recheck_fn,
            )
        else:
            run_fn = run_fn or runtime_ac.run_verification
            run = run_fn(
                spec,
                confirm_run=True,
                allow_command_checks=env_flag(resolved_env, "ORCH_RUNTIME_AC_ALLOW_COMMANDS"),
                timeout=env_int(resolved_env, "ORCH_RUNTIME_AC_TIMEOUT", 120),
            )
            gate = run["gate"]
        verdict = gate.get("verdict")
        result = {
            **base,
            "status": "executed",
            "blocks": verdict not in NON_BLOCKING_VERDICTS,
            "verdict": verdict,
            "verifier_verdict": gate.get("verifier_verdict"),
            "pass_ratio": gate.get("pass_ratio"),
            "result_count": gate.get("result_count"),
            "blocking": gate.get("blocking") or [],
            "needs_review": gate.get("needs_review") or [],
            "run_id": closer_run_id,
            "verifier_run_id": gate.get("verification_id"),
        }
        run_id = closer_run_id
        try:
            if run_id:
                result["feedback"] = record_fn(run_id, gate)
            else:
                result["feedback"] = {
                    "recorded": False,
                    "reason": "no remote run_id found for target",
                }
        except Exception as feedback_exc:
            result["feedback"] = {"recorded": False, "error": str(feedback_exc)}
        feedback_result = result.get("feedback")
        feedback_recorded = bool(run_id) and not (
            isinstance(feedback_result, dict) and feedback_result.get("recorded") is False
        )
        if verdict == "PASS" and feedback_recorded:
            capabilities.production_heartbeat(
                "runtime-ac-checks",
                "success",
                ref=run_id,
                metadata={"spec_path": str(path), "verdict": verdict},
            )
            capabilities.production_heartbeat(
                "runtime-ac-checks",
                "outcome",
                ref=run_id,
                metadata={"sink": "feedback.outcomes"},
            )
        result["gate_event"] = _record_gate_event(
            target=target,
            status="executed",
            required_gate=True,
            dry_run=False,
            eligibility_info=eligibility_info,
            path=path,
            blocks=verdict not in NON_BLOCKING_VERDICTS,
            closer_run_id=run_id,
            verifier_run_id=gate.get("verification_id"),
            verifier_verdict=verdict,
            terminal_reason=(
                None
                if verdict in NON_BLOCKING_VERDICTS
                else f"verifier_{str(verdict or 'unknown').lower()}"
            ),
        )
        return result
    except Exception as exc:
        result = {**base, "status": "failed", "blocks": True, "error": str(exc)}
        result["gate_event"] = _record_gate_event(
            target=target,
            status="error",
            required_gate=True,
            dry_run=False,
            eligibility_info=eligibility_info,
            path=path,
            blocks=True,
            closer_run_id=closer_run_id,
            terminal_reason="gate_execution_error",
        )
        return result


def materialize_range_spec(
    target: str,
    source: dict | str | Path,
    *,
    spec_dir: str | Path | None = None,
    producer_run_id: str | None = None,
) -> dict:
    """Validate and atomically install a range-lane spec at the gate's exact path.

    Target/repository attribution is fail-closed.  A Workflows spec can never be
    installed for a Pension target, even when the JSON itself is otherwise valid.
    Every terminal result is retained in the structured gate-event plane.
    """
    target = str(target or "").strip()
    path = spec_path(target, spec_dir=spec_dir)
    closer_run_id, lookup_error = _latest_closer_run(target)
    materialization_source = "inline"
    try:
        if not target or "#" not in target:
            raise ValueError("materialization target must be an exact owner/repo#number reference")
        if isinstance(source, dict):
            spec = json.loads(json.dumps(source))
        else:
            source_path = Path(source)
            materialization_source = str(source_path)
            spec = runtime_ac.parse_spec_json(source_path.read_text(encoding="utf-8"))

        verification = spec.get("verification") or {}
        declared_target = str(verification.get("target") or "").strip()
        declared_repo = str(verification.get("repo") or "").strip()
        target_repo = target.split("#", 1)[0]
        if declared_target != target:
            raise ValueError(
                f"spec_target_mismatch: expected {target!r}, found {declared_target or '<missing>'!r}"
            )
        if declared_repo and declared_repo != target_repo:
            raise ValueError(
                f"spec_repo_mismatch: expected {target_repo!r}, found {declared_repo!r}"
            )
        errors = runtime_ac.validate_spec(spec)
        if errors:
            raise ValueError("invalid_runtime_ac_spec: " + "; ".join(errors))

        encoded = json.dumps(spec, indent=2, sort_keys=True) + "\n"
        expected_hash = "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
                temporary_path = Path(handle.name)
            os.replace(temporary_path, path)
            temporary_path = None
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
        installed_hash = spec_sha256(path)
        if installed_hash != expected_hash:
            raise RuntimeError("installed_spec_hash_mismatch")

        eligibility_info = {"source": "spec", "refs": [str(path)]}
        event = _record_gate_event(
            target=target,
            status="materialized",
            required_gate=True,
            dry_run=False,
            eligibility_info=eligibility_info,
            path=path,
            blocks=False,
            closer_run_id=closer_run_id,
            terminal_reason=None,
            materialization_source=materialization_source,
            materialization_status="installed",
            materialization_run_id=producer_run_id,
        )
        return {
            "status": "materialized",
            "target": target,
            "spec_path": str(path),
            "spec_hash": installed_hash,
            "closer_run_id": closer_run_id,
            "closer_run_lookup_error": lookup_error,
            "producer_run_id": producer_run_id,
            "gate_event": event,
        }
    except Exception as exc:
        reason = str(exc)
        event = _record_gate_event(
            target=target or "invalid-target",
            status="materialization_failed",
            required_gate=True,
            dry_run=False,
            eligibility_info={"source": "none", "refs": []},
            path=path,
            blocks=True,
            closer_run_id=closer_run_id,
            terminal_reason=reason,
            materialization_source=materialization_source,
            materialization_status="not_installed",
            materialization_run_id=producer_run_id,
        )
        return {
            "status": "materialization_failed",
            "target": target,
            "spec_path": str(path),
            "terminal_reason": reason,
            "producer_run_id": producer_run_id,
            "gate_event": event,
        }


def _active_preflight(status: dict, env: Mapping[str, Any]) -> dict:
    if status.get("status") == "missing_spec":
        return {
            "status": "missing_spec",
            "blocks_active": True,
            "next_action": "create a runtime AC spec at the reported spec_path",
        }
    if status.get("status") == "planned" and not env_flag(env, "ORCH_RUN_RUNTIME_AC"):
        return {
            "status": "requires_env",
            "blocks_active": True,
            "next_action": "set ORCH_RUN_RUNTIME_AC=1 before active closer/merge execution",
        }
    if status.get("status") == "planned":
        return {
            "status": "ready_to_execute",
            "blocks_active": False,
            "next_action": "active execution would run the runtime AC spec",
        }
    return {
        "status": status.get("status") or "unknown",
        "blocks_active": bool(status.get("blocks")),
        "next_action": status.get("detail") or status.get("error") or "",
    }


def scan_items(
    items: list[dict],
    *,
    env: Mapping[str, Any] | None = None,
    spec_dir: str | Path | None = None,
) -> dict:
    """Read-only scan of backlog/closer items for runtime-AC gate coverage."""
    resolved_env: Mapping[str, Any] = os.environ if env is None else env
    required_rows: list[dict] = []
    status_counts: dict[str, int] = {}
    active_blockers = 0
    for item in items:
        status = gate_status(item, dry_run=True, env=resolved_env, spec_dir=spec_dir)
        if not status:
            continue
        preflight = _active_preflight(status, resolved_env)
        if preflight.get("blocks_active"):
            active_blockers += 1
        status_counts[status["status"]] = status_counts.get(status["status"], 0) + 1
        required_rows.append(
            {
                "target": item.get("target"),
                "task_type": item.get("task_type"),
                "lane": item.get("lane"),
                "labels": item.get("labels") or [],
                "status": status,
                "active_preflight": preflight,
            }
        )
    if not required_rows:
        recommendation = "No current backlog closer item requires runtime AC."
    elif active_blockers:
        recommendation = "Resolve missing specs or active-run environment before expecting runtime AC gates to fire."
    else:
        recommendation = (
            "Runtime AC-required backlog items are ready for active gate execution when selected."
        )
    return {
        "read_only": True,
        "items_checked": len(items),
        "required_count": len(required_rows),
        "status_counts": status_counts,
        "active_blocker_count": active_blockers,
        "env": {
            "ORCH_RUN_RUNTIME_AC": env_flag(resolved_env, "ORCH_RUN_RUNTIME_AC"),
            "ORCH_RUNTIME_AC_ALLOW_COMMANDS": env_flag(
                resolved_env, "ORCH_RUNTIME_AC_ALLOW_COMMANDS"
            ),
            "ORCH_RUNTIME_AC_TIMEOUT": env_int(resolved_env, "ORCH_RUNTIME_AC_TIMEOUT", 120),
        },
        "spec_dir": str(
            spec_dir or resolved_env.get("ORCH_RUNTIME_AC_SPEC_DIR", DEFAULT_RUNTIME_AC_SPEC_DIR)
        ),
        "required": required_rows,
        "recommendation": recommendation,
    }


def load_backlog_items(
    path: str | Path = DEFAULT_BACKLOG_JSON,
) -> tuple[list[dict], str | None]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [], str(exc)
    items = data.get("items") if isinstance(data, dict) else []
    return [item for item in items or [] if isinstance(item, dict)], None


def format_scan(summary: dict) -> str:
    lines = [
        "runtime_ac_gate scan: "
        f"required={summary['required_count']} checked={summary['items_checked']} "
        f"active_blockers={summary['active_blocker_count']}",
        f"source={summary.get('source', DEFAULT_BACKLOG_JSON)}",
        f"spec_dir={summary['spec_dir']}",
        f"recommendation: {summary['recommendation']}",
    ]
    if summary.get("load_error"):
        lines.append(f"load_error: {summary['load_error']}")
    for row in summary.get("required") or []:
        status = row["status"]
        preflight = row["active_preflight"]
        lines.append(
            f"  {row['target']}: status={status.get('status')} "
            f"active_preflight={preflight.get('status')} spec={status.get('spec_path')}"
        )
    return "\n".join(lines)


def _scan_cron_runtime_ac_gates(path: str | Path) -> tuple[dict, str | None]:
    """Extract archived runtime-AC gate events from the local orchestrator cron log."""
    log_path = Path(path)
    try:
        text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return {
            "path": str(log_path),
            "exists": False,
            "event_count": 0,
            "target_count": 0,
            "status_counts": {},
            "targets": [],
        }, str(exc)

    events: list[dict] = []
    for block in re.findall(r'"runtime_ac_gates"\s*:\s*\[(.*?)\]', text, re.DOTALL):
        for match in re.finditer(
            r'\{.*?"target"\s*:\s*"([^"]+)".*?'
            r'"spec_path"\s*:\s*"([^"]+)".*?'
            r'"status"\s*:\s*"([^"]+)".*?\}',
            block,
            re.DOTALL,
        ):
            target, spec, status = match.groups()
            events.append({"target": target, "spec_path": spec, "status": status})

    status_counts: dict[str, int] = {}
    targets: dict[str, dict] = {}
    for event in events:
        status = event["status"]
        status_counts[status] = status_counts.get(status, 0) + 1
        row = targets.setdefault(
            event["target"],
            {
                "target": event["target"],
                "event_count": 0,
                "statuses": {},
                "latest_status": status,
                "latest_spec_path": event["spec_path"],
            },
        )
        row["event_count"] += 1
        row["statuses"][status] = row["statuses"].get(status, 0) + 1
        row["latest_status"] = status
        row["latest_spec_path"] = event["spec_path"]

    return {
        "path": str(log_path),
        "exists": True,
        "event_count": len(events),
        "target_count": len(targets),
        "status_counts": status_counts,
        "targets": sorted(targets.values(), key=lambda row: row["target"]),
    }, None


def _scan_db_runtime_ac_rows(db_path: str | Path) -> tuple[dict, str | None]:
    """Summarize retained runtime-AC evidence from the feedback DB."""
    path = Path(db_path)
    if not path.exists():
        return {
            "path": str(path),
            "exists": False,
            "runtime_ac_runs": 0,
            "production_runs": 0,
            "production_outcomes": 0,
            "evaluation_runs": 0,
            "recent_production": [],
        }, f"{path} does not exist"
    try:
        c = sqlite3.connect(str(path))
        c.row_factory = sqlite3.Row
        rows = c.execute("""
            SELECT r.run_id, r.target, r.agent, r.mode, r.source, r.experiment_id,
                   o.verifier_verdict, o.adjudicated_verdict, o.merged,
                   o.durability, o.notes
            FROM runs r
            LEFT JOIN outcomes o ON o.run_id = r.run_id
            WHERE r.task_type = 'runtime_ac'
               OR o.verifier_verdict LIKE '%RUNTIME_AC%'
               OR o.notes LIKE '%runtime%AC%'
            ORDER BY r.ts DESC
            """).fetchall()
    except sqlite3.Error as exc:
        return {
            "path": str(path),
            "exists": True,
            "runtime_ac_runs": 0,
            "production_runs": 0,
            "production_outcomes": 0,
            "evaluation_runs": 0,
            "recent_production": [],
        }, str(exc)
    finally:
        try:
            c.close()
        except Exception:
            pass

    production: list[sqlite3.Row] = []
    evaluation = 0
    for row in rows:
        target = str(row["target"] or "")
        if " [exp " in target or str(row["run_id"] or "").startswith("backfill-"):
            evaluation += 1
        else:
            production.append(row)

    recent = []
    for row in production[:10]:
        recent.append(
            {
                "run_id": row["run_id"],
                "target": row["target"],
                "agent": row["agent"],
                "mode": row["mode"],
                "source": row["source"],
                "verifier_verdict": row["verifier_verdict"],
                "adjudicated_verdict": row["adjudicated_verdict"],
                "merged": bool(row["merged"]) if row["merged"] is not None else None,
                "durability": row["durability"],
                "notes": row["notes"],
            }
        )

    return {
        "path": str(path),
        "exists": True,
        "runtime_ac_runs": len(rows),
        "production_runs": len(production),
        "production_outcomes": sum(1 for row in production if row["adjudicated_verdict"]),
        "evaluation_runs": evaluation,
        "recent_production": recent,
    }, None


def scan_history(
    *,
    log_path: str | Path = DEFAULT_CRON_LOG,
    db_path: str | Path = feedback.DB_PATH,
) -> dict:
    """Read-only history scan for runtime-AC traffic that is not in current backlog."""
    cron, cron_error = _scan_cron_runtime_ac_gates(log_path)
    db, db_error = _scan_db_runtime_ac_rows(db_path)
    archived_gate_targets = int(cron.get("target_count") or 0)
    production_rows = int(db.get("production_runs") or 0)
    if archived_gate_targets or production_rows:
        recommendation = (
            "Archived runtime-AC traffic exists; use this history for evidence/backfill review "
            "instead of waiting only for current backlog closer labels."
        )
    else:
        recommendation = (
            "No archived runtime-AC traffic was found; wait for a spec/label-backed closer or "
            "create an explicit spec-backed exercise."
        )
    return {
        "read_only": True,
        "history_available": bool(archived_gate_targets or production_rows),
        "archived_gate_targets": archived_gate_targets,
        "archived_gate_events": int(cron.get("event_count") or 0),
        "db_production_rows": production_rows,
        "db_evaluation_rows": int(db.get("evaluation_runs") or 0),
        "cron": cron,
        "db": db,
        "errors": {
            "cron": cron_error,
            "db": db_error,
        },
        "recommendation": recommendation,
    }


def format_history(summary: dict) -> str:
    lines = [
        "runtime_ac_gate history: "
        f"history_available={summary['history_available']} "
        f"archived_gate_targets={summary['archived_gate_targets']} "
        f"db_production_rows={summary['db_production_rows']} "
        f"db_evaluation_rows={summary['db_evaluation_rows']}",
        f"cron_log={summary['cron']['path']}",
        f"feedback_db={summary['db']['path']}",
        f"recommendation: {summary['recommendation']}",
    ]
    for target in (summary.get("cron", {}).get("targets") or [])[:8]:
        lines.append(
            f"  archived {target['target']}: events={target['event_count']} "
            f"latest_status={target['latest_status']} spec={target['latest_spec_path']}"
        )
    for row in (summary.get("db", {}).get("recent_production") or [])[:8]:
        lines.append(
            f"  db {row['target']}: agent={row['agent']} "
            f"verdict={row.get('adjudicated_verdict') or row.get('verifier_verdict')} "
            f"durability={row.get('durability')}"
        )
    return "\n".join(lines)


def exercise_gate() -> dict:
    """Run a real, non-mutating runtime-AC gate over a temporary command spec.

    This is an operator smoke for the active gate path when no current closer item
    requires runtime AC. It executes a harmless Python command check, refuses to
    patch an outcome by returning no run id, records its structured gate event,
    and removes the temporary spec on exit.
    """
    with tempfile.TemporaryDirectory(prefix="runtime-ac-gate-exercise-") as tmp:
        target = "stranske/Workflows#303"
        item = {
            "target": target,
            "task_type": "runtime_ac",
            "lane": "closer",
            "labels": ["runtime-ac"],
            "title": "Runtime AC gate exercise",
        }
        path = spec_path(target, spec_dir=tmp)
        path.parent.mkdir(parents=True, exist_ok=True)
        command = f"{sys.executable} -c 'print(\"ok\")'"
        path.write_text(
            json.dumps(_command_spec(str(Path(__file__).resolve().parent), command)),
            encoding="utf-8",
        )
        gate = gate_status(
            item,
            dry_run=False,
            env={
                "ORCH_RUN_RUNTIME_AC": "1",
                "ORCH_RUNTIME_AC_ALLOW_COMMANDS": "1",
                "ORCH_RUNTIME_AC_TIMEOUT": "30",
            },
            spec_dir=tmp,
            latest_run_fn=lambda target, mode=None: None,
        )
        # Exercise item is a labeled closer lane; gate_status always returns a dict here.
        assert gate is not None
        passed = (
            gate.get("status") == "executed"
            and gate.get("verdict") == "PASS"
            and not gate.get("blocks")
        )
        return {
            "exercise": "runtime_ac_gate",
            "read_only_outcomes": True,
            "writes_structured_gate_event": True,
            "mutates_repos": False,
            "temporary_spec_removed": True,
            "target": target,
            "status": "pass" if passed else "fail",
            "gate": gate,
        }


def format_exercise(report: dict) -> str:
    gate = report.get("gate") or {}
    feedback_report = gate.get("feedback") or {}
    return "\n".join(
        [
            "runtime_ac_gate exercise: "
            f"status={report.get('status')} verdict={gate.get('verdict')} "
            f"blocks={gate.get('blocks')}",
            f"target={report.get('target')}",
            f"result_count={gate.get('result_count')} pass_ratio={gate.get('pass_ratio')}",
            "feedback: "
            f"recorded={feedback_report.get('recorded')} "
            f"reason={feedback_report.get('reason', '')}",
            "mutates_repos=false temporary_spec_removed=true",
        ]
    )


def _command_spec(worktree: str, command: str) -> dict:
    return {
        "verification": {
            "id": "gate-command-runtime-ac",
            "title": "Gate command runtime AC",
            "target": "stranske/Workflows#303",
            "goal": "Verify shared runtime AC gate command execution.",
            "risk_level": "low",
        },
        "runtime_context": {"worktree": worktree},
        "acceptance_criteria": [
            {
                "id": "AC1",
                "statement": "The check prints ok.",
                "evidence_required": ["command_output"],
                "checks": [
                    {
                        "id": "AC1-CMD",
                        "type": "command",
                        "name": "Print ok",
                        "command": command,
                        "expected": "contains",
                        "contains": "ok",
                    }
                ],
            }
        ],
        "verdict_policy": {
            "require_runtime_evidence": False,
            "require_deliberate_break_for_tests": False,
            "fail_on_missing_checks": True,
            "required_check_ids": ["AC1-CMD"],
            "min_pass_ratio": 1.0,
        },
    }


def _selftest() -> None:
    """The gate as it runs when restored: its retirement (2026-12-30) is lifted for the self-test only."""
    from unittest.mock import patch

    declared = {
        k: v for k, v in capabilities.DECLARED_RETIREMENTS.items() if k != "runtime-ac-checks"
    }
    with patch.dict(capabilities.DECLARED_RETIREMENTS, declared, clear=True):
        _selftest_body()


def _selftest_body() -> None:
    import sys
    import tempfile

    with tempfile.TemporaryDirectory(prefix="runtime-ac-gate-") as tmp:
        old_feedback_db = feedback.DB_PATH
        feedback.DB_PATH = Path(tmp) / "feedback" / "orchestrator.db"
        item_target = "stranske/Workflows#303"
        item = {
            "target": item_target,
            "task_type": "implement",
            "lane": "closer",
            "labels": ["runtime-ac"],
            "title": "Runtime-sensitive merge",
        }
        fixture_spec = runtime_ac._valid_spec()
        fixture_spec["verification"]["target"] = item_target
        fixture_spec["verification"]["repo"] = item_target.split("#", 1)[0]
        path = spec_path(item_target, spec_dir=tmp)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(fixture_spec), encoding="utf-8")
        missing_path = Path(tmp) / "missing.json"
        assert "/" not in target_slug("../owner/repo#5")
        assert spec_path("o/r#1", env={"ORCH_STATE_DIR": tmp}).parent == Path(tmp) / "runtime-ac"
        assert format_post_merge_summary({"error": "db unavailable"}) == (
            "runtime-AC post-merge: unmeasured (db unavailable)"
        )
        # recheck_merged's verdict rule, on stubbed runner output. Manual criteria make the gate
        # read NEEDS_REVIEW, which must not block a PASS when every executable check passed; a
        # non-PASS executable result under that same gate, or any other gate verdict, is
        # UNRUNNABLE (incomplete). Measured 2026-10-16: three green rechecks read UNRUNNABLE
        # because the rule demanded a gate PASS no mixed spec can produce.
        # The stubbed runner needs no dependency installation or network access.
        (Path(tmp) / ".venv").symlink_to(sys.prefix, target_is_directory=True)
        saved_run_verification = runtime_ac.run_verification

        def stub(payload):
            runtime_ac.run_verification = lambda spec, **kw: payload
            return recheck_merged(fixture_spec, tmp)

        try:
            manual = {"type": "manual", "status": "NEEDS_REVIEW"}
            green = {"type": "command", "status": "PASS", "returncode": 0}
            for gate_verdict in ("PASS", "NEEDS_REVIEW"):
                verdict = stub(
                    {"gate": {"verdict": gate_verdict}, "check_results": [green, manual]}
                )
                assert verdict["result"] == "PASS" and verdict["reason"] is None, verdict
            for status in ("SKIP", "ERROR"):
                verdict = stub(
                    {
                        "gate": {"verdict": "NEEDS_REVIEW"},
                        "check_results": [green, {"type": "command", "status": status}, manual],
                    }
                )
                assert verdict["result"] == "UNRUNNABLE", verdict
                assert verdict["reason"] == "incomplete", verdict
            verdict = stub({"gate": {"verdict": "FAIL"}, "check_results": [green]})
            assert (verdict["result"], verdict["reason"]) == ("UNRUNNABLE", "incomplete"), verdict
            verdict = stub({"gate": {"verdict": "NEEDS_REVIEW"}, "check_results": [manual]})
            assert (verdict["result"], verdict["reason"]) == ("UNRUNNABLE", "manual_only"), verdict
        finally:
            runtime_ac.run_verification = saved_run_verification
        assert required({"labels": ["Type: Runtime-AC"]}, missing_path) is True
        assert required({"labels": ["AC-CHECKS"]}, missing_path) is True
        with tempfile.TemporaryDirectory(prefix="runtime-ac-env-") as env_tmp:
            env_path = spec_path(item_target, env={"ORCH_RUNTIME_AC_SPEC_DIR": env_tmp})
            env_path.parent.mkdir(parents=True, exist_ok=True)
            env_path.write_text(json.dumps(fixture_spec), encoding="utf-8")
            env_planned = gate_status(item, dry_run=True, env={"ORCH_RUNTIME_AC_SPEC_DIR": env_tmp})
            assert env_planned is not None
            assert env_planned["spec_path"] == str(env_path), env_planned

        planned = gate_status(item, dry_run=True, spec_dir=tmp)
        assert planned is not None
        assert planned["status"] == "planned" and planned["blocks"] is False, planned
        assert (
            gate_status(
                {**item, "target": "stranske/Workflows#999", "labels": []},
                dry_run=False,
                spec_dir=tmp,
            )
            is None
        )
        assert gate_status({**item, "lane": "opener"}, dry_run=True, spec_dir=tmp) is None
        missing = gate_status(
            {**item, "target": "stranske/Workflows#304"},
            dry_run=False,
            env={"ORCH_RUN_RUNTIME_AC": "1"},
            spec_dir=tmp,
        )
        assert missing is not None
        assert missing["status"] == "missing_spec" and missing["blocks"] is True, missing
        disabled = gate_status(item, dry_run=False, env={}, spec_dir=tmp)
        assert disabled is not None
        assert disabled["status"] == "required_but_not_run" and disabled["blocks"] is True, disabled
        path.write_text("{not json", encoding="utf-8")
        malformed = gate_status(item, dry_run=False, env={"ORCH_RUN_RUNTIME_AC": "1"}, spec_dir=tmp)
        assert malformed is not None
        assert malformed["status"] == "failed" and malformed["blocks"] is True, malformed

        recorded = []
        path.write_text(json.dumps(fixture_spec), encoding="utf-8")

        def fake_pass(spec, **kwargs):
            assert kwargs["confirm_run"] is True, kwargs
            return {
                "gate": {
                    "verification_id": "fixture",
                    "verdict": "PASS",
                    "verifier_verdict": "PASS_RUNTIME_AC",
                    "pass_ratio": 1.0,
                    "result_count": 1,
                    "blocking": [],
                    "needs_review": [],
                }
            }

        def fake_fail(spec, **kwargs):
            return {
                "gate": {
                    "verification_id": "fixture",
                    "verdict": "FAIL",
                    "verifier_verdict": "FAIL_RUNTIME_AC",
                    "pass_ratio": 0.0,
                    "result_count": 1,
                    "blocking": [{"check_id": "AC1", "status": "FAIL"}],
                    "needs_review": [],
                }
            }

        def fake_needs_review(spec, **kwargs):
            return {
                "gate": {
                    "verification_id": "fixture-review",
                    "verdict": "NEEDS_REVIEW",
                    "verifier_verdict": "NEEDS_REVIEW_RUNTIME_AC",
                    "pass_ratio": 0.5,
                    "result_count": 1,
                    "blocking": [],
                    "needs_review": [{"check_id": "AC1", "status": "NEEDS_REVIEW"}],
                }
            }

        def fake_record(run_id, gate):
            recorded.append((run_id, gate["verdict"]))
            return {"recorded": True}

        passed = gate_status(
            item,
            dry_run=False,
            env={"ORCH_RUN_RUNTIME_AC": "1", "ORCH_RUNTIME_AC_TIMEOUT": "15"},
            spec_dir=tmp,
            run_fn=fake_pass,
            latest_run_fn=lambda target, mode=None: "remote-run-303",
            record_fn=fake_record,
        )
        assert passed is not None
        assert passed["status"] == "executed" and passed["blocks"] is False, passed
        assert passed["run_id"] == "remote-run-303" and recorded == [
            ("remote-run-303", "PASS")
        ], passed
        feedback_error = gate_status(
            item,
            dry_run=False,
            env={"ORCH_RUN_RUNTIME_AC": "1"},
            spec_dir=tmp,
            run_fn=fake_pass,
            latest_run_fn=lambda target, mode=None: (_ for _ in ()).throw(RuntimeError("db busy")),
        )
        assert feedback_error is not None
        assert (
            feedback_error["status"] == "executed" and feedback_error["blocks"] is False
        ), feedback_error
        assert feedback_error["feedback"]["recorded"] is False, feedback_error
        failed = gate_status(
            item,
            dry_run=False,
            env={"ORCH_RUN_RUNTIME_AC": "1"},
            spec_dir=tmp,
            run_fn=fake_fail,
            latest_run_fn=lambda target, mode=None: None,
        )
        assert failed is not None
        assert failed["status"] == "executed" and failed["blocks"] is True, failed
        assert failed["feedback"]["recorded"] is False, failed
        needs_review = gate_status(
            item,
            dry_run=False,
            env={"ORCH_RUN_RUNTIME_AC": "1"},
            spec_dir=tmp,
            run_fn=fake_needs_review,
            latest_run_fn=lambda target, mode=None: None,
        )
        assert needs_review is not None
        assert (
            needs_review["verdict"] == "NEEDS_REVIEW" and needs_review["blocks"] is True
        ), needs_review

        structured = feedback.runtime_ac_gate_events(limit=100)
        statuses = {row.get("gate_status") for row in structured}
        verdicts = {row.get("verifier_verdict") for row in structured}
        assert {
            "required",
            "planned",
            "missing_spec",
            "skipped",
            "error",
            "executed",
        } <= statuses, structured
        assert {"PASS", "NEEDS_REVIEW", "FAIL"} <= verdicts, structured
        assert all(row.get("spec_path_matches_target") is True for row in structured), structured

        materialized_target = "stranske/Pension-Data#703"
        materialized_spec = json.loads(json.dumps(fixture_spec))
        materialized_spec["verification"]["target"] = materialized_target
        materialized_spec["verification"]["repo"] = "stranske/Pension-Data"
        materialized = materialize_range_spec(
            materialized_target,
            materialized_spec,
            spec_dir=tmp,
            producer_run_id="range-run-703",
        )
        assert materialized["status"] == "materialized", materialized
        materialized_item = {
            "target": materialized_target,
            "task_type": "implement",
            "lane": "closer",
            "labels": [],
        }
        next_gate = gate_status(
            materialized_item,
            dry_run=False,
            env={"ORCH_RUN_RUNTIME_AC": "1"},
            spec_dir=tmp,
            run_fn=fake_pass,
            latest_run_fn=lambda target, mode=None: None,
        )
        assert next_gate is not None
        assert next_gate["spec_path"] == materialized["spec_path"], next_gate
        assert next_gate["spec_hash"] == materialized["spec_hash"], (next_gate, materialized)
        wrong_target = materialize_range_spec(
            "stranske/Pension-Data#704",
            fixture_spec,
            spec_dir=tmp,
        )
        assert wrong_target["status"] == "materialization_failed", wrong_target
        assert "spec_target_mismatch" in wrong_target["terminal_reason"], wrong_target
        assert not spec_path("stranske/Pension-Data#704", spec_dir=tmp).exists()

        command = f"{sys.executable} -c 'print(\"ok\")'"
        path.write_text(
            json.dumps(_command_spec(str(Path(__file__).resolve().parent), command)),
            encoding="utf-8",
        )
        integrated = gate_status(
            item,
            dry_run=False,
            env={"ORCH_RUN_RUNTIME_AC": "1", "ORCH_RUNTIME_AC_ALLOW_COMMANDS": "1"},
            spec_dir=tmp,
            latest_run_fn=lambda target, mode=None: None,
        )
        assert integrated is not None
        assert integrated["status"] == "executed" and integrated["verdict"] == "PASS", integrated
        assert integrated["blocks"] is False, integrated

        scan_item = {
            "target": item_target,
            "task_type": "implement",
            "lane": "closer",
            "labels": ["runtime-ac"],
        }
        ignored = {
            "target": "stranske/Workflows#305",
            "task_type": "implement",
            "lane": "opener",
            "labels": ["runtime-ac"],
        }
        scan = scan_items([scan_item, ignored], env={}, spec_dir=tmp)
        assert scan["required_count"] == 1 and scan["items_checked"] == 2, scan
        assert scan["status_counts"]["planned"] == 1, scan
        assert scan["required"][0]["active_preflight"]["status"] == "requires_env", scan
        scan_ready = scan_items([scan_item], env={"ORCH_RUN_RUNTIME_AC": "1"}, spec_dir=tmp)
        assert (
            scan_ready["required"][0]["active_preflight"]["status"] == "ready_to_execute"
        ), scan_ready
        missing_scan = scan_items(
            [{**scan_item, "target": "stranske/Workflows#306"}],
            env={"ORCH_RUN_RUNTIME_AC": "1"},
            spec_dir=tmp,
        )
        assert missing_scan["status_counts"]["missing_spec"] == 1, missing_scan
        assert missing_scan["active_blocker_count"] == 1, missing_scan
        malformed_backlog = Path(tmp) / "bad-backlog.json"
        malformed_backlog.write_text("{not json", encoding="utf-8")
        loaded_items, load_error = load_backlog_items(malformed_backlog)
        assert loaded_items == [] and load_error, (loaded_items, load_error)
        missing_items, missing_error = load_backlog_items(Path(tmp) / "missing.json")
        assert missing_items == [] and missing_error, (missing_items, missing_error)

        history_log = Path(tmp) / "cron.log"
        history_log.write_text(
            """
            {
              "runtime_ac_gates": [
                {
                  "target": "stranske/Workflows#2479",
                  "spec_path": "/tmp/stranske__Workflows__2479.json",
                  "status": "missing_spec",
                  "blocks": true
                }
              ]
            }
            {
              "runtime_ac_gates": []
            }
            """,
            encoding="utf-8",
        )
        history = scan_history(log_path=history_log, db_path=Path(tmp) / "missing.db")
        assert history["history_available"] is True, history
        assert history["archived_gate_targets"] == 1, history
        assert history["cron"]["targets"][0]["target"] == "stranske/Workflows#2479"
        assert "runtime_ac_gate history:" in format_history(history), history

        exercise = exercise_gate()
        assert exercise["status"] == "pass", exercise
        assert exercise["mutates_repos"] is False, exercise
        assert exercise["gate"]["feedback"]["recorded"] is False, exercise
        assert "runtime_ac_gate exercise:" in format_exercise(exercise), exercise

        feedback.DB_PATH = old_feedback_db

    print(
        "runtime_ac_gate.py selftest: OK (requirement detection, active gate, "
        "feedback patch, command integration, backlog scan, history scan)"
    )


# --------------------------------------------------------------------------- pre-merge check
#
# PRE-MERGE (owner decision 2026-12-12, restart option A "pre-merge"). The issue's named checks run
# at the head the closer is about to merge, BEFORE it merges: the daily shadow saw 6 of 191 merge
# heads in 21 days (the closer merges within ~15 min of green), so a hold that waited on it could
# never fire. The closer asks `premerge_status` on every merge attempt; the first ask for a
# (PR, head) of a population issue spawns one detached `--premerge-run`, and the closer defers that
# merge until a result exists or its own wait cap passes. Both arms wait for the same check; only a
# `confirmed` failure draws an arm (lane_hooks `closer:pre-merge`), and only the invoke arm holds.
#
# Latched-gate answers (the deferral is a gate on the merge):
#   1. What drains it: the run writing its result (state != running), or the run outliving
#      PREMERGE_RUN_TIMEOUT_S (state `lost`), or the closer's own wait cap; each ends the deferral.
#   2. Runs while closed: yes. The run is a detached process, never waiting on the closer or a merge.
#   3. Window: one record per (PR, head), measured and drained by the same record.
#   4. Drained output: `premerge_report` prints "confirmed merge-head failures F of H merge heads
#      checked" with the added delay; H = 0 is printed as such, never as "no demand".
# Kill switches: ORCH_RUN_RUNTIME_AC=0 or ORCH_RUNTIME_AC_PREMERGE=0 both answer `off` and the closer
# merges exactly as before.
PREMERGE_FLAG = "ORCH_RUNTIME_AC_PREMERGE"
PREMERGE_RUN_TIMEOUT_S = 1800
# How long the detached pre-merge run waits for a held Brain write lock before keeping its verdict
# without the event. The run is detached and already took minutes, so waiting costs no merge time.
# Since #1793 this is the total deadline of a retried write (in attempts of
# PREMERGE_BRAIN_ATTEMPT_S), not one busy wait: 8 of 19 runs on 2026-12-13 met a held lock.
PREMERGE_BRAIN_BUSY_S = 180.0
PREMERGE_BRAIN_ATTEMPT_S = 30.0
PREMERGE_FINAL = frozenset(
    {"pass", "confirmed", "failed_unconfirmed", "no_verdict", "lost", "not_applicable"}
)
PREMERGE_HOLD = "runtime-AC pre-merge hold"
_ISSUE_LINK = re.compile(
    r"\b(?:close[sd]?|fix(?:es|ed)?|resolve[sd]?)\s+"
    r"(?:(?P<ref_repo>[\w.-]+/[\w.-]+)?#(?P<ref_number>[1-9]\d*)"
    r"|https://github\.com/(?P<url_repo>[\w.-]+/[\w.-]+)/issues/(?P<url_number>[1-9]\d*))\b",
    re.I,
)


def premerge_dir(env: Mapping[str, Any] | None = None) -> Path:
    source_env: Mapping[str, Any] = os.environ if env is None else env
    root = Path(source_env.get("ORCH_STATE_DIR") or DEFAULT_RUNTIME_AC_SPEC_DIR.parent)
    return root / "runtime-ac" / "premerge"


def premerge_path(target: str, head: str, env: Mapping[str, Any] | None = None) -> Path:
    return premerge_dir(env) / f"{target_slug(target)}-{str(head)[:12]}.json"


def _read_record(path: Path) -> dict | None:
    try:
        got = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return got if isinstance(got, dict) else None


def _write_record(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


@contextlib.contextmanager
def _record_lock(path: Path):
    """Serialize every transition of one (PR, head) record: the first ask's claim, the PID it
    publishes, the run's final write, `lost`, and the release. Without it two simultaneous first
    asks both spawn, and a fast run's final result is overwritten by the PID write that follows it.
    Never held across a spawn, so a run (or a stub) may take it while its parent is still asking."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def premerge_spec_dir(target: str, head: str, env=None) -> Path:
    """Where one pre-merge run's own spec lives: per (PR, head), beside its record."""
    return premerge_dir(env) / "specs" / f"{target_slug(target)}-{str(head)[:12]}"


def premerge_applicable(issue: str, issue_body: str | None, target: str, env=None) -> bool:
    """The population: the issue names a check the shadow runner would execute (not manual, and
    admitted under the same flags). Cheap: parses the issue body, runs nothing."""
    if not isinstance(issue_body, str) or not issue_body.strip():
        return False
    resolved = os.environ if env is None else env
    allow = env_flag(resolved, "ORCH_RUNTIME_AC_ALLOW_COMMANDS")
    try:
        spec = runtime_ac.author_issue_spec(issue, issue_body, target=target)
    except Exception:  # noqa: BLE001 - an issue the author cannot parse names no executable check
        return False
    return any(
        check.get("type") != "manual"
        and runtime_ac.command_check_admitted(check, allow_command_checks=allow)
        for criterion in spec.get("acceptance_criteria", [])
        for check in criterion.get("checks", [])
    )


def _spawn_premerge(target: str, head: str, issue: str, env=None) -> int:
    log = premerge_dir(env) / "premerge-run.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with open(log, "a", encoding="utf-8") as out:
        proc = subprocess.Popen(  # noqa: S603 - fixed argv, this module
            [sys.executable, str(Path(__file__).resolve()), "--premerge-run", target, head, issue],
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            env=dict(os.environ if env is None else env),
        )
    return proc.pid


def premerge_status(
    target: str,
    head: str,
    *,
    issue: str,
    issue_body: str | None,
    env: Mapping[str, Any] | None = None,
    now: float | None = None,
    spawn=None,
) -> dict:
    """What the closer does with this merge: `off`, `not_applicable`, `running` (defer), or a final
    state of the check at this exact head. Never raises; an unreadable state answers `error`, which
    the closer treats like `off` (merge as before)."""
    resolved = os.environ if env is None else env
    now = time.time() if now is None else float(now)
    if retired():
        return {"state": "off"}
    if str(resolved.get("ORCH_RUN_RUNTIME_AC", "1")).strip() == "0":
        return {"state": "off"}
    if str(resolved.get(PREMERGE_FLAG, "1")).strip() == "0":
        return {"state": "off"}
    try:
        path = premerge_path(target, head, resolved)
        with _record_lock(path):
            found = _read_record(path)
            if found is None and path.exists():
                # Unreadable is not absent: never claim (and spawn) over a record we cannot read.
                return {"state": "error", "error": f"unreadable pre-merge record {path.name}"}
            if (
                found is not None
                and found.get("state") == "not_applicable"
                and issue_body
                and premerge_applicable(issue, issue_body, target, resolved)
            ):
                found = None  # the issue gained a named check at this head: check it now
            claimed = found is None
            if found is not None:
                record: dict = found
            else:
                if not premerge_applicable(issue, issue_body, target, resolved):
                    record = {"state": "not_applicable", "target": target, "head": head, "at": now}
                    if issue_body:  # an unavailable body decides nothing: do not persist it
                        _write_record(path, record)
                    return record
                record = {
                    "state": "running",
                    "target": target,
                    "head": head,
                    "issue": issue,
                    "started_at": now,
                }
                _write_record(path, record)
        if claimed:
            # Spawned outside the lock: the run may finish (and write its final record) before the
            # PID is published, so the PID goes only onto the record this ask claimed, still running.
            try:
                pid = (spawn or _spawn_premerge)(target, head, issue, resolved)
            except Exception as exc:  # noqa: BLE001 - release this ask's claim; never defer on it
                with _record_lock(path):
                    current = _read_record(path) or record
                    if current.get("state") == "running" and current.get("started_at") == now:
                        current.update(
                            state="lost", finished_at=now, error=f"spawn: {type(exc).__name__}"
                        )
                        _write_record(path, current)
                raise
            with _record_lock(path):
                record = _read_record(path) or record
                if record.get("state") == "running" and record.get("started_at") == now:
                    record["pid"] = pid
                    _write_record(path, record)
                    return record
        with _record_lock(path):
            record = _read_record(path) or record
            if record.get("state") == "running":
                started = record.get("started_at")
                age = now - (float(started) if started is not None else now)
                if age >= PREMERGE_RUN_TIMEOUT_S or (
                    record.get("pid") and not claims._pid_alive(record.get("pid")) and age > 60  # type: ignore[arg-type]
                ):
                    record.update(state="lost", finished_at=now)
                    _write_record(path, record)
                else:
                    return {**record, "waited_s": round(age)}
            if (
                record.get("state") in PREMERGE_FINAL
                and record.get("started_at") is not None
                and record.get("released_at") is None
            ):
                # The first time the closer reads a final state: the merge delay this check added.
                record["released_at"] = now
                _write_record(path, record)
            return record
    except Exception as exc:  # noqa: BLE001 - the check must never stop a merge
        return {"state": "error", "error": f"{type(exc).__name__}: {str(exc)[:160]}"}


def classify_premerge(observed: dict) -> dict:
    """A finished shadow observation at the merge head, as the closer reads it."""
    hf = observed.get("head_failure")
    state = head_failure_state(hf)
    if observed.get("status") != "executed":
        # Name why nothing ran (e.g. `shadow_environment_unavailable: RuntimeError: repository
        # environment setup failed`), never the bare status `planned`: the arrival reading tells an
        # environment the runner could not build from a check that ran (2026-12-13, Counter_Risk).
        why = [str(x) for x in (observed.get("reason"), observed.get("environment_error")) if x]
        return {
            "state": "no_verdict",
            "reason": ": ".join(why) or observed.get("status"),
            **_brain_note(observed),
        }
    if state == "confirmed":
        return {"state": "confirmed", "head_failure": hf, **_brain_note(observed)}
    if hf is not None:
        return {
            "state": "failed_unconfirmed",
            "head_failure_state": state,
            "head_failure": hf,
            **_brain_note(observed),
        }
    incomplete = observed.get("incomplete")
    unrunnable = [c for c in (incomplete or []) if c.get("type") != "manual"]
    if (
        observed.get("executable_passed") is False
        and not unrunnable
        and (
            observed.get("verdict") == "PASS"
            or (
                observed.get("verdict") == "NEEDS_REVIEW"
                and int(observed.get("executed_passed") or 0) > 0
            )
        )
    ):
        # The gate appears to pass, but a skipped or xfailed test or a hollow deliberate break
        # supplied no proof. Use the same proof rule as the post-merge recheck.
        named = _unproven_text(observed.get("unproven"))
        return {
            "state": "no_verdict",
            "reason": (
                "an executable check passed without its proof"
                + (f": {named}" if named else " (skipped test or hollow break)")
            )[:400],
            **({"unproven": observed["unproven"]} if observed.get("unproven") else {}),
            **_brain_note(observed),
        }
    if observed.get("verdict") == "PASS":
        return {"state": "pass", **_brain_note(observed)}
    if observed.get("verdict") == "NEEDS_REVIEW" and incomplete is not None:
        # The pre-merge question is "does a named executable check fail on this head?". A criterion
        # with only a manual check is never executed, so it cannot answer that either way: when
        # every executed check passed and only manual criteria are unjudged, the head passed. Any
        # executable check left unjudged (could not run, no result) may hide a failure, so the head
        # stays without a verdict and the record names that check. 2026-12-13: 11 of 19 no-verdict
        # records were all-pass heads with manual criteria only.
        if not unrunnable and int(observed.get("executed_passed") or 0) > 0:
            return {"state": "pass", "manual_unjudged": len(incomplete), **_brain_note(observed)}
        named = "; ".join(
            f"{c.get('id')} {c.get('status')}" + (f": {c['reason']}" if c.get("reason") else "")
            for c in unrunnable
        )
        reason = f"unjudged executable checks: {named}" if named else "no executable check passed"
        return {"state": "no_verdict", "reason": reason[:240], **_brain_note(observed)}
    named = _unproven_text(observed.get("unproven"))
    return {
        "state": "no_verdict",
        "reason": (f"verdict {observed.get('verdict')}" + (f": {named}" if named else ""))[:400],
        **({"unproven": observed["unproven"]} if observed.get("unproven") else {}),
        **_brain_note(observed),
    }


def _brain_note(observed: dict) -> dict:
    return (
        {"brain_event_error": observed["brain_event_error"]}
        if observed.get("brain_event_error")
        else {}
    )


def premerge_hold_text(record: dict) -> str | None:
    """The repair brief's block on the invoke arm: what failed, on which head, with its output."""
    hf = record.get("head_failure") or {}
    if record.get("state") != "confirmed" or not hf:
        return None
    nodes = list(hf.get("failing_nodes") or []) or list(hf.get("commands") or [])
    lines = [
        f"{PREMERGE_HOLD}: the issue's named acceptance checks FAIL on head "
        f"{str(record.get('head'))[:12]} (reproduced on a second run; CI does not run them, so a "
        "green CI did not test them). Make them pass by fixing the delivered code, not the tests:",
        *[f"- `{n}`" for n in nodes[:20]],
    ]
    summary = [str(x) for x in (hf.get("summary") or []) if str(x).strip()]
    if summary:
        lines += ["", "Failing output:", "```", *summary[:HEAD_FAILURE_SUMMARY_LINES], "```"]
    return "\n".join(lines)


def premerge_hold_reason(record: dict) -> str:
    """merge_refused's reason: a count only. Node names could contain words the closer reads as a
    time-only refusal ("expected", "pending")."""
    n = len((record.get("head_failure") or {}).get("failing_nodes") or []) or 1
    return f"{PREMERGE_HOLD}: {n} named acceptance check(s) fail on this head, reproduced, not run by CI"


def premerge_run(
    target: str, head: str, issue: str, *, env=None, gh=None, provision_mod=None
) -> dict:
    """The detached run: author the shadow spec if this PR has none, run it at the exact head in a
    disposable checkout, and write the record the closer reads. Records the Brain event as the
    shadow ingest does (run_id premerge:<head12>)."""
    resolved = dict(os.environ if env is None else env)
    if "ORCH_RUN_RUNTIME_AC" not in resolved:
        resolved["ORCH_RUN_RUNTIME_AC"] = "1"
    path = premerge_path(target, head, resolved)
    record = _read_record(path) or {"target": target, "head": head, "issue": issue}
    started = float(record["started_at"]) if record.get("started_at") is not None else time.time()
    run_id = f"premerge:{str(head)[:12]}"
    # The run's OWN spec, authored now from the issue the closer named: never the shared shadow spec,
    # which may predate an edit to the issue's checks, or name the issue the PR body links first.
    specs = premerge_spec_dir(target, head, resolved)
    skip_reason: str | None = None
    if retired():
        skip_reason = "runtime-ac-checks is retired"
    elif str(resolved.get("ORCH_RUN_RUNTIME_AC", "")).strip() == "0":
        skip_reason = "paused by ORCH_RUN_RUNTIME_AC=0"
    if skip_reason is not None:
        result = {"state": "no_verdict", "reason": skip_reason}
        finished = time.time()
        with _record_lock(path):
            current = _read_record(path)
            if current is not None and current.get("state") != "running":
                return current
            record = current or record
            record.update(
                result, finished_at=finished, seconds=round(finished - started), started_at=started
            )
            record.pop("pid", None)
            _write_record(path, record)
        return record
    try:
        repo, number = target.rsplit("#", 1)
        if not spec_path(target, spec_dir=specs, env=resolved).exists():
            fetch = gh or (
                lambda args: subprocess.run(
                    args, capture_output=True, text=True, timeout=120
                ).stdout
            )
            irepo, inum = issue.rsplit("#", 1)
            ibody = json.loads(fetch(["gh", "api", f"repos/{irepo}/issues/{inum}"]) or "{}").get(
                "body"
            )
            pr = {"number": int(number), "body": f"Closes {issue}", "headRefOid": head}
            authored = author_keepalive_spec(
                repo, pr, run_id, issue_fetch_fn=lambda _r, _n: ibody, spec_dir=specs, env=resolved
            )
            if authored.get("status") not in ("authored", "existing"):
                raise RuntimeError(f"spec not authored: {authored.get('error') or authored}")
        if provision_mod is None:
            import provision as provision_mod
        with provision_mod.temporary_exact_head_worktree(target, head) as checkout:
            observed = observe_shadow_spec(
                target,
                run_id,
                spec_dir=specs,
                env=resolved,
                worktree=checkout,
                head_sha=head,
                keep_verdict_on_brain_lock=True,
            )
        pending_brain = observed.pop("pending_brain_event", None)
        result = classify_premerge(observed)
    except Exception as exc:  # noqa: BLE001 - a failed run is a no-verdict record, never a hold
        pending_brain = None
        result = {"state": "no_verdict", "reason": f"{type(exc).__name__}: {str(exc)[:160]}"}
    finished = time.time()
    with _record_lock(path):
        current = _read_record(path)
        if current is not None and current.get("state") != "running":
            # Already final (`lost` after the timeout, and possibly released to the closer): a late
            # run never rewrites what the closer acted on.
            return current
        record = current or record
        record.update(
            result, finished_at=finished, seconds=round(finished - started), started_at=started
        )
        record.pop("pid", None)
        _write_record(path, record)
    if pending_brain is not None:
        try:
            record_gate_event_waiting(pending_brain, deadline_s=PREMERGE_BRAIN_BUSY_S)
        except sqlite3.OperationalError as exc:
            if not _sqlite_locked(exc):
                raise
            brain_event_error = f"OperationalError: {str(exc)[:120]}"
            with _record_lock(path):
                current = _read_record(path)
                if current is not None and current.get("state") != "running":
                    current["brain_event_error"] = brain_event_error
                    _write_record(path, current)
                    record = current
    return record


def _recorded_arms() -> dict[str, str]:
    """issue -> the arm the closer:pre-merge hook RECORDED for it (first assignment, intention to
    treat). Never recomputed from the hash: an issue the hook never reached has no arm."""
    import lane_hooks

    return {
        r["target"].lower(): r["arm"]
        for r in lane_hooks.arm_records(lane_hooks.CLOSER_PRE_MERGE_HOOK, "runtime-ac-checks")
    }


def _premerge_recheck(rec: dict, records: list[dict], post_merge: list[dict]) -> str | None:
    """How the merged change fared on the checks that failed at its head: `pass`, `fail`, or None
    when no recheck can be tied to THIS observation. A recheck is tied only when it is of the same
    PR, at the head this record checked (the row's own head when it carries one; otherwise this
    record is the last head the closer asked about for that PR before the recheck, since the closer
    merges only a head it asked about, pinned by --match-head-commit), and it judged the same
    checks (id and command hash) that failed here."""
    hf = rec.get("head_failure") or {}
    ids, hashes = hf.get("check_ids") or [], hf.get("command_hashes") or []
    if not ids or len(ids) != len(hashes) or not all(hashes):
        return None
    original = dict(zip(ids, hashes, strict=True))
    target = str(rec.get("target") or "").lower()
    head = str(rec.get("head") or "")
    started = float(rec.get("started_at") or 0)
    for row in sorted(post_merge, key=lambda r: int(r.get("created_ts") or 0)):
        ts = int(row.get("created_ts") or 0)
        if str(row.get("pr") or "").lower() != target or ts < started:
            continue
        row_head = row.get("head_sha") or row.get("merged_head")
        if row_head is not None:
            if str(row_head) != head:
                continue
        elif any(
            str(o.get("target") or "").lower() == target
            and str(o.get("head") or "") != head
            and started < float(o.get("started_at") or o.get("at") or 0) <= ts
            for o in records
        ):
            continue  # the closer asked about a later head before this merge: not this head
        evidence = row.get("check_evidence") or []
        if row.get("result") == "PASS" and _original_checks_passed(original, evidence):
            return "pass"
        failed = {
            (e.get("id"), e.get("command_hash"))
            for e in evidence
            if isinstance(e, dict) and e.get("status") == "FAIL"
        }
        # Upheld only when each original check failed again AS A DELIVERY FAILURE: the producer
        # names those in `failed_checks` (an assertion failure), so a check that merely errored or
        # failed collection on the recheck is not the same failure.
        delivery = {str(c.get("id")) for c in row.get("failed_checks") or [] if isinstance(c, dict)}
        if (
            row.get("result") == "FAIL"
            and original.items() <= failed
            and {str(i) for i in original} <= delivery
        ):
            return "fail"
    return None


def _lane_fleet() -> list[str]:
    """The lane fleet for the per-repo arrival lines (backlog.SUPPORTED_REPOS less Template, which
    the lanes never work on); empty when unreadable, so only repositories with records print."""
    try:
        import backlog

        return [r for r in backlog.SUPPORTED_REPOS if r.lower() != "stranske/template"]
    except Exception:  # noqa: BLE001 - a missing list only drops the 0-of-0 lines
        return []


def premerge_report(
    *, since: float = 0.0, env=None, post_merge: list[dict] | None = None, arms=None
) -> dict:
    """The arrival reading the closer:pre-merge arm waits on: confirmed merge-head failures out of
    merge heads checked, and the merge delay the check added.

    Also the pre-registered false-FAIL count: a confirmed head failure whose issue the hook RECORDED
    on the HOLD arm (merged as it was, no repair) and whose post-merge recheck of the same PR, at
    the same head, then PASSED the same checks. `upheld` counts those the recheck failed again on
    the same checks; `unclassified` counts hold-arm confirmations no recheck can yet be tied to. The
    invoke arm is not read here: its merged code is the repair, so a PASS there is the repair
    working."""
    counts = {s: 0 for s in sorted(PREMERGE_FINAL | {"running"})}
    delays: list[float] = []
    confirmed: list[dict] = []
    records: list[dict] = []
    failures = {"confirmed": 0, "unconfirmed": 0, "unknown": 0}
    manual_only_pass = 0
    event_unrecorded = 0
    by_repo: dict[str, dict[str, int]] = {}
    root = premerge_dir(env)
    for path in sorted(root.glob("*.json")) if root.is_dir() else []:
        rec = _read_record(path)
        if not rec:
            continue
        records.append(rec)
        if float(rec.get("started_at") or rec.get("at") or 0) < since:
            continue
        state = str(rec.get("state"))
        counts[state] = counts.get(state, 0) + 1
        repo = str(rec.get("target") or "?").split("#", 1)[0]
        row = by_repo.setdefault(
            repo, {"checked": 0, "confirmed": 0, "unconfirmed": 0, "unknown": 0}
        )
        if state == "pass" and rec.get("manual_unjudged"):
            manual_only_pass += 1
        if rec.get("brain_event_error"):
            event_unrecorded += 1
        if state in ("pass", "confirmed", "failed_unconfirmed"):
            row["checked"] += 1
            kind = premerge_failure_class(rec)
            if kind:
                row[kind] += 1
                failures[kind] += 1
        if state == "confirmed" and rec.get("issue"):
            confirmed.append(rec)
        if rec.get("released_at") is not None and rec.get("started_at") is not None:
            delays.append(float(rec["released_at"]) - float(rec["started_at"]))
    checked = sum(counts[s] for s in ("pass", "confirmed", "failed_unconfirmed"))
    delays.sort()
    false_fail = upheld = unclassified = 0
    confirmed_hold: list[dict] = []
    readable = True
    if confirmed:
        try:
            recorded = _recorded_arms() if arms is None else {k.lower(): v for k, v in arms.items()}
        except Exception:  # noqa: BLE001 - unreadable assignments leave the hold arm unknown
            recorded = None
        if recorded is None:
            readable = False
        else:
            confirmed_hold = [
                r for r in confirmed if recorded.get(str(r["issue"]).lower()) == "hold"
            ]
    if confirmed_hold:
        if post_merge is None:
            try:
                post_merge = _post_merge_rows(int(since), int(time.time()))
            except Exception:  # noqa: BLE001 - unreadable rechecks leave the count unknown
                post_merge = None
                readable = False
        for rec in confirmed_hold if post_merge is not None else []:
            got = _premerge_recheck(rec, records, post_merge or [])
            if got == "pass":
                false_fail += 1
            elif got == "fail":
                upheld += 1
            else:
                unclassified += 1

    def p90() -> float | None:
        return (
            round(delays[min(len(delays) - 1, int(0.9 * len(delays)))] / 60, 1) if delays else None
        )

    return {
        "confirmed": counts["confirmed"],
        "checked": checked,
        "counts": counts,
        "failures": failures,
        "manual_only_pass": manual_only_pass,
        "event_unrecorded": event_unrecorded,
        "by_repo": by_repo,
        "delay_median_min": round(statistics.median(delays) / 60, 1) if delays else None,
        "delay_p90_min": p90(),
        "released": len(delays),
        "confirmed_hold": len(confirmed_hold),
        "false_fail": false_fail if readable else None,
        "upheld": upheld if readable else None,
        "unclassified": unclassified if readable else None,
    }


def premerge_failure_class(rec: dict) -> str | None:
    """confirmed / unconfirmed / unknown for a final pre-merge record that FAILED; None for pass.
    A record's own state is authoritative for `confirmed` (the arm drew on it)."""
    state = rec.get("state")
    if state == "confirmed":
        return "confirmed"
    if state != "failed_unconfirmed":
        return None
    return "unknown" if ci_failure_class(rec.get("head_failure")) == "unknown" else "unconfirmed"


def format_premerge_by_repo(rep: dict, repos=()) -> list[str]:
    """One arrival line per repository: confirmed / unconfirmed / unknown merge-head failures of
    merge heads checked. `repos` adds a 0-of-0 line for a repository with no record yet."""
    by_repo = dict(rep.get("by_repo") or {})
    for repo in repos:
        by_repo.setdefault(repo, {"checked": 0, "confirmed": 0, "unconfirmed": 0, "unknown": 0})
    return [
        f"pre-merge {repo}: merge-head failures confirmed {r['confirmed']}, unconfirmed "
        f"{r['unconfirmed']}, CI collection unknown {r['unknown']} of {r['checked']} merge heads "
        "checked"
        for repo, r in sorted(by_repo.items(), key=lambda kv: kv[0].lower())
    ]


def format_premerge_report(rep: dict) -> str:
    c = rep["counts"]
    f = rep.get("failures") or {}
    checked_repos = sorted(
        (repo, r) for repo, r in (rep.get("by_repo") or {}).items() if r.get("checked")
    )
    repo_part = (
        "by repo (confirmed/unconfirmed/unknown of checked): "
        + ", ".join(
            f"{repo.split('/')[-1]} {r['confirmed']}/{r['unconfirmed']}/{r['unknown']} of "
            f"{r['checked']}"
            for repo, r in checked_repos
        )
        if checked_repos
        else "by repo: no merge head checked yet"
    )
    # A verdict kept while the Brain stayed locked past the run's deadline: counted where it was
    # reached, and named so a missing shadow event is never read as a missing check.
    unrecorded = (
        f"; verdict kept without its Brain event {rep['event_unrecorded']}"
        if rep.get("event_unrecorded")
        else ""
    )
    mp = rep.get("manual_only_pass") or 0
    manual = f" ({mp} with only manual criteria unjudged)" if mp else ""
    ff = "unreadable" if rep.get("false_fail", 0) is None else rep.get("false_fail", 0)
    up = "unreadable" if rep.get("upheld", 0) is None else rep.get("upheld", 0)
    un = "unreadable" if rep.get("unclassified", 0) is None else rep.get("unclassified", 0)
    delay = (
        f"added merge delay median {rep['delay_median_min']} min, p90 {rep['delay_p90_min']} min "
        f"over {rep['released']} released"
        if rep["released"]
        else "added merge delay not yet measured (0 released)"
    )
    return (
        f"pre-merge: confirmed merge-head failures {rep['confirmed']} of {rep['checked']} merge heads "
        f"checked (pass {c['pass']}{manual}, failed unconfirmed {f.get('unconfirmed', 0)}, failed with CI "
        f"collection unknown {f.get('unknown', 0)}; no verdict "
        f"{c['no_verdict']}, lost {c['lost']}, running {c['running']}; not applicable "
        f"{c['not_applicable']}{unrecorded}); {delay}; false FAILs {ff} (upheld {up}, unclassified {un}) of "
        f"{rep.get('confirmed_hold', 0)} confirmed on the hold arm; {repo_part}"
    )


def _finite_epoch(text: str) -> float:
    """`--since`: a finite, non-negative epoch second (nan would silently count every record)."""
    value = float(text)
    if not math.isfinite(value) or value < 0:
        raise argparse.ArgumentTypeError(f"not a finite epoch second: {text!r}")
    return value


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Runtime AC gate helpers.")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument(
        "--scan-backlog",
        nargs="?",
        const=str(DEFAULT_BACKLOG_JSON),
        help="read-only scan of backlog.json for runtime-AC-required closer items",
    )
    parser.add_argument(
        "--exercise",
        action="store_true",
        help="run a non-mutating active runtime-AC gate exercise with a temporary command spec",
    )
    parser.add_argument(
        "--scan-history",
        action="store_true",
        help="read-only scan of local archived runtime-AC gate and feedback evidence",
    )
    parser.add_argument(
        "--materialize-range-spec",
        type=Path,
        help="validate and atomically install a range-lane runtime-AC JSON artifact",
    )
    parser.add_argument(
        "--target",
        help="exact owner/repo#number target required with --materialize-range-spec",
    )
    parser.add_argument(
        "--producer-run-id",
        help="optional range-lane producer run id retained with materialization output",
    )
    parser.add_argument(
        "--cron-log",
        type=Path,
        default=DEFAULT_CRON_LOG,
        help="cron log to scan with --scan-history",
    )
    parser.add_argument(
        "--feedback-db",
        type=Path,
        default=feedback.DB_PATH,
        help="feedback DB to scan with --scan-history",
    )
    parser.add_argument("--spec-dir", type=Path)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument(
        "--premerge-run",
        nargs=3,
        metavar=("TARGET", "HEAD", "ISSUE"),
        help="(spawned by premerge_status) run the issue's checks at this exact PR head",
    )
    parser.add_argument(
        "--premerge-report",
        action="store_true",
        help="confirmed merge-head failures of merge heads checked, and the merge delay added",
    )
    parser.add_argument(
        "--since",
        type=_finite_epoch,
        default=0.0,
        help="with --premerge-report: only checks started at or after this epoch second",
    )
    args = parser.parse_args(argv)
    if args.premerge_run:
        rec = premerge_run(*args.premerge_run)
        print(json.dumps({k: rec.get(k) for k in ("target", "head", "state", "seconds")}))
        return 0
    if args.premerge_report:
        rep = premerge_report(since=args.since)
        if args.as_json:
            print(json.dumps(rep, indent=2))
        else:
            print(format_premerge_report(rep))
            print("\n".join(format_premerge_by_repo(rep, repos=_lane_fleet())))
        return 0

    if args.selftest:
        _selftest()
        return 0
    if args.materialize_range_spec:
        if not args.target:
            parser.error("--materialize-range-spec requires --target")
        report = materialize_range_spec(
            args.target,
            args.materialize_range_spec,
            spec_dir=args.spec_dir,
            producer_run_id=args.producer_run_id,
        )
        print(json.dumps(report, indent=2) if args.as_json else json.dumps(report, indent=2))
        return 0 if report.get("status") == "materialized" else 1
    if args.exercise:
        report = exercise_gate()
        print(json.dumps(report, indent=2) if args.as_json else format_exercise(report))
        return 0 if report.get("status") == "pass" else 1
    if args.scan_history:
        summary = scan_history(log_path=args.cron_log, db_path=args.feedback_db)
        print(json.dumps(summary, indent=2) if args.as_json else format_history(summary))
        return 0
    if args.scan_backlog:
        items, load_error = load_backlog_items(args.scan_backlog)
        summary = scan_items(items, spec_dir=args.spec_dir)
        summary["source"] = str(args.scan_backlog)
        if load_error:
            summary["load_error"] = load_error
            summary["recommendation"] = (
                "Backlog could not be loaded; refresh the handoff backlog snapshot before expecting gates to fire."
            )
        print(json.dumps(summary, indent=2) if args.as_json else format_scan(summary))
        return 0
    parser.print_usage()
    return 2


if __name__ == "__main__":
    import sys

    raise SystemExit(main(sys.argv[1:]))
