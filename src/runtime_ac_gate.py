#!/usr/bin/env python3
"""Shared runtime-AC gate enforcement for closer PR paths.

This module owns the common requirement detection and active gate execution used
by both autonomous ticks and terminal merge guards. Specs live on local disk by
default so the Dropbox code checkout never holds runtime state.
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import copy
import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path, PurePosixPath
from typing import Any

import capabilities
import feedback
import runtime_ac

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


def required(item: dict, path: Path) -> bool:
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
        "false_fail_count": sum(row["false_fail_audit"] is True for row in audited),
        "audit_sample": sorted({row["target"] for row in audited}),
        "execution_unmeasured": len(targets - executed),
        "execution_unmeasured_reasons": {
            reason: len(prs) for reason, prs in sorted(unmeasured_reasons.items())
        },
    }


def observe_shadow_spec(
    target: str,
    run_id: str,
    *,
    spec_dir=None,
    env=None,
    worktree=None,
    head_sha=None,
    unavailable_reason: str | None = None,
) -> dict:
    """Shadow execution needs the existing opt-in and an exact PR checkout.

    An ingest's mirror checkout is never a substitute for the delivered PR.
    No outcome is patched, and no result feeds merge guard.
    """
    resolved = os.environ if env is None else env
    path = spec_path(target, spec_dir=spec_dir, env=resolved)
    if not path.exists():
        return {"status": "missing_spec", "blocks": False}
    spec = runtime_ac.parse_spec_json(path.read_text(encoding="utf-8"))
    if spec.get("verification", {}).get("shadow_only") is not True:
        return {"status": "operator_spec", "blocks": False}
    status, reason, verdict, audit = "planned", "shadow_execution_disabled", None, None
    evidence = []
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
                spec.setdefault("runtime_context", {})["worktree"] = str(worktree)
                run = runtime_ac.run_verification(
                    spec,
                    confirm_run=True,
                    allow_command_checks=env_flag(resolved, "ORCH_RUNTIME_AC_ALLOW_COMMANDS"),
                )
                verdict = run["gate"]["verdict"]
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
                    audit = any(row["status"] == "FAIL" for row in passed)
                # Only identifiers/counts travel to the canonical event, never raw stdout.
                evidence = [
                    {
                        "command": row.get("command"),
                        "status": row.get("status"),
                        "returncode": row.get("returncode"),
                        "passing_named_test": row in passed,
                    }
                    for row in results
                ]
    event = feedback.record_runtime_ac_gate_event(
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
    )
    return {"status": status, "blocks": False, "gate_event": event}


# The extras CI installs (Workflows reusable-10-ci-python.yml installs `-e .[app,dev]`); test/tests kept
# for repositories that name their test extra that way.
CI_INSTALLED_EXTRAS = frozenset({"app", "dev", "test", "tests"})
SETUP_TIMEOUT_S = 120
SETUP_TIMEOUT_LOCK_S = 900
# CI installs with `uv pip install`; pip cannot resolve some universal uv locks on this machine
# (2026-11-17, Inv-Man-Intake requirements.lock: ResolutionImpossible on stranske-pdf-extract, while
# `uv pip install -r requirements.lock` succeeds and the acceptance tests pass, 93/93).
UV_SEARCH_DIRS = (
    "/opt/homebrew/bin",
    str(Path.home() / ".local/bin"),
    str(Path.home() / ".cargo/bin"),
    "/opt/anaconda3/bin",
)


def _uv() -> str | None:
    """The uv binary CI's installer corresponds to: PATH first, then the usual install locations."""
    return shutil.which("uv") or shutil.which("uv", path=os.pathsep.join(UV_SEARCH_DIRS))


def _worktree_interpreter(worktree: str | Path) -> str:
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
    requirements = ["pytest"]
    # Install what the repository's CI installs (Workflows reusable-10-ci-python.yml: `-r requirements.lock`
    # when present, then `-e .[app,dev]`), so a check fails only where CI would. 2026-11-17,
    # Inv-Man-Intake#1083: this setup skipped requirements.lock (compiled with the extraction-doc-lineage
    # extra), 69 of 93 acceptance tests failed on a missing optional package, and the post-merge check
    # reopened an issue whose merge commit CI had passed with 1324 tests.
    lock = (root / "requirements.lock").is_file()
    if lock:
        requirements.extend(["-r", str(root / "requirements.lock")])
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
        for command in ([sys.executable, "-m", "venv", str(environment)], install):
            completed = subprocess.run(
                command,
                cwd=str(root),
                env=setup_env,
                capture_output=True,
                text=True,
                # A full CI lock (e.g. docling, torch) takes minutes to install; a timeout here is an
                # unrunnable check (setup failed), never a delivery FAIL.
                timeout=SETUP_TIMEOUT_LOCK_S if lock else SETUP_TIMEOUT_S,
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


_PYTEST_NODE_PATTERN = r"(?P<node>[^\s:\[\]]+\.py::[^\s\[\]]+(?:\[[^\]\n]*\])?)"
_SUMMARY_FAILED_NODE_RE = re.compile(
    rf"^FAILED\s+{_PYTEST_NODE_PATTERN}(?:\s+-\s+.*|\s*)$",
    re.M,
)
_VERBOSE_FAILED_NODE_RE = re.compile(
    rf"^{_PYTEST_NODE_PATTERN}\s+FAILED(?:\s+\[\s*\d+%\])?\s*$",
    re.M,
)
_CI_EXCLUDED_MARKERS = frozenset(
    {"quarantine", "slow", "skip", "skipif", "xfail", "skipIf", "skipUnless"}
)
_DEFAULT_NORECURSEDIRS = frozenset(
    {".git", ".tox", ".venv", "venv", "dist", "build", "rail_exercises", "fixtures"}
)


def _row_failing_node_ids(row: Mapping[str, Any]) -> list[str]:
    """Extract complete failing pytest node ids from a failed command or deliberate-break row."""
    if row.get("status") != "FAIL":
        return []
    candidate: Mapping[str, Any] = row
    if row.get("type") == "deliberate_break":
        proof = _deliberate_break_proof(row)
        if (
            not isinstance(proof, dict)
            or proof.get("verdict") != "FAIL_BROKEN"
            or proof.get("error")
        ):
            return []
        green = proof.get("green")
        if not isinstance(green, Mapping):
            return []
        candidate = green
    if candidate.get("returncode") != 1:
        return []
    output = "\n".join(str(candidate.get(key) or "") for key in ("stdout_tail", "stderr_tail"))
    failed_matches = list(re.finditer(r"\b([1-9]\d*) failed\b", output))
    if not failed_matches:
        return []
    last_match = failed_matches[-1]
    line_start = output.rfind("\n", 0, last_match.start()) + 1
    line_end = output.find("\n", last_match.end())
    summary_line = output[line_start:] if line_end == -1 else output[line_start:line_end]
    if re.search(r"\b[1-9]\d* errors?\b", summary_line):
        return []
    expected_failed = int(last_match.group(1))
    if "short test summary info" in output:
        summary_section = output.rsplit("short test summary info", 1)[1]
        nodes = list(
            dict.fromkeys(
                m.group("node") for m in _SUMMARY_FAILED_NODE_RE.finditer(summary_section)
            )
        )
    else:
        nodes = list(
            dict.fromkeys(m.group("node") for m in _SUMMARY_FAILED_NODE_RE.finditer(output))
        )
        if not nodes:
            nodes = list(
                dict.fromkeys(m.group("node") for m in _VERBOSE_FAILED_NODE_RE.finditer(output))
            )
    if len(nodes) != expected_failed:
        return []
    return nodes


def _marker_leaf_names(expr: ast.AST) -> set[str]:
    if isinstance(expr, ast.Call):
        return _marker_leaf_names(expr.func)
    if isinstance(expr, ast.Attribute):
        return {expr.attr}
    if isinstance(expr, ast.Name):
        return {expr.id}
    if isinstance(expr, (ast.List, ast.Tuple, ast.Set)):
        out: set[str] = set()
        for item in expr.elts:
            out |= _marker_leaf_names(item)
        return out
    return set()


def _has_ci_excluded_marker(
    exprs: Sequence[ast.AST],
    *,
    excluded_markers: Collection[str] = _CI_EXCLUDED_MARKERS,
) -> bool:
    for expr in exprs:
        for name in _marker_leaf_names(expr):
            if name in excluded_markers or name.startswith("skip_"):
                return True
    return False


_PYTEST_VALUE_FLAGS = frozenset(
    {
        "-c",
        "-k",
        "-m",
        "-n",
        "-o",
        "-p",
        "-r",
        "-W",
        "--asyncio-mode",
        "--basetemp",
        "--capture",
        "--color",
        "--confcutdir",
        "--cov",
        "--cov-config",
        "--cov-fail-under",
        "--cov-report",
        "--deselect",
        "--dist",
        "--durations",
        "--durations-min",
        "--ignore",
        "--ignore-glob",
        "--import-mode",
        "--junitxml",
        "--log-cli-level",
        "--log-level",
        "--maxfail",
        "--override-ini",
        "--rootdir",
        "--tb",
        "--timeout",
        "--timeout-method",
    }
)


def _is_unconditional_if(expr: Any) -> bool:
    if expr is None or expr is True:
        return True
    if not isinstance(expr, str):
        return False
    cleaned = expr.strip()
    if cleaned.startswith("${{") and cleaned.endswith("}}"):
        cleaned = cleaned[3:-2].strip()
    return cleaned.lower() in {"true", "success()", "always()"}


def _parse_excluded_markers(expr: str) -> set[str] | None:
    text = expr.strip()
    if not text:
        return set()
    if "$" in text or "${{" in text:
        return None
    excluded: set[str] = set()
    for clause in re.split(r"\band\b", text):
        part = clause.strip()
        while part.startswith("(") and part.endswith(")"):
            part = part[1:-1].strip()
        match = re.fullmatch(r"not\s+([A-Za-z_][A-Za-z0-9_]*)", part)
        if not match:
            return None
        excluded.add(match.group(1))
    return excluded


def _target_covers_node(target: str, rel_file: str, node_id: str) -> bool:
    cleaned = target.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    cleaned = cleaned.rstrip("/")
    if not cleaned:
        return False
    if cleaned == ".":
        return True
    base_node = node_id.split("[", 1)[0]
    if cleaned in {node_id, base_node, rel_file}:
        return True
    return rel_file.startswith(cleaned + "/")


def _pytest_args_cover_target(args: Sequence[str], rel_file: str, node_id: str) -> set[str] | None:
    excluded_markers: set[str] = set()
    positional: list[str] = []
    idx = 0
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            positional.extend(args[idx + 1 :])
            break
        if tok in {"-k", "--collect-only", "--co", "--version", "-V", "--help", "-h"}:
            return None
        if tok.startswith("-k") and len(tok) > 2:
            return None
        if tok in {"--deselect", "--ignore-glob"} or tok.startswith(
            ("--deselect=", "--ignore-glob=")
        ):
            return None
        if tok == "--ignore":
            if idx + 1 >= len(args):
                return None
            ignored = args[idx + 1].lstrip("./").rstrip("/")
            if ignored and (rel_file == ignored or rel_file.startswith(ignored + "/")):
                return None
            idx += 2
            continue
        if tok.startswith("--ignore="):
            ignored = tok.split("=", 1)[1].lstrip("./").rstrip("/")
            if ignored and (rel_file == ignored or rel_file.startswith(ignored + "/")):
                return None
            idx += 1
            continue
        if tok == "-m":
            if idx + 1 >= len(args):
                return None
            parsed = _parse_excluded_markers(args[idx + 1])
            if parsed is None:
                return None
            excluded_markers |= parsed
            idx += 2
            continue
        if tok.startswith("-m") and len(tok) > 2:
            parsed = _parse_excluded_markers(tok[2:])
            if parsed is None:
                return None
            excluded_markers |= parsed
            idx += 1
            continue
        if tok in _PYTEST_VALUE_FLAGS:
            idx += 2
            continue
        if tok.startswith("-"):
            idx += 1
            continue
        positional.append(tok)
        idx += 1

    if any("$" in target or "${{" in target for target in positional):
        return None
    if positional and not any(_target_covers_node(t, rel_file, node_id) for t in positional):
        return None
    return excluded_markers


def _shell_commands(script: str) -> list[list[str]]:
    normalized = script.replace("\\\r\n", " ").replace("\\\n", " ")
    commands: list[list[str]] = []
    if_depth = 0
    for raw_line in normalized.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            lex = shlex.shlex(line, posix=True, punctuation_chars=";&|")
            lex.whitespace_split = True
            lex.commenters = "#"
            line_cmds: list[list[str]] = []
            cur: list[str] = []
            for tok in lex:
                if tok in {";", "&&", "||", "|", "&"}:
                    if cur:
                        line_cmds.append(cur)
                        cur = []
                else:
                    cur.append(tok)
            if cur:
                line_cmds.append(cur)
        except ValueError:
            continue
        for raw_cmd in line_cmds:
            cleaned: list[str] = []
            skip_next = False
            for tok in raw_cmd:
                if skip_next:
                    skip_next = False
                    continue
                if re.fullmatch(r"\d*[<>]{1,2}&?\d*", tok):
                    if not re.search(r"&\d+$", tok) and not tok.endswith("-"):
                        skip_next = True
                    continue
                if re.fullmatch(r"\d*[<>]{1,2}\S+", tok):
                    continue
                cleaned.append(tok)
            if not cleaned:
                continue
            head = cleaned[0]
            if head == "if":
                if_depth += 1
                continue
            if head == "fi":
                if_depth = max(0, if_depth - 1)
                continue
            if head in {"then", "else", "elif"}:
                if len(cleaned) > 1 and if_depth == 0:
                    cleaned = cleaned[1:]
                else:
                    continue
            if if_depth > 0:
                continue
            commands.append(cleaned)
    return commands


def _is_continue_on_error(value: Any) -> bool:
    return value is True or (isinstance(value, str) and value.strip().lower() == "true")


def _command_covers_target(
    tokens: Sequence[str],
    rel_file: str,
    node_id: str,
    *,
    sharded_modules: set[str] | None,
) -> set[str] | None:
    idx = 0
    while idx < len(tokens) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[idx]):
        idx += 1
    while idx < len(tokens):
        head = PurePosixPath(tokens[idx]).name
        if head == "env":
            idx += 1
            while idx < len(tokens) and (
                tokens[idx].startswith("-")
                or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", tokens[idx])
            ):
                idx += 1
            continue
        if head == "timeout":
            idx += 1
            while idx < len(tokens) and tokens[idx].startswith("-"):
                idx += 1
            if idx < len(tokens):
                idx += 1
            continue
        break
    if idx >= len(tokens):
        return None
    cmd = list(tokens[idx:])
    exe = PurePosixPath(cmd[0]).name

    is_python = bool(re.fullmatch(r"python(?:\d+(?:\.\d+)*)?", exe))
    if is_python and len(cmd) >= 2 and PurePosixPath(cmd[1]).name == "verify.py":
        verify_args = cmd[2:]
        if any(
            arg in {"--selftest", "--aggregate", "--reconcile-floor", "--help", "-h"}
            or arg.startswith("--check-")
            for arg in verify_args
        ):
            return None
        uses_shard = any(
            arg == "--pytest-shard" or arg.startswith("--pytest-shard=") for arg in verify_args
        )
        if uses_shard and (sharded_modules is None or rel_file not in sharded_modules):
            return None
        return set()

    if exe == "pytest":
        return _pytest_args_cover_target(cmd[1:], rel_file, node_id)
    if is_python and len(cmd) >= 3 and cmd[1] == "-m" and cmd[2] == "pytest":
        return _pytest_args_cover_target(cmd[3:], rel_file, node_id)
    return None


def _strip_yaml_comment(line: str) -> str:
    """Strip an unquoted YAML `#` comment while preserving `#` inside quotes or tokens."""
    in_single = False
    in_double = False
    escape = False
    i = 0
    length = len(line)
    while i < length:
        ch = line[i]
        if in_single:
            if ch == "'":
                if i + 1 < length and line[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_double = False
        else:
            if ch == "'" and (i == 0 or line[i - 1] in " \t,:[{"):
                in_single = True
            elif ch == '"' and (i == 0 or line[i - 1] in " \t,:[{"):
                in_double = True
            elif ch == "#" and (i == 0 or line[i - 1] in " \t"):
                return line[:i].rstrip()
        i += 1
    return line.rstrip()


def _split_yaml_mapping_entry(text: str) -> tuple[str, str] | None:
    """Split a `key: value` mapping line on the first unquoted colon separator."""
    in_single = False
    in_double = False
    escape = False
    depth = 0
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if in_single:
            if ch == "'":
                if i + 1 < length and text[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_double = False
        else:
            if ch == "'" and (i == 0 or text[i - 1] in " \t,:[{"):
                in_single = True
            elif ch == '"' and (i == 0 or text[i - 1] in " \t,:[{"):
                in_double = True
            elif ch in "[{":
                depth += 1
            elif ch in "]}":
                depth = max(0, depth - 1)
            elif ch == ":" and depth == 0 and (i + 1 == length or text[i + 1] in " \t"):
                raw_key = text[:i].strip()
                if raw_key:
                    return raw_key, text[i + 1 :].strip()
                return None
        i += 1
    return None


def _is_unclosed_yaml_value(text: str) -> bool:
    """True when a quoted scalar or flow collection has an unclosed delimiter."""
    if not text:
        return False
    first = text[0]
    if first not in {"'", '"', "[", "{"}:
        return False
    in_single = False
    in_double = False
    escape = False
    depth = 0
    i = 0
    length = len(text)
    while i < length:
        ch = text[i]
        if in_single:
            if ch == "'":
                if i + 1 < length and text[i + 1] == "'":
                    i += 2
                    continue
                in_single = False
        elif in_double:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_double = False
        else:
            if ch == "'" and (i == 0 or text[i - 1] in " \t,:[{"):
                in_single = True
            elif ch == '"' and (i == 0 or text[i - 1] in " \t,:[{"):
                in_double = True
            elif ch in "[{":
                depth += 1
            elif ch in "]}":
                depth -= 1
                if depth < 0:
                    return False
        i += 1
    return in_single or in_double or depth > 0


def _parse_yaml_quoted(text: str, pos: int) -> tuple[str, int]:
    quote = text[pos]
    pos += 1
    out: list[str] = []
    length = len(text)
    if quote == "'":
        while pos < length:
            ch = text[pos]
            if ch == "'":
                if pos + 1 < length and text[pos + 1] == "'":
                    out.append("'")
                    pos += 2
                    continue
                return "".join(out), pos + 1
            out.append(ch)
            pos += 1
        raise ValueError("unterminated single-quoted YAML scalar")
    escapes = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "/": "/"}
    while pos < length:
        ch = text[pos]
        if ch == "\\":
            if pos + 1 >= length:
                raise ValueError("unterminated escape in double-quoted YAML scalar")
            nxt = text[pos + 1]
            out.append(escapes.get(nxt, nxt))
            pos += 2
            continue
        if ch == '"':
            return "".join(out), pos + 1
        out.append(ch)
        pos += 1
    raise ValueError("unterminated double-quoted YAML scalar")


def _parse_yaml_flow_value(text: str, pos: int, *, stop_at_colon: bool = False) -> tuple[Any, int]:
    length = len(text)
    while pos < length and text[pos] in " \t\r\n":
        pos += 1
    if pos >= length:
        raise ValueError("unexpected end of YAML flow value")
    ch = text[pos]
    if ch == "[":
        pos += 1
        items: list[Any] = []
        while True:
            while pos < length and text[pos] in " \t\r\n":
                pos += 1
            if pos >= length:
                raise ValueError("unterminated YAML flow sequence")
            if text[pos] == "]":
                return items, pos + 1
            item, pos = _parse_yaml_flow_value(text, pos)
            items.append(item)
            while pos < length and text[pos] in " \t\r\n":
                pos += 1
            if pos < length and text[pos] == ",":
                pos += 1
                continue
            if pos < length and text[pos] == "]":
                return items, pos + 1
            raise ValueError("expected ',' or ']' in YAML flow sequence")
    if ch == "{":
        pos += 1
        mapping: dict[Any, Any] = {}
        while True:
            while pos < length and text[pos] in " \t\r\n":
                pos += 1
            if pos >= length:
                raise ValueError("unterminated YAML flow mapping")
            if text[pos] == "}":
                return mapping, pos + 1
            key, pos = _parse_yaml_flow_value(text, pos, stop_at_colon=True)
            if key == "<<":
                raise ValueError("YAML merge keys are unsupported")
            while pos < length and text[pos] in " \t\r\n":
                pos += 1
            if pos >= length or text[pos] != ":":
                raise ValueError("expected ':' in YAML flow mapping")
            pos += 1
            while pos < length and text[pos] in " \t\r\n":
                pos += 1
            if pos < length and text[pos] in ",}":
                val: Any = None
            else:
                val, pos = _parse_yaml_flow_value(text, pos)
            mapping[key] = val
            while pos < length and text[pos] in " \t\r\n":
                pos += 1
            if pos < length and text[pos] == ",":
                pos += 1
                continue
            if pos < length and text[pos] == "}":
                return mapping, pos + 1
            raise ValueError("expected ',' or '}' in YAML flow mapping")
    if ch in {"'", '"'}:
        return _parse_yaml_quoted(text, pos)
    start = pos
    while pos < length:
        cur = text[pos]
        if cur in ",]}":
            break
        if stop_at_colon and cur == ":" and (pos + 1 == length or text[pos + 1] in " \t\r\n,}]"):
            break
        pos += 1
    return _parse_yaml_scalar(text[start:pos].strip()), pos


def _parse_yaml_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text or text in {"null", "Null", "NULL", "~"}:
        return None
    if text[0] in {"&", "*"}:
        raise ValueError("YAML anchors and aliases are unsupported")
    if text[0] in {"[", "{"}:
        value, end = _parse_yaml_flow_value(text, 0)
        if text[end:].strip():
            raise ValueError("trailing content after YAML flow collection")
        return value
    if text[0] in {"'", '"'}:
        value, end = _parse_yaml_quoted(text, 0)
        if text[end:].strip():
            raise ValueError("trailing content after quoted YAML scalar")
        return value
    if text in {"true", "True", "TRUE"}:
        return True
    if text in {"false", "False", "FALSE"}:
        return False
    if re.fullmatch(r"[+-]?\d+", text):
        try:
            return int(text)
        except ValueError:
            return text
    return text


_BLOCK_SCALAR_RE = re.compile(r"^([|>])(?:([+-])(\d*)|(\d*)([+-]?))$")


def _parse_block_scalar_header(raw: str) -> tuple[str, str, int | None] | None:
    match = _BLOCK_SCALAR_RE.fullmatch(raw)
    if not match:
        return None
    style = match.group(1)
    chomp = match.group(2) or match.group(5) or ""
    digits = match.group(3) or match.group(4) or ""
    explicit_indent = int(digits) if digits else None
    if explicit_indent == 0:
        return None
    return style, chomp, explicit_indent


def _read_yaml_block_scalar(
    lines: Sequence[str],
    start_idx: int,
    parent_indent: int,
    style: str,
    chomp: str,
    explicit_indent: int | None,
) -> tuple[str, int]:
    total = len(lines)
    content_indent: int | None = (
        parent_indent + explicit_indent if explicit_indent is not None else None
    )
    if content_indent is None:
        scan = start_idx
        while scan < total:
            if lines[scan].strip():
                indent = len(lines[scan]) - len(lines[scan].lstrip(" "))
                if indent <= parent_indent:
                    return "", start_idx
                content_indent = indent
                break
            scan += 1
        if content_indent is None:
            return "", total

    collected: list[str] = []
    idx = start_idx
    while idx < total:
        line = lines[idx]
        if not line.strip():
            collected.append(line[content_indent:] if len(line) > content_indent else "")
            idx += 1
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent < content_indent:
            break
        collected.append(line[content_indent:])
        idx += 1

    trailing_blanks = 0
    while collected and collected[-1] == "":
        collected.pop()
        trailing_blanks += 1

    if not collected:
        return ("\n" * trailing_blanks if chomp == "+" else ""), idx

    if style == "|":
        body = "\n".join(collected)
    else:
        pieces: list[str] = []
        for pos, line in enumerate(collected):
            if pos == 0:
                pieces.append(line)
                continue
            prev = collected[pos - 1]
            if (
                line == ""
                or prev == ""
                or line.startswith((" ", "\t"))
                or prev.startswith((" ", "\t"))
            ):
                pieces.append("\n" + line)
            else:
                pieces.append(" " + line)
        body = "".join(pieces)

    if chomp == "-":
        return body, idx
    if chomp == "+":
        return body + "\n" + ("\n" * trailing_blanks), idx
    return body + "\n", idx


def _parse_simple_yaml(text: str) -> Any:
    """Stdlib-only YAML subset parser for GitHub Actions workflows when PyYAML is absent.

    Fails closed (returns None) on unsupported constructs such as anchors, aliases, merge keys,
    or tab-indented blocks so callers never treat an ambiguous workflow as covering a test.
    """
    lines = text.splitlines()
    total = len(lines)

    def next_content(idx: int) -> int:
        while idx < total:
            raw = lines[idx]
            stripped = raw.strip()
            if not stripped or stripped.startswith("#"):
                idx += 1
                continue
            if stripped == "---" and not raw.startswith(" "):
                idx += 1
                continue
            if stripped == "..." and not raw.startswith(" "):
                return total
            return idx
        return total

    def line_indent(idx: int) -> int:
        raw = lines[idx]
        stripped = raw.lstrip(" ")
        if stripped.startswith("\t"):
            raise ValueError("tab indentation in YAML is unsupported")
        return len(raw) - len(stripped)

    def parse_mapping_value(idx: int, key_indent: int, raw_val: str) -> tuple[Any, int]:
        if raw_val == "":
            nxt = next_content(idx + 1)
            if nxt >= total:
                return None, nxt
            nxt_indent = line_indent(nxt)
            nxt_text = _strip_yaml_comment(lines[nxt][nxt_indent:])
            if nxt_indent > key_indent:
                return parse_block(nxt, nxt_indent)
            if nxt_indent == key_indent and (nxt_text == "-" or nxt_text.startswith("- ")):
                return parse_block(nxt, key_indent)
            return None, nxt

        block_header = _parse_block_scalar_header(raw_val)
        if block_header is not None:
            return _read_yaml_block_scalar(lines, idx + 1, key_indent, *block_header)

        combined = raw_val
        cur = idx + 1
        if _is_unclosed_yaml_value(combined):
            while cur < total and _is_unclosed_yaml_value(combined):
                nxt = next_content(cur)
                if nxt >= total:
                    break
                nxt_indent = line_indent(nxt)
                if nxt_indent <= key_indent and not lines[nxt].strip().startswith(("]", "}")):
                    break
                combined = combined + " " + _strip_yaml_comment(lines[nxt].strip())
                cur = nxt + 1
            return _parse_yaml_scalar(combined), cur

        if combined[0] not in {"'", '"', "[", "{"}:
            while True:
                nxt = next_content(cur)
                if nxt >= total:
                    break
                nxt_indent = line_indent(nxt)
                if nxt_indent <= key_indent:
                    break
                combined = combined + " " + _strip_yaml_comment(lines[nxt][nxt_indent:])
                cur = nxt + 1
        return _parse_yaml_scalar(combined), cur

    def parse_block(idx: int, min_indent: int) -> tuple[Any, int]:
        idx = next_content(idx)
        if idx >= total:
            return None, idx
        indent = line_indent(idx)
        if indent < min_indent:
            return None, idx
        stripped = _strip_yaml_comment(lines[idx][indent:])
        if not stripped:
            return parse_block(idx + 1, min_indent)

        if stripped == "-" or stripped.startswith("- "):
            seq_indent = indent
            items: list[Any] = []
            while True:
                idx = next_content(idx)
                if idx >= total:
                    break
                cur_indent = line_indent(idx)
                if cur_indent != seq_indent:
                    break
                content = _strip_yaml_comment(lines[idx][cur_indent:])
                if not (content == "-" or content.startswith("- ")):
                    break
                after_dash = lines[idx][cur_indent + 1 :]
                rest_offset = len(after_dash) - len(after_dash.lstrip(" "))
                item_col = cur_indent + 1 + rest_offset
                rest = (
                    _strip_yaml_comment(lines[idx][item_col:]) if item_col < len(lines[idx]) else ""
                )
                if not rest:
                    val, idx = parse_block(idx + 1, cur_indent + 1)
                    items.append(val)
                    continue
                if rest == "-" or rest.startswith("- "):
                    raise ValueError("nested inline YAML sequence is unsupported")
                block_header = _parse_block_scalar_header(rest)
                if block_header is not None:
                    val, idx = _read_yaml_block_scalar(lines, idx + 1, cur_indent, *block_header)
                    items.append(val)
                    continue
                entry = _split_yaml_mapping_entry(rest)
                if entry is not None:
                    raw_key, raw_val = entry
                    key = _parse_yaml_scalar(raw_key)
                    if key == "<<":
                        raise ValueError("YAML merge keys are unsupported")
                    val, idx = parse_mapping_value(idx, item_col, raw_val)
                    item_map: dict[Any, Any] = {key: val}
                    while True:
                        idx = next_content(idx)
                        if idx >= total or line_indent(idx) != item_col:
                            break
                        next_content_text = _strip_yaml_comment(lines[idx][item_col:])
                        if next_content_text == "-" or next_content_text.startswith("- "):
                            break
                        next_entry = _split_yaml_mapping_entry(next_content_text)
                        if next_entry is None:
                            break
                        nk, nv = next_entry
                        nkey = _parse_yaml_scalar(nk)
                        if nkey == "<<":
                            raise ValueError("YAML merge keys are unsupported")
                        nval, idx = parse_mapping_value(idx, item_col, nv)
                        item_map[nkey] = nval
                    items.append(item_map)
                    continue
                val, idx = parse_mapping_value(idx, cur_indent, rest)
                items.append(val)
            return items, idx

        if _split_yaml_mapping_entry(stripped) is not None:
            map_indent = indent
            mapping: dict[Any, Any] = {}
            while True:
                idx = next_content(idx)
                if idx >= total:
                    break
                cur_indent = line_indent(idx)
                if cur_indent != map_indent:
                    break
                content = _strip_yaml_comment(lines[idx][cur_indent:])
                if content == "-" or content.startswith("- "):
                    break
                entry = _split_yaml_mapping_entry(content)
                if entry is None:
                    break
                raw_key, raw_val = entry
                key = _parse_yaml_scalar(raw_key)
                if key == "<<":
                    raise ValueError("YAML merge keys are unsupported")
                val, idx = parse_mapping_value(idx, map_indent, raw_val)
                mapping[key] = val
            return mapping, idx

        return parse_mapping_value(idx, indent, stripped)

    try:
        doc, _ = parse_block(0, 0)
        return doc
    except ValueError:
        return None


def _load_workflow_yaml(text: str) -> Any:
    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        return _parse_simple_yaml(text)
    try:
        return yaml.safe_load(text)
    except yaml.YAMLError:
        return None


def _workflow_runs_test_target(
    worktree: Path,
    rel_file: str,
    node_id: str,
    *,
    sharded_modules: set[str] | None,
) -> set[str] | None:
    """Return extra excluded markers when an unconditional push workflow runs `rel_file`."""
    workflows_dir = worktree / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return None
    workflow_files = sorted(workflows_dir.glob("*.yml")) + sorted(workflows_dir.glob("*.yaml"))
    for wf in workflow_files:
        try:
            text = wf.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        doc = _load_workflow_yaml(text)
        if not isinstance(doc, Mapping):
            continue
        triggers = doc.get("on") if "on" in doc else doc.get(True)
        if triggers == "push":
            push_cfg: Any = None
        elif isinstance(triggers, list) and "push" in triggers:
            push_cfg = None
        elif isinstance(triggers, Mapping) and "push" in triggers:
            push_cfg = triggers.get("push")
        else:
            continue
        if isinstance(push_cfg, Mapping) and (
            push_cfg.get("paths") or push_cfg.get("paths-ignore")
        ):
            continue
        jobs = doc.get("jobs")
        if not isinstance(jobs, Mapping):
            continue
        for job in jobs.values():
            if (
                not isinstance(job, Mapping)
                or not _is_unconditional_if(job.get("if"))
                or _is_continue_on_error(job.get("continue-on-error"))
            ):
                continue
            uses = job.get("uses")
            if isinstance(uses, str) and "reusable-10-ci-python.yml" in uses:
                raw_inputs = job.get("with")
                inputs: Mapping[str, Any] = raw_inputs if isinstance(raw_inputs, Mapping) else {}
                raw_marker = inputs.get("pytest_markers")
                if not isinstance(raw_marker, str) or "${{" in raw_marker:
                    raw_marker = inputs.get("marker", "")
                extra = _parse_excluded_markers(str(raw_marker or ""))
                if extra is None:
                    continue
                raw_args = inputs.get("pytest_args")
                if raw_args is None or not str(raw_args).strip():
                    return extra
                args_str = str(raw_args).strip()
                if "${{" in args_str:
                    if sharded_modules is not None and rel_file in sharded_modules:
                        return extra
                    continue
                try:
                    parsed_args = shlex.split(args_str)
                except ValueError:
                    continue
                arg_markers = _pytest_args_cover_target(parsed_args, rel_file, node_id)
                if arg_markers is not None:
                    return extra | arg_markers
                continue
            steps = job.get("steps")
            if not isinstance(steps, list):
                continue
            for step in steps:
                if (
                    not isinstance(step, Mapping)
                    or not _is_unconditional_if(step.get("if"))
                    or _is_continue_on_error(step.get("continue-on-error"))
                ):
                    continue
                run_script = step.get("run")
                if not isinstance(run_script, str):
                    continue
                for cmd_tokens in _shell_commands(run_script):
                    covered = _command_covers_target(
                        cmd_tokens, rel_file, node_id, sharded_modules=sharded_modules
                    )
                    if covered is not None:
                        return covered
    return None


def _pytestmark_values(stmts: Sequence[ast.stmt]) -> list[ast.AST]:
    values: list[ast.AST] = []
    for stmt in stmts:
        if isinstance(stmt, ast.Assign) and stmt.value is not None:
            if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in stmt.targets):
                values.append(stmt.value)
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.target.id == "pytestmark"
            and stmt.value is not None
        ):
            values.append(stmt.value)
    return values


def _is_fixture_def(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> tuple[bool, bool]:
    for dec in fn.decorator_list:
        target = dec.func if isinstance(dec, ast.Call) else dec
        if (isinstance(target, ast.Attribute) and target.attr == "fixture") or (
            isinstance(target, ast.Name) and target.id == "fixture"
        ):
            autouse = isinstance(dec, ast.Call) and any(
                kw.arg == "autouse"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value is True
                for kw in dec.keywords
            )
            return True, autouse
    return False, False


def _body_may_skip_in_ci(
    stmts: Sequence[ast.stmt],
    *,
    imported_skip_names: set[str],
    descend_defs: bool,
) -> bool:
    stack: list[ast.AST] = list(stmts)
    while stack:
        node = stack.pop()
        if isinstance(node, ast.ClassDef):
            continue
        if not descend_defs and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                if (
                    isinstance(func.value, ast.Name)
                    and func.value.id == "pytest"
                    and func.attr in {"skip", "importorskip", "xfail"}
                ):
                    return True
                if func.attr == "skipTest":
                    return True
                if (
                    isinstance(func.value, ast.Name)
                    and func.value.id == "unittest"
                    and func.attr == "SkipTest"
                ):
                    return True
                if (
                    isinstance(func.value, ast.Name)
                    and func.value.id == "env_prereq"
                    and func.attr == "require"
                ):
                    return True
            elif isinstance(func, ast.Name) and func.id in imported_skip_names:
                return True
        elif isinstance(node, ast.Raise) and node.exc is not None:
            exc = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
            if _marker_leaf_names(exc) & {"SkipTest", "MissingPrerequisite", "Exception"}:
                if not (isinstance(exc, ast.Name) and exc.id == "Exception"):
                    return True
        stack.extend(ast.iter_child_nodes(node))
    return False


def _ci_collected_and_passed_node(node_id: str, worktree: Path) -> bool:
    """True when static repo/CI structure proves a green CI collected and executed `node_id`."""
    parts = node_id.split("::")
    if len(parts) < 2:
        return False
    rel_file = parts[0]
    qual = [part.removesuffix("()") for part in parts[1:] if part and part != "()"]
    if not qual:
        return False
    func_name = qual[-1].split("[", 1)[0]
    if not func_name.startswith("test"):
        return False
    rel_path = PurePosixPath(rel_file)
    if (
        rel_path.is_absolute()
        or ".." in rel_path.parts
        or not rel_path.name.endswith(".py")
        or not (rel_path.name.startswith("test_") or rel_path.name.endswith("_test.py"))
    ):
        return False

    sharded_modules: set[str] | None = None
    shards_file = worktree / "config" / "test-shards.json"
    if shards_file.is_file():
        try:
            shard_doc = json.loads(shards_file.read_text(encoding="utf-8"))
            shards = shard_doc.get("shards")
            if not isinstance(shards, list):
                return False
            sharded_modules = {
                module
                for shard in shards
                if isinstance(shard, list)
                for module in shard
                if isinstance(module, str)
            }
        except (OSError, ValueError, AttributeError):
            return False
        if rel_file not in sharded_modules:
            return False

    workflow_excluded = _workflow_runs_test_target(
        worktree, rel_file, node_id, sharded_modules=sharded_modules
    )
    if workflow_excluded is None:
        return False
    excluded_markers = _CI_EXCLUDED_MARKERS | workflow_excluded

    testpaths = ["tests"]
    norecursedirs = set(_DEFAULT_NORECURSEDIRS)
    pyproject = worktree / "pyproject.toml"
    if pyproject.is_file():
        try:
            cfg = tomllib.loads(pyproject.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return False
        ini = cfg.get("tool", {}).get("pytest", {}).get("ini_options", {})
        if isinstance(ini, Mapping):
            raw_paths = ini.get("testpaths")
            if isinstance(raw_paths, str) and raw_paths.strip():
                testpaths = raw_paths.split()
            elif isinstance(raw_paths, list) and all(isinstance(p, str) for p in raw_paths):
                if raw_paths:
                    testpaths = list(raw_paths)
            raw_norecurse = ini.get("norecursedirs")
            if isinstance(raw_norecurse, str):
                norecursedirs.update(raw_norecurse.split())
            elif isinstance(raw_norecurse, list):
                norecursedirs.update(str(x) for x in raw_norecurse if x)
            raw_addopts = ini.get("addopts")
            addopts_tokens: list[str] = []
            if isinstance(raw_addopts, str):
                try:
                    addopts_tokens = shlex.split(raw_addopts)
                except ValueError:
                    return False
            elif isinstance(raw_addopts, list):
                addopts_tokens = [str(x) for x in raw_addopts]
            for idx, tok in enumerate(addopts_tokens):
                if tok == "-k" or tok.startswith("-k"):
                    return False
                if tok.startswith("--ignore="):
                    ignored = tok.split("=", 1)[1].rstrip("/")
                    if ignored and (rel_file == ignored or rel_file.startswith(ignored + "/")):
                        return False
                elif tok == "--ignore" and idx + 1 < len(addopts_tokens):
                    ignored = addopts_tokens[idx + 1].rstrip("/")
                    if ignored and (rel_file == ignored or rel_file.startswith(ignored + "/")):
                        return False

    if not any(
        rel_file == tp.rstrip("/") or rel_file.startswith(tp.rstrip("/") + "/")
        for tp in testpaths
        if tp.strip("/")
    ):
        return False
    if any(part in norecursedirs for part in rel_path.parts[:-1]):
        return False

    test_file = worktree / rel_file
    if not test_file.is_file():
        return False
    try:
        tree = ast.parse(test_file.read_text(encoding="utf-8"))
    except (OSError, SyntaxError, UnicodeDecodeError):
        return False

    imported_skip_names = {"SkipTest", "MissingPrerequisite"}
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            if stmt.module == "env_prereq":
                for alias in stmt.names:
                    if alias.name in {"require", "MissingPrerequisite"}:
                        imported_skip_names.add(alias.asname or alias.name)
            elif stmt.module == "pytest":
                for alias in stmt.names:
                    if alias.name in {"skip", "importorskip", "xfail"}:
                        imported_skip_names.add(alias.asname or alias.name)
            elif stmt.module == "unittest":
                for alias in stmt.names:
                    if alias.name == "SkipTest":
                        imported_skip_names.add(alias.asname or alias.name)

    if _has_ci_excluded_marker(_pytestmark_values(tree.body), excluded_markers=excluded_markers):
        return False
    if _body_may_skip_in_ci(tree.body, imported_skip_names=imported_skip_names, descend_defs=False):
        return False

    top_classes = {stmt.name: stmt for stmt in tree.body if isinstance(stmt, ast.ClassDef)}
    fixtures: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    autouse_fixtures: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            is_fix, is_auto = _is_fixture_def(stmt)
            if is_fix:
                fixtures[stmt.name] = stmt
                if is_auto:
                    autouse_fixtures.append(stmt)

    scope_stmts: Sequence[ast.stmt] = tree.body
    current_class: ast.ClassDef | None = None
    for cls_name in qual[:-1]:
        found_cls = next(
            (s for s in scope_stmts if isinstance(s, ast.ClassDef) and s.name == cls_name),
            None,
        )
        if found_cls is None:
            return False
        if _has_ci_excluded_marker(
            found_cls.decorator_list, excluded_markers=excluded_markers
        ) or _has_ci_excluded_marker(
            _pytestmark_values(found_cls.body), excluded_markers=excluded_markers
        ):
            return False
        current_class = found_cls
        scope_stmts = found_cls.body

    target_fn = next(
        (
            s
            for s in scope_stmts
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == func_name
        ),
        None,
    )
    if target_fn is None and current_class is not None:
        for base in current_class.bases:
            if isinstance(base, ast.Name) and base.id in top_classes:
                base_cls = top_classes[base.id]
                if _has_ci_excluded_marker(
                    base_cls.decorator_list, excluded_markers=excluded_markers
                ) or _has_ci_excluded_marker(
                    _pytestmark_values(base_cls.body), excluded_markers=excluded_markers
                ):
                    return False
                target_fn = next(
                    (
                        s
                        for s in base_cls.body
                        if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and s.name == func_name
                    ),
                    None,
                )
                if target_fn is not None:
                    break
    if target_fn is None:
        return False
    if _has_ci_excluded_marker(target_fn.decorator_list, excluded_markers=excluded_markers):
        return False
    if _body_may_skip_in_ci(
        target_fn.body, imported_skip_names=imported_skip_names, descend_defs=True
    ):
        return False

    param_names = {
        arg.arg
        for arg in (
            *target_fn.args.posonlyargs,
            *target_fn.args.args,
            *target_fn.args.kwonlyargs,
        )
    }
    for fix_fn in (*autouse_fixtures, *(fixtures[n] for n in param_names if n in fixtures)):
        if _body_may_skip_in_ci(
            fix_fn.body, imported_skip_names=imported_skip_names, descend_defs=True
        ):
            return False
    return True


def _failing_nodes_digest(nodes: Sequence[str]) -> str:
    return hashlib.sha256("\n".join(sorted(set(nodes))).encode("utf-8")).hexdigest()


def _stored_event_failing_digest(
    payload: Mapping[str, Any], stored: Mapping[str, Any]
) -> str | None:
    digest = stored.get("failing_nodes_hash")
    if isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest):
        return digest
    for container, key in ((stored, "failing_nodes"), (payload, "test_ids")):
        raw_nodes = container.get(key)
        if (
            isinstance(raw_nodes, list)
            and raw_nodes
            and all(isinstance(item, str) and item for item in raw_nodes)
        ):
            return _failing_nodes_digest(raw_nodes)
    transcript_path = stored.get("transcript_path")
    if isinstance(transcript_path, str) and transcript_path:
        path = Path(transcript_path)
        try:
            if path.is_symlink() or not path.is_file():
                return None
            raw = path.read_bytes()
            expected_hash = stored.get("transcript_hash")
            if isinstance(expected_hash, str) and re.fullmatch(r"[a-f0-9]{64}", expected_hash):
                if hashlib.sha256(raw).hexdigest() != expected_hash:
                    return None
            prior_run = json.loads(raw.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            return None
        if isinstance(prior_run, Mapping):
            rows = prior_run.get("check_results")
            if isinstance(rows, list):
                failed_rows = [
                    r for r in rows if isinstance(r, Mapping) and r.get("status") == "FAIL"
                ]
                per_row = [_row_failing_node_ids(r) for r in failed_rows]
                if failed_rows and all(per_row):
                    return _failing_nodes_digest([n for group in per_row for n in group])
    return None


def _is_repeat_failure(issue: str, failing_nodes: Sequence[str]) -> tuple[bool, str | None]:
    """Check whether `issue`'s previous delivery FAIL (or unhealed reopen) hit the same nodes.

    Returns `(is_repeat, lookup_error)` so database unavailability is reported distinctly from
    a successful lookup with no matching prior failure.
    """
    if not issue or not failing_nodes:
        return False, None
    target_digest = _failing_nodes_digest(failing_nodes)
    try:
        with feedback._conn() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM completion_events "
                "WHERE producer='runtime_ac_gate' AND phase='post_merge_recheck' "
                "ORDER BY created_ts DESC, updated_ts DESC, rowid DESC"
            ).fetchall()
    except Exception as exc:
        return False, f"repeat-history lookup failed: {exc}"
    seen_executed = 0
    for (raw_payload,) in rows:
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError):
            continue
        if not isinstance(payload, Mapping):
            continue
        stored = payload.get("runtime_ac_post_merge")
        if not isinstance(stored, Mapping):
            continue
        if str(stored.get("issue") or "").strip().lower() != issue.lower():
            continue
        prior_result = stored.get("result")
        if prior_result == "PASS":
            break
        if prior_result != "FAIL":
            continue
        prior_digest = _stored_event_failing_digest(payload, stored)
        if prior_digest == target_digest and (seen_executed == 0 or stored.get("reopened") is True):
            return True, None
        seen_executed += 1
    return False, None


def recheck_merged(
    spec: dict,
    merged_worktree: str | Path,
    *,
    allow_command_checks: bool | None = None,
    merge_ci_green: bool = False,
    ci_passed_nodes: Collection[str] | None = None,
    base_ref: str = "HEAD^",
) -> dict:
    """Run the existing named-check/break runner; manual or missing evidence is unknown.

    `base_ref` is the pre-delivery code a deliberate break is measured against: the merge
    parent (`HEAD^`) for a merged commit, the merge base with the default branch for an
    unmerged PR head (`gate_status`).

    The caller provisions and pins the merge commit. Never mutate the authored spec
    or consume this observation as merge authority. An UNRUNNABLE result carries its
    `reason` (one of UNRUNNABLE_REASONS), because "cannot run" has four causes and only one
    of them — `manual_only`, a spec with no executable check — is about the delivery.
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
        for criterion in current.get("acceptance_criteria", []):
            for check in criterion.get("checks", []):
                if check.get("type") == "deliberate_break":
                    # The merge parent is the pre-delivery implementation. origin/main
                    # can already equal the merge tip or advance while this runs.
                    check["base_ref"] = base_ref
                    check["worktree"] = str(merged_worktree)
        run = runtime_ac.run_verification(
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

        def tests_skipped(row):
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

        def delivery_failed(row):
            if row.get("status") != "FAIL" or environment_mismatch(row) or ci_disagrees(row):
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

        worktree_root = Path(merged_worktree).resolve()
        passed_node_set = (
            {str(node) for node in ci_passed_nodes} if ci_passed_nodes is not None else None
        )

        def ci_disagrees(row):
            """Recognize a local pytest failure whose failing node ids green CI collected and passed."""
            if not merge_ci_green or row.get("status") != "FAIL" or environment_mismatch(row):
                return False
            nodes = _row_failing_node_ids(row)
            if not nodes:
                return False
            if passed_node_set is not None:
                return all(node in passed_node_set for node in nodes)
            return all(_ci_collected_and_passed_node(node, worktree_root) for node in nodes)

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

        detail: str | None = None
        repeat_lookup_error: str | None = None
        failing_nodes: list[str] = []
        failing_rows = [r for r in executable if delivery_failed(r)]
        if failing_rows:
            result = "FAIL"
            per_row_nodes = [_row_failing_node_ids(r) for r in failing_rows]
            if all(per_row_nodes):
                failing_nodes = sorted({node for group in per_row_nodes for node in group})
            issue = str((spec.get("verification") or {}).get("source_issue") or "").strip()
            if merge_ci_green and base_ref == "HEAD^" and issue and failing_nodes:
                is_repeat, lookup_error = _is_repeat_failure(issue, failing_nodes)
                if lookup_error is not None:
                    result = "UNRUNNABLE"
                    detail = "repeat_history_lookup_failed"
                    repeat_lookup_error = lookup_error
                    run["repeat_history_lookup_error"] = lookup_error
                elif is_repeat:
                    result = "UNRUNNABLE"
                    detail = "repeat_failure"
        elif (
            executable
            and all(
                r.get("status") == "PASS"
                and (
                    r.get("type") != "deliberate_break"
                    or (
                        (proof := _deliberate_break_proof(r)) is not None
                        and proof["verdict"] == "PASS"
                        and not proof["error"]
                        and proof["green"]["returncode"] in (None, 0)
                    )
                )
                for r in executable
            )
            # Manual criteria cannot be supplied to a machine recheck, so the gate's own verdict
            # reads NEEDS_REVIEW for every spec that mixes named tests with manual items: all
            # three rechecks of 2026-10-16 ran their named tests green and were still
            # UNRUNNABLE. The recheck's question is the named test on the merged tip; a gate
            # verdict other than PASS or that manual NEEDS_REVIEW still keeps it from PASS.
            and run["gate"]["verdict"] in {"PASS", "NEEDS_REVIEW"}
            and not any(tests_skipped(r) for r in executable)
        ):
            result = "PASS"
        else:
            result = "UNRUNNABLE"
        reason = None
        if result == "UNRUNNABLE":

            def hollow(row):
                if row.get("type") != "deliberate_break":
                    return False
                proof = _deliberate_break_proof(row)
                return isinstance(proof, dict) and proof.get("verdict") == "FAIL_HOLLOW"

            if detail == "repeat_history_lookup_failed":
                reason = "tool_error"
            elif detail == "repeat_failure":
                reason = "ci_disagrees"
            elif not executable:
                reason = "manual_only"
            elif any(
                r.get("status") == "SKIP" and "allow-command-checks" in str(r.get("reason") or "")
                for r in executable
            ):
                reason = "commands_disabled"
            elif any(hollow(r) for r in executable):
                reason = "hollow_break"
            elif any(ci_disagrees(r) for r in executable):
                reason = "ci_disagrees"
                failing_nodes = sorted(
                    {
                        node
                        for r in executable
                        if ci_disagrees(r)
                        for node in _row_failing_node_ids(r)
                    }
                )
            elif any(environment_mismatch(r) for r in executable):
                reason = "environment_mismatch"
            elif any(tests_skipped(r) for r in executable):
                reason = "tests_skipped"
            else:
                reason = "incomplete"
        out: dict[str, Any] = {
            "result": result,
            "reason": reason,
            "interpreter": context["python_interpreter"],
            "transcript": json.dumps(run, indent=2, default=str),
        }
        if detail is not None:
            out["detail"] = detail
        if repeat_lookup_error is not None:
            out["repeat_history_lookup_error"] = repeat_lookup_error
        if failing_nodes:
            out["failing_nodes"] = failing_nodes
        return out
    except Exception as exc:
        return {
            "result": "UNRUNNABLE",
            "reason": "tool_error",
            "interpreter": interpreter,
            "transcript": str(exc),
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
# Four of these are about the SPEC, the delivery, or a local/CI disagreement and are said on the
# issue without reopening: `manual_only` (no executable check at all), `hollow_break` (the
# deliberate break ran and the named test did not fail on the broken base, so the test proves
# nothing), `tests_skipped` (the named test skipped or xfailed, so it did not run its proof), and
# `ci_disagrees` (green merge CI collected and passed the failing node ids, or the same issue
# already failed on the same failing-node set). The other four are about the runner —
# `commands_disabled`, `tool_error`, `incomplete`, `environment_mismatch` — and are recorded
# without a comment. An UNRUNNABLE with no reason (rows written before this field) is unknown and
# is commented as before.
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
        os.environ["PYTEST_ADDOPTS"] = " ".join(filter(None, [saved["PYTEST_ADDOPTS"], "-rs"]))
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
    if item.get("lane") != "closer":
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
    args = parser.parse_args(argv)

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
