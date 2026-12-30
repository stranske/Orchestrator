#!/usr/bin/env python3
"""Build, run, and gate Orchestrator runtime acceptance-criteria verification specs.

The runtime_ac lane is a first increment for richer runtime AC checks. It turns
goals into structured evidence plans, validates those plans, and emits
review-before-run commands that route frontend checks through frontend_verify.py
and deliberate-break checks through local_verify.py. Execution is opt-in via
--confirm-run and never mutates repositories. Command checks can expect exit_0
or exit_nonzero without shell exit-code inversion.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import feedback
from backlog import LIST_ITEM

ORCH_DIR = Path(__file__).resolve().parent
TAIL_CHARS = 4000

VALID_CHECK_TYPES = {"command", "frontend", "deliberate_break", "manual"}
VALID_EVIDENCE_TYPES = {
    "runtime_behavior",
    "test_output",
    "deliberate_break",
    "command_output",
    "manual_review",
}
VALID_RISK_LEVELS = {"low", "medium", "high"}
VALID_EXPECTED = {"exit_0", "exit_nonzero", "contains", "regex", "manual_review"}
MUTATING_FLAGS = {"--apply", "--write", "--in-place", "--inplace", "--fix", "--force"}
MUTATING_GIT_SUBCOMMANDS = {
    "reset",
    "checkout",
    "restore",
    "clean",
    "commit",
    "push",
    "merge",
    "rebase",
}
MUTATING_GH_PR_SUBCOMMANDS = {"create", "merge", "close", "edit", "ready"}
SHELL_REVIEW_MARKERS = ("|", "&&", "||", ";", ">", "<", "`", "$(")
SHELL_EXPANSION_MARKERS = ("*", "$", "~")

# ORCH-ANCHOR: runtime-ac-command-exec-gate
# WHICH check types ORCH_RUNTIME_AC_ALLOW_COMMANDS decides. Named ONCE so the runtime gate and the
# recurrence fixture that reports on that switch consume the same name — a shared name cannot drift,
# a matching pair of literals will.
#
# `command` and `non_regression` carry a `command` string authored ENTIRELY by the agent and handed
# to `shlex.split`, so they are opt-in. `deliberate_break` is deliberately NOT here and never was:
# its executed command is built from a template by `_local_verify_command`, and its agent-authored
# payload is `test_cmd`, which local_verify runs with `shlex.split` + `shell=False` only after
# `_has_shell_marker` has rejected every shell control character.
#
# THIS MATTERS BECAUSE A STORED VERDICT SAID OTHERWISE. The recorded criterion for
# ORCH_RUNTIME_AC_ALLOW_COMMANDS said it gated BOTH kinds and that the flag had to be SPLIT before
# it could be turned on, which is why `deliberate-break-verifier` sat in the "held switches" bucket.
# The split already existed — right here. Measured 2026-08-22 by running a real deliberate_break
# spec: identical results with allow_command_checks False and True. That was a frozen diagnosis, not
# a blocker, and the honest fix is to name the split rather than to add a second gate (a new
# default-OFF gate over a path that currently works would create the latch, not remove one).
COMMAND_EXEC_GATED_TYPES = frozenset({"command", "non_regression"})


def command_execution_gated(check_type: str | None) -> bool:
    """Does ORCH_RUNTIME_AC_ALLOW_COMMANDS decide whether this check type may execute?"""
    return check_type in COMMAND_EXEC_GATED_TYPES


# ORCH-ANCHOR: runtime-ac-pytest-node-admission
# A `command` check whose string is EXACTLY what `author_issue_spec` builds -- the prefix below plus
# one shlex-quoted test node under tests/ matching `_ISSUE_TEST_NODE_PATTERN` -- carries no
# agent-chosen argv: the agent's only input is the node, which reaches pytest as ONE positional
# argument. That is the argv class `deliberate_break`'s `test_cmd` already runs without
# ORCH_RUNTIME_AC_ALLOW_COMMANDS. Such a check is admitted while that flag stays OFF; every other
# command (any other binary, extra arguments, a `..` path segment, a shell marker, a node outside
# tests/) stays gated. Measured 2026-12-10 over 30 days of keepalive-authored specs: 1345 command
# checks, all `python3 -m pytest`; 168 of 467 specs had no executable check other than these, so
# with the flag off they could give no pre-merge verdict at all. Kill switch:
# ORCH_RUNTIME_AC_PYTEST_NODES=0 (unset is ON).
PYTEST_NODE_FLAG = "ORCH_RUNTIME_AC_PYTEST_NODES"
PYTEST_NODE_PREFIX = ("python3", "-m", "pytest", "-p", "no:cov")
PYTEST_NODE_PREFIX_TEXT = " ".join(PYTEST_NODE_PREFIX)


def pytest_node_admission_enabled(env: Mapping[str, str] | None = None) -> bool:
    """ON unless ORCH_RUNTIME_AC_PYTEST_NODES is explicitly off."""
    raw = str((os.environ if env is None else env).get(PYTEST_NODE_FLAG, "1")).strip().lower()
    return raw not in {"0", "false", "no", "off"}


def machine_shaped_pytest_node(command: Any) -> str | None:
    """The single test node when `command` is exactly the shape `author_issue_spec` builds, else None."""
    if not isinstance(command, str) or _has_shell_marker(command):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    if len(argv) != len(PYTEST_NODE_PREFIX) + 1 or tuple(argv[:-1]) != PYTEST_NODE_PREFIX:
        return None
    node = argv[-1]
    path = node.split("::", 1)[0]
    if not path.startswith("tests/") or ".." in path.split("/"):
        return None
    match = _ISSUE_TEST_NODE_PATTERN.fullmatch(node)
    if match is None or not match[1]:
        return None
    if command != " ".join(PYTEST_NODE_PREFIX) + " " + shlex.quote(node):
        return None
    return node


def command_check_admitted(check: Mapping[str, Any], *, allow_command_checks: bool) -> bool:
    """May this check execute? The flag decides gated types, except a machine-shaped pytest node."""
    check_type = check.get("type")
    if not command_execution_gated(check_type) or allow_command_checks:
        return True
    return (
        check_type == "command"
        and pytest_node_admission_enabled()
        and machine_shaped_pytest_node(check.get("command")) is not None
    )


# pytest's own exit codes for "the tests did not run" (docs: Exit codes). An assertion failure is 1;
# 2 is an interrupt or a collection/import error, 4 a usage error, 5 no tests collected. None of
# them says anything about the delivery, so a command check that ends in one is UNRUNNABLE, not FAIL.
PYTEST_UNRUNNABLE_EXITS = {
    2: "interrupted or collection error",
    4: "usage error",
    5: "no tests collected",
}


def _invokes_pytest(command: Any) -> bool:
    if not isinstance(command, str):
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv:
        return False
    launcher = Path(argv[0]).name
    if launcher in {"pytest", "py.test"}:
        return True
    # `python -m pytest ...` only: a later `-m pytest` is an argument to some other program
    # (`python3 -c '...' -m pytest` is not pytest).
    return launcher.startswith("python") and argv[1:3] == ["-m", "pytest"]


def pytest_unrunnable_exit(command: Any, returncode: Any) -> str | None:
    """`unrunnable: pytest exit N (...)` when a pytest command could not run its tests, else None."""
    meaning = PYTEST_UNRUNNABLE_EXITS.get(returncode) if type(returncode) is int else None
    if meaning is None or not _invokes_pytest(command):
        return None
    return f"unrunnable: pytest exit {returncode} ({meaning})"


BLOCKING_STATUSES = {"FAIL", "ERROR", "UNSAFE"}
INCOMPLETE_STATUSES = {"MISSING", "NEEDS_REVIEW", "SKIP"}
VERDICT_BY_GATE = {
    "PASS": "PASS_RUNTIME_AC",
    "FAIL": "FAIL_RUNTIME_AC",
    "NEEDS_REVIEW": "NEEDS_REVIEW_RUNTIME_AC",
}


def capture_evidence_contract(plan: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """Typed capture hook; runtime execution output is never retained here."""
    if plan.get("capture_hook") != "runtime_ac.named_test_capture":
        raise ValueError("plan does not target the runtime_ac capture hook")
    from capability_compiler import capture_named_test_evidence

    return capture_named_test_evidence(plan, result)


RUNTIME_AC_SCHEMA_EXAMPLE = {
    "verification": {
        "id": "course-progress-runtime-ac",
        "title": "Course progress runtime verification",
        "target": "owner/repo#123",
        "repo": "owner/repo",
        "goal": "Verify learners and instructors see accurate course progress.",
        "risk_level": "medium",
    },
    "runtime_context": {
        "worktree": ".",
        "serve_command": "npm run dev",
        "health_url": "http://localhost:3000/health",
        "base_ref": "origin/main",
        "browser_endpoint": None,
        "notes": ["Start the dev server before frontend checks."],
    },
    "acceptance_criteria": [
        {
            "id": "AC1",
            "statement": "Learners can see percent-complete progress on the course page.",
            "evidence_required": ["runtime_behavior", "test_output", "deliberate_break"],
            "checks": [
                {
                    "id": "AC1-FE",
                    "type": "frontend",
                    "name": "Course page progress text",
                    "url": "http://localhost:3000/courses/intro",
                    "assertions": ["text:Progress", "role:progressbar"],
                },
                {
                    "id": "AC1-TEST",
                    "type": "command",
                    "name": "Course progress tests",
                    "command": "pytest tests/test_course_progress.py",
                    # Use exit_nonzero for commands that must fail by design.
                    "expected": "exit_0",
                },
                {
                    "id": "AC1-BREAK",
                    "type": "deliberate_break",
                    "name": "Progress tests fail against base implementation",
                    "worktree": ".",
                    "base_ref": "origin/main",
                    "test_cmd": "pytest tests/test_course_progress.py",
                    "test_paths": ["tests/test_course_progress.py"],
                },
            ],
        },
        {
            "id": "AC2",
            "statement": "Instructor dashboard shows the same completion value.",
            "evidence_required": ["runtime_behavior"],
            "checks": [
                {
                    "id": "AC2-FE",
                    "type": "frontend",
                    "name": "Instructor dashboard progress",
                    "url": "http://localhost:3000/instructor/courses/intro",
                    "assertions": ["text:Completion", "text:75%"],
                }
            ],
        },
    ],
    "non_regression": [
        {"name": "Focused progress suite", "command": "pytest tests/test_course_progress.py"}
    ],
    "verdict_policy": {
        "require_runtime_evidence": True,
        "require_deliberate_break_for_tests": True,
        "fail_on_missing_checks": True,
        "required_check_ids": ["AC1-FE", "AC1-TEST", "AC1-BREAK", "AC2-FE"],
        "min_pass_ratio": 1.0,
    },
}


def _read_optional(path: str | Path | None) -> str:
    if not path:
        return ""
    return Path(path).read_text(encoding="utf-8")


def build_authoring_prompt(
    *,
    goal: str,
    repo: str | None = None,
    target: str | None = None,
    context: str = "",
    context_file: str | Path | None = None,
) -> str:
    """Return a prompt for an offloaded runtime-AC specification pass."""
    if not goal.strip():
        raise ValueError("goal must be non-empty")

    file_context = _read_optional(context_file)
    context_parts = [part.strip() for part in (context, file_context) if part and part.strip()]
    context_block = (
        "\n\nAdditional context:\n" + "\n\n".join(context_parts) if context_parts else ""
    )
    repo_block = f"\nRepository: {repo}" if repo else ""
    target_block = f"\nTarget: {target}" if target else ""
    schema = json.dumps(RUNTIME_AC_SCHEMA_EXAMPLE, indent=2)

    return f"""You are in the Orchestrator runtime acceptance-criteria verification lane.

Goal:
{goal.strip()}{repo_block}{target_block}{context_block}

Turn this into a structured runtime verification spec. The output must bind each
acceptance criterion to concrete evidence, not just list generic tests. Prefer
evidence types from this set when applicable: {", ".join(sorted(VALID_EVIDENCE_TYPES))}.

Return exactly one JSON object and no prose. The object must match this shape:

{schema}

Rules:
- verification.id must be a stable lowercase slug.
- Every acceptance criterion needs a unique id, a statement, evidence_required, and at least one check.
- Check types must be one of: command, frontend, deliberate_break, manual.
- Frontend checks use frontend_verify.py assertions: "text:<substring>" or "role:<role>[=<name>]".
- If browser launch may be sandbox-blocked, set runtime_context.browser_endpoint or a frontend
  check browser_endpoint to a Chrome/Chromium CDP URL such as http://127.0.0.1:9222.
- Command checks are review-before-run and must not include destructive git/gh/rm/sudo operations.
- Command expected may be exit_0, exit_nonzero, contains, regex, or manual_review; use
  exit_nonzero for a command that must fail by design, without a shell exit-code inverter.
- Deliberate-break checks must include test_cmd and test_paths for local_verify.py.
- Manual checks should be reserved for evidence that cannot be automated yet.
- verdict_policy.required_check_ids may reference only declared check ids.
- Do not include commands that create branches, commits, PRs, or merges; runtime execution is opt-in and guarded.
"""


def _is_nonempty_string(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _looks_like_slug(value: str) -> bool:
    return bool(re.fullmatch(r"[a-z0-9][a-z0-9-]*", value))


def _looks_like_id(value: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]*", value))


def _validate_string_list(value: Any, path: str, *, nonempty: bool) -> list[str]:
    errors: list[str] = []
    if not isinstance(value, list):
        return [f"{path} must be a list"]
    if nonempty and not value:
        errors.append(f"{path} must be a non-empty list")
    for idx, item in enumerate(value):
        if not _is_nonempty_string(item):
            errors.append(f"{path}[{idx}] must be a non-empty string")
    return errors


def _validate_required_mapping(obj: Any, path: str, required: Sequence[str]) -> list[str]:
    if not isinstance(obj, dict):
        return [f"{path} must be an object"]
    return [f"{path}.{key} is required" for key in required if key not in obj]


def _unsafe_command_reason(command: str) -> str | None:
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        return f"cannot be parsed safely: {exc}"
    if not tokens:
        return "must not be empty"

    lowered = [token.lower() for token in tokens]
    token_set = set(lowered)
    first = lowered[0]
    second = lowered[1] if len(lowered) > 1 else ""
    third = lowered[2] if len(lowered) > 2 else ""

    if first in {"rm", "sudo", "kill", "launchctl"}:
        return f"starts with destructive or host-mutating command {tokens[0]!r}"
    if first == "git" and second in MUTATING_GIT_SUBCOMMANDS:
        return f"uses mutating git subcommand {tokens[1]!r}"
    if first == "gh" and second == "pr" and third in MUTATING_GH_PR_SUBCOMMANDS:
        return f"uses mutating gh pr subcommand {tokens[2]!r}"
    if token_set & MUTATING_FLAGS:
        return f"uses mutating flag {sorted(token_set & MUTATING_FLAGS)[0]!r}"
    return None


def _command_review_warnings(command: str, path: str) -> list[str]:
    warnings = []
    for marker in SHELL_REVIEW_MARKERS:
        if marker in command:
            warnings.append(
                f"{path} contains shell marker {marker!r}; review carefully before running"
            )
            break
    for marker in SHELL_EXPANSION_MARKERS:
        if marker in command:
            warnings.append(
                f"{path} contains shell expansion marker {marker!r}; runtime execution uses shell=False"
            )
            break
    return warnings


def _evidence_for_check(check: dict[str, Any]) -> set[str]:
    check_type = check.get("type")
    if check_type == "frontend":
        return {"runtime_behavior"}
    if check_type == "deliberate_break":
        return {"test_output", "deliberate_break"}
    if check_type == "manual":
        return {"manual_review"}
    if check_type == "command":
        command = str(check.get("command", "")).lower()
        if any(
            marker in command
            for marker in ("pytest", " unittest", "npm test", "vitest", "playwright test")
        ):
            return {"test_output"}
        return {"command_output"}
    return set()


def _validate_check(check: Any, path: str, known_check_ids: set[str]) -> tuple[list[str], set[str]]:
    errors: list[str] = []
    evidence: set[str] = set()
    errors.extend(_validate_required_mapping(check, path, ("id", "type", "name")))
    if not isinstance(check, dict):
        return errors, evidence

    check_id = check.get("id")
    if not _is_nonempty_string(check_id):
        errors.append(f"{path}.id must be a non-empty string")
    elif not _looks_like_id(str(check_id or "").strip()):
        errors.append(
            f"{path}.id must start with a letter and contain only letters, numbers, dots, underscores, or hyphens"
        )
    elif check_id in known_check_ids:
        errors.append(f"{path}.id duplicates {check_id!r}")
    else:
        known_check_ids.add(str(check_id))

    check_type = check.get("type")
    if check_type not in VALID_CHECK_TYPES:
        errors.append(f"{path}.type must be one of {sorted(VALID_CHECK_TYPES)}")
        return errors, evidence
    if not _is_nonempty_string(check.get("name")):
        errors.append(f"{path}.name must be a non-empty string")

    if check_type == "command":
        errors.extend(_validate_required_mapping(check, path, ("command", "expected")))
        command = check.get("command")
        if not _is_nonempty_string(command):
            errors.append(f"{path}.command must be a non-empty string")
        else:
            unsafe = _unsafe_command_reason(str(command or ""))
            if unsafe:
                errors.append(f"{path}.command {unsafe}")
        expected = check.get("expected")
        if expected not in VALID_EXPECTED:
            errors.append(f"{path}.expected must be one of {sorted(VALID_EXPECTED)}")
        if expected == "contains" and not _is_nonempty_string(check.get("contains")):
            errors.append(f"{path}.contains is required when expected is contains")
        if expected == "regex" and not _is_nonempty_string(check.get("pattern")):
            errors.append(f"{path}.pattern is required when expected is regex")

    if check_type == "frontend":
        errors.extend(_validate_required_mapping(check, path, ("url", "assertions")))
        if not _is_nonempty_string(check.get("url")):
            errors.append(f"{path}.url must be a non-empty string")
        errors.extend(
            _validate_string_list(check.get("assertions"), f"{path}.assertions", nonempty=True)
        )
        for idx, assertion in enumerate(check.get("assertions") or []):
            if isinstance(assertion, str) and not assertion.startswith(("text:", "role:")):
                errors.append(f"{path}.assertions[{idx}] must start with 'text:' or 'role:'")
        for optional in ("click_text", "then_text", "screenshot", "browser_endpoint"):
            if (
                optional in check
                and check[optional] is not None
                and not isinstance(check[optional], str)
            ):
                errors.append(f"{path}.{optional} must be a string or null")

    if check_type == "deliberate_break":
        errors.extend(_validate_required_mapping(check, path, ("test_cmd", "test_paths")))
        test_cmd = check.get("test_cmd")
        if not _is_nonempty_string(test_cmd):
            errors.append(f"{path}.test_cmd must be a non-empty string")
        else:
            unsafe = _unsafe_command_reason(str(test_cmd or ""))
            if unsafe:
                errors.append(f"{path}.test_cmd {unsafe}")
        errors.extend(
            _validate_string_list(check.get("test_paths"), f"{path}.test_paths", nonempty=True)
        )
        for optional in ("worktree", "base_ref"):
            if (
                optional in check
                and check[optional] is not None
                and not isinstance(check[optional], str)
            ):
                errors.append(f"{path}.{optional} must be a string or null")

    if check_type == "manual":
        errors.extend(_validate_required_mapping(check, path, ("instructions",)))
        if not _is_nonempty_string(check.get("instructions")):
            errors.append(f"{path}.instructions must be a non-empty string")

    evidence |= _evidence_for_check(check)
    return errors, evidence


def validate_spec(spec: dict[str, Any]) -> list[str]:
    """Validate an agent-produced runtime AC specification."""
    errors: list[str] = []
    if not isinstance(spec, dict):
        return ["runtime AC spec must be a JSON object"]

    required_top = ("verification", "acceptance_criteria", "verdict_policy")
    errors.extend(_validate_required_mapping(spec, "spec", required_top))
    if errors:
        return errors

    meta = spec["verification"]
    errors.extend(
        _validate_required_mapping(meta, "verification", ("id", "title", "goal", "risk_level"))
    )
    if isinstance(meta, dict):
        verification_id = meta.get("id")
        if not _is_nonempty_string(verification_id):
            errors.append("verification.id must be a non-empty string")
        elif not _looks_like_slug(str(verification_id or "").strip()):
            errors.append("verification.id must be a lowercase slug")
        for key in ("title", "goal"):
            if not _is_nonempty_string(meta.get(key)):
                errors.append(f"verification.{key} must be a non-empty string")
        for key in ("target", "repo"):
            if key in meta and meta[key] is not None and not isinstance(meta[key], str):
                errors.append(f"verification.{key} must be a string or null")
        if meta.get("risk_level") not in VALID_RISK_LEVELS:
            errors.append(f"verification.risk_level must be one of {sorted(VALID_RISK_LEVELS)}")

    runtime_context = spec.get("runtime_context") or {}
    if not isinstance(runtime_context, dict):
        errors.append("runtime_context must be an object when present")
        runtime_context = {}
    for key in (
        "worktree",
        "serve_command",
        "health_url",
        "base_ref",
        "browser_endpoint",
        "python_interpreter",
    ):
        if (
            key in runtime_context
            and runtime_context[key] is not None
            and not isinstance(runtime_context[key], str)
        ):
            errors.append(f"runtime_context.{key} must be a string or null")
    errors.extend(
        _validate_string_list(
            runtime_context.get("notes", []), "runtime_context.notes", nonempty=False
        )
    )
    if _is_nonempty_string(runtime_context.get("serve_command")):
        unsafe = _unsafe_command_reason(runtime_context["serve_command"])
        if unsafe:
            errors.append(f"runtime_context.serve_command {unsafe}")

    criteria = spec["acceptance_criteria"]
    if not isinstance(criteria, list):
        errors.append("acceptance_criteria must be a list")
        criteria = []
    elif not criteria:
        errors.append("acceptance_criteria must be a non-empty list")

    known_ac_ids: set[str] = set()
    known_check_ids: set[str] = set()
    all_evidence: set[str] = set()
    has_deliberate_break = False
    for idx, criterion in enumerate(criteria):
        path = f"acceptance_criteria[{idx}]"
        errors.extend(
            _validate_required_mapping(
                criterion,
                path,
                ("id", "statement", "evidence_required", "checks"),
            )
        )
        if not isinstance(criterion, dict):
            continue
        ac_id = criterion.get("id")
        if not _is_nonempty_string(ac_id):
            errors.append(f"{path}.id must be a non-empty string")
        elif not _looks_like_id(str(ac_id or "").strip()):
            errors.append(
                f"{path}.id must start with a letter and contain only letters, numbers, dots, underscores, or hyphens"
            )
        elif ac_id in known_ac_ids:
            errors.append(f"{path}.id duplicates {ac_id!r}")
        else:
            known_ac_ids.add(str(ac_id))
        if not _is_nonempty_string(criterion.get("statement")):
            errors.append(f"{path}.statement must be a non-empty string")
        errors.extend(
            _validate_string_list(
                criterion.get("evidence_required"), f"{path}.evidence_required", nonempty=True
            )
        )
        checks = criterion.get("checks")
        if not isinstance(checks, list):
            errors.append(f"{path}.checks must be a list")
            continue
        if not checks:
            errors.append(f"{path}.checks must be a non-empty list")
        criterion_evidence: set[str] = set()
        for check_idx, check in enumerate(checks):
            check_errors, evidence = _validate_check(
                check, f"{path}.checks[{check_idx}]", known_check_ids
            )
            errors.extend(check_errors)
            criterion_evidence |= evidence
            all_evidence |= evidence
            if isinstance(check, dict) and check.get("type") == "deliberate_break":
                has_deliberate_break = True

        missing = sorted(
            set(criterion.get("evidence_required") or [])
            & VALID_EVIDENCE_TYPES - criterion_evidence
        )
        if missing:
            errors.append(f"{path}.checks do not provide required evidence types: {missing}")

    non_regression = spec.get("non_regression", [])
    if not isinstance(non_regression, list):
        errors.append("non_regression must be a list when present")
        non_regression = []
    for idx, entry in enumerate(non_regression):
        path = f"non_regression[{idx}]"
        if isinstance(entry, str):
            if not entry.strip():
                errors.append(f"{path} must be a non-empty string")
            elif _unsafe_command_reason(entry):
                errors.append(f"{path} command {_unsafe_command_reason(entry)}")
        elif isinstance(entry, dict):
            errors.extend(_validate_required_mapping(entry, path, ("name", "command")))
            if not _is_nonempty_string(entry.get("name")):
                errors.append(f"{path}.name must be a non-empty string")
            command = entry.get("command")
            if not _is_nonempty_string(command):
                errors.append(f"{path}.command must be a non-empty string")
            elif _unsafe_command_reason(str(command or "")):
                errors.append(f"{path}.command {_unsafe_command_reason(str(command or ''))}")
        else:
            errors.append(f"{path} must be a string command or object")

    policy = spec["verdict_policy"]
    errors.extend(
        _validate_required_mapping(
            policy,
            "verdict_policy",
            (
                "require_runtime_evidence",
                "require_deliberate_break_for_tests",
                "fail_on_missing_checks",
            ),
        )
    )
    if isinstance(policy, dict):
        for key in (
            "require_runtime_evidence",
            "require_deliberate_break_for_tests",
            "fail_on_missing_checks",
        ):
            if not isinstance(policy.get(key), bool):
                errors.append(f"verdict_policy.{key} must be a boolean")
        if policy.get("require_runtime_evidence") and "runtime_behavior" not in all_evidence:
            errors.append(
                "verdict_policy.require_runtime_evidence is true but no frontend/runtime check is present"
            )
        if policy.get("require_deliberate_break_for_tests") and not has_deliberate_break:
            errors.append(
                "verdict_policy.require_deliberate_break_for_tests is true but no deliberate_break check is present"
            )
        required_check_ids = policy.get("required_check_ids", [])
        errors.extend(
            _validate_string_list(
                required_check_ids, "verdict_policy.required_check_ids", nonempty=False
            )
        )
        for idx, check_id in enumerate(
            required_check_ids if isinstance(required_check_ids, list) else []
        ):
            if isinstance(check_id, str) and check_id not in known_check_ids:
                errors.append(
                    f"verdict_policy.required_check_ids[{idx}] references unknown check id {check_id!r}"
                )
        if "min_pass_ratio" in policy:
            ratio = policy["min_pass_ratio"]
            if not isinstance(ratio, (int, float)) or isinstance(ratio, bool):
                errors.append("verdict_policy.min_pass_ratio must be a number")
            elif not 0.0 <= float(ratio) <= 1.0:
                errors.append("verdict_policy.min_pass_ratio must be between 0.0 and 1.0")

    return errors


def parse_spec_json(content: str) -> dict[str, Any]:
    """Parse spec JSON, accepting one optional Markdown code fence."""
    stripped = content.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        stripped = "\n".join(lines).strip()
    parsed = json.loads(stripped)
    if not isinstance(parsed, dict):
        raise ValueError("runtime AC spec JSON must decode to an object")
    return parsed


def _quote_args(parts: Sequence[str]) -> str:
    return " ".join(shlex.quote(str(part)) for part in parts)


def _frontend_command(check: dict[str, Any], runtime_context: dict[str, Any] | None = None) -> str:
    parts = ["python3", "-B", str(ORCH_DIR / "frontend_verify.py"), "--url", check["url"]]
    for assertion in check.get("assertions") or []:
        parts.extend(["--assert", assertion])
    if check.get("click_text"):
        parts.extend(["--click-text", check["click_text"]])
    if check.get("then_text"):
        parts.extend(["--then-text", check["then_text"]])
    if check.get("screenshot"):
        parts.extend(["--screenshot", check["screenshot"]])
    browser_endpoint = check.get("browser_endpoint") or (runtime_context or {}).get(
        "browser_endpoint"
    )
    if browser_endpoint:
        parts.extend(["--browser-endpoint", browser_endpoint])
    return _quote_args(parts)


def _local_verify_command(check: dict[str, Any], runtime_context: dict[str, Any]) -> str:
    worktree = check.get("worktree") or runtime_context.get("worktree") or "."
    base_ref = check.get("base_ref") or runtime_context.get("base_ref") or "HEAD"
    parts = [
        "python3",
        "-B",
        str(ORCH_DIR / "local_verify.py"),
        "--worktree",
        worktree,
        "--base-ref",
        base_ref,
        "--test-cmd",
        shlex.join(
            _pytest_without_coverage(
                _repository_python(
                    shlex.split(check["test_cmd"]), runtime_context.get("python_interpreter")
                )
            )
        ),
    ]
    for path in check.get("test_paths") or []:
        parts.extend(["--test-path", path])
    return _quote_args(parts)


def _non_regression_command(entry: str | dict[str, Any], idx: int) -> dict[str, Any]:
    if isinstance(entry, str):
        return {"id": f"NR{idx + 1}", "name": f"Non-regression check {idx + 1}", "command": entry}
    return {
        "id": entry.get("id") or f"NR{idx + 1}",
        "name": entry["name"],
        "command": entry["command"],
    }


def build_dry_run_plan(spec: dict[str, Any]) -> dict[str, Any]:
    """Return a dry-run verification plan without executing external commands."""
    errors = validate_spec(spec)
    if errors:
        raise ValueError("invalid runtime AC spec: " + "; ".join(errors))

    meta = spec["verification"]
    runtime_context = spec.get("runtime_context") or {}
    planned_checks: list[dict[str, Any]] = []
    warnings: list[str] = []
    evidence_matrix: dict[str, Any] = {}

    if runtime_context.get("serve_command"):
        server_id = "runtime:start-server"
        planned_checks.append(
            {
                "id": server_id,
                "type": "runtime_context",
                "name": "Start runtime server",
                "command": runtime_context["serve_command"],
                "health_url": runtime_context.get("health_url"),
                "review_before_run": True,
                "mutates_repos": False,
                "manual_stop_required": True,
                "supports_acceptance_criteria": [
                    criterion["id"] for criterion in spec["acceptance_criteria"]
                ],
            }
        )
        warnings.extend(
            _command_review_warnings(
                runtime_context["serve_command"], "runtime_context.serve_command"
            )
        )

    for criterion in spec["acceptance_criteria"]:
        ac_id = criterion["id"]
        provided_evidence: set[str] = set()
        check_ids: list[str] = []
        for check in criterion["checks"]:
            check_type = check["type"]
            check_ids.append(check["id"])
            provided_evidence |= _evidence_for_check(check)
            planned = {
                "id": check["id"],
                "acceptance_criterion": ac_id,
                "type": check_type,
                "name": check["name"],
                "review_before_run": True,
                "mutates_repos": False,
                "evidence": sorted(_evidence_for_check(check)),
            }
            if check_type == "frontend":
                planned["command"] = _frontend_command(check, runtime_context)
                planned["url"] = check["url"]
            elif check_type == "command":
                planned["command"] = check["command"]
                planned["expected"] = check["expected"]
                if "contains" in check:
                    planned["contains"] = check["contains"]
                if "pattern" in check:
                    planned["pattern"] = check["pattern"]
                warnings.extend(
                    _command_review_warnings(check["command"], f"{ac_id}.{check['id']}.command")
                )
            elif check_type == "deliberate_break":
                planned["command"] = _local_verify_command(check, runtime_context)
                planned["test_cmd"] = check["test_cmd"]
                planned["verdicts"] = ["PASS", "FAIL_BROKEN", "FAIL_HOLLOW", "ERROR"]
            elif check_type == "manual":
                planned["instructions"] = check["instructions"]
                planned["command"] = None
            planned_checks.append(planned)

        required = set(criterion["evidence_required"])
        missing_known = sorted((required & VALID_EVIDENCE_TYPES) - provided_evidence)
        evidence_matrix[ac_id] = {
            "statement": criterion["statement"],
            "required": sorted(required),
            "provided": sorted(provided_evidence),
            "missing_known": missing_known,
            "check_ids": check_ids,
        }
        if missing_known:
            warnings.append(f"{ac_id} is missing evidence types {missing_known}")

    non_regression: list[dict[str, Any]] = []
    for idx, entry in enumerate(spec.get("non_regression") or []):
        command_entry = _non_regression_command(entry, idx)
        non_regression.append(
            {
                **command_entry,
                "type": "non_regression",
                "review_before_run": True,
                "mutates_repos": False,
            }
        )
        warnings.extend(
            _command_review_warnings(command_entry["command"], f"non_regression[{idx}].command")
        )

    return {
        "verification_id": meta["id"],
        "title": meta["title"],
        "target": meta.get("target"),
        "repo": meta.get("repo"),
        "goal": meta["goal"],
        "risk_level": meta["risk_level"],
        "runtime_context": {
            "worktree": runtime_context.get("worktree") or ".",
            "serve_command": runtime_context.get("serve_command"),
            "health_url": runtime_context.get("health_url"),
            "base_ref": runtime_context.get("base_ref") or "HEAD",
            "browser_endpoint": runtime_context.get("browser_endpoint"),
            "python_interpreter": runtime_context.get("python_interpreter"),
            "notes": runtime_context.get("notes") or [],
        },
        "acceptance_criteria": [
            {
                "id": criterion["id"],
                "statement": criterion["statement"],
                "evidence_required": criterion["evidence_required"],
                "check_ids": [check["id"] for check in criterion["checks"]],
            }
            for criterion in spec["acceptance_criteria"]
        ],
        "evidence_matrix": evidence_matrix,
        "planned_checks": planned_checks,
        "non_regression": non_regression,
        "warnings": warnings,
        "verdict_policy": {
            **spec["verdict_policy"],
            "advisory_only": True,
            "verdict_readiness": "needs_review" if warnings else "ready_to_review",
        },
        "execution_policy": {
            "auto_run": False,
            "auto_merge_blocking": False,
            "review_before_run": True,
            "notes": [
                "Dry-run only: no project command is executed by runtime_ac.py.",
                "Run planned checks only after reviewing commands and confirming the app/runtime context.",
                "Use --run with --confirm-run, or --results with external evidence, to produce a gate verdict.",
            ],
        },
    }


def format_plan_text(plan: dict[str, Any], *, emit_commands: bool = False) -> str:
    lines = [
        f"Runtime AC verification plan: {plan['title']} ({plan['verification_id']})",
        f"Target: {plan.get('target') or '(none)'}",
        f"Readiness: {plan['verdict_policy']['verdict_readiness']}",
        f"Acceptance criteria: {len(plan['acceptance_criteria'])}",
        f"Planned checks: {len(plan['planned_checks'])}",
    ]
    if plan["warnings"]:
        lines.append("Warnings:")
        lines.extend(f"- {warning}" for warning in plan["warnings"])
    if emit_commands:
        lines.append("Commands:")
        for check in plan["planned_checks"]:
            if check.get("command"):
                lines.append(f"- [{check['id']}] {check['command']}")
        for check in plan["non_regression"]:
            lines.append(f"- [{check['id']}] {check['command']}")
    return "\n".join(lines)


def _tail(text: str, limit: int = TAIL_CHARS) -> str:
    return text[-limit:] if len(text) > limit else text


def _has_shell_marker(command: str) -> bool:
    return any(marker in command for marker in SHELL_REVIEW_MARKERS)


def _criterion_check_ids(spec: dict[str, Any]) -> dict[str, list[str]]:
    return {
        criterion["id"]: [check["id"] for check in criterion["checks"]]
        for criterion in spec["acceptance_criteria"]
    }


def _all_ac_check_ids(spec: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for ids in _criterion_check_ids(spec).values():
        out.extend(ids)
    return out


def _coerce_result_doc(result_doc: dict[str, Any] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    if isinstance(result_doc, list):
        return result_doc
    if isinstance(result_doc, dict):
        for key in ("check_results", "results"):
            value = result_doc.get(key)
            if isinstance(value, list):
                return value
    raise ValueError("result JSON must be a list or object with check_results/results")


def evaluate_results(
    spec: dict[str, Any], result_doc: dict[str, Any] | list[dict[str, Any]]
) -> dict[str, Any]:
    """Map check results back to ACs and return PASS/FAIL/NEEDS_REVIEW.

    Result rows must include `{id, status}`. Recognized statuses are PASS, FAIL,
    ERROR, UNSAFE, SKIP, MISSING, NEEDS_REVIEW. Unknown statuses are treated as
    NEEDS_REVIEW so an external collector cannot accidentally pass the gate with
    a novel label.
    """
    errors = validate_spec(spec)
    if errors:
        raise ValueError("invalid runtime AC spec: " + "; ".join(errors))

    results = _coerce_result_doc(result_doc)
    by_id: dict[str, dict[str, Any]] = {}
    duplicates: list[str] = []
    for idx, result in enumerate(results):
        if not isinstance(result, dict):
            raise ValueError(f"result[{idx}] must be an object")
        check_id = result.get("id")
        if not _is_nonempty_string(check_id):
            raise ValueError(f"result[{idx}].id must be a non-empty string")
        if check_id in by_id:
            duplicates.append(check_id)
        status = str(result.get("status") or "NEEDS_REVIEW").upper()
        if status not in BLOCKING_STATUSES | INCOMPLETE_STATUSES | {"PASS"}:
            status = "NEEDS_REVIEW"
        by_id[str(check_id)] = {**result, "status": status}
    if duplicates:
        raise ValueError(f"duplicate result ids: {sorted(set(duplicates))}")

    policy = spec["verdict_policy"]
    required_ids = set(policy.get("required_check_ids") or _all_ac_check_ids(spec))
    fail_on_missing = bool(policy.get("fail_on_missing_checks"))
    criterion_summaries: list[dict[str, Any]] = []
    blocking: list[dict[str, Any]] = []
    needs_review: list[dict[str, Any]] = []
    passed_checks = 0
    counted_checks = 0

    for criterion in spec["acceptance_criteria"]:
        ac_id = criterion["id"]
        check_summaries = []
        ac_status = "PASS"
        for check in criterion["checks"]:
            check_id = check["id"]
            required = check_id in required_ids
            found = by_id.get(str(check_id))
            if found is None:
                status = "MISSING"
                result = {"id": check_id, "status": status, "reason": "no result supplied"}
            else:
                result = found
                status = result["status"]

            counted_checks += 1
            if status == "PASS":
                passed_checks += 1
            if status in BLOCKING_STATUSES or (
                required and status in {"MISSING", "SKIP"} and fail_on_missing
            ):
                ac_status = "FAIL"
                blocking.append(
                    {
                        "ac_id": ac_id,
                        "check_id": check_id,
                        "status": status,
                        "reason": result.get("reason") or result.get("error"),
                    }
                )
            elif status in INCOMPLETE_STATUSES and ac_status != "FAIL":
                ac_status = "NEEDS_REVIEW"
                needs_review.append(
                    {
                        "ac_id": ac_id,
                        "check_id": check_id,
                        "status": status,
                        "reason": result.get("reason") or result.get("error"),
                    }
                )
            check_summaries.append(
                {
                    "id": check_id,
                    "type": check["type"],
                    "required": required,
                    "status": status,
                    "reason": result.get("reason") or result.get("error"),
                }
            )

        criterion_summaries.append(
            {
                "id": ac_id,
                "statement": criterion["statement"],
                "status": ac_status,
                "checks": check_summaries,
            }
        )

    for result in results:
        if str(result.get("type")) == "non_regression":
            status = str(result.get("status") or "NEEDS_REVIEW").upper()
            if status != "PASS":
                blocking.append(
                    {
                        "check_id": result.get("id"),
                        "status": status,
                        "reason": result.get("reason") or result.get("error"),
                    }
                )

    pass_ratio = (passed_checks / counted_checks) if counted_checks else 0.0
    min_ratio = float(policy.get("min_pass_ratio", 1.0))
    if pass_ratio < min_ratio:
        ratio_gap = {
            "status": "NEEDS_REVIEW" if needs_review and not blocking else "FAIL",
            "reason": f"pass ratio {pass_ratio:.3f} is below required {min_ratio:.3f}",
        }
        if ratio_gap["status"] == "NEEDS_REVIEW":
            needs_review.append(ratio_gap)
        else:
            blocking.append(ratio_gap)

    if blocking:
        verdict = "FAIL"
    elif needs_review:
        verdict = "NEEDS_REVIEW"
    else:
        verdict = "PASS"

    return {
        "verification_id": spec["verification"]["id"],
        "target": spec["verification"].get("target"),
        "verdict": verdict,
        "verifier_verdict": VERDICT_BY_GATE[verdict],
        "pass_ratio": round(pass_ratio, 4),
        "required_check_ids": sorted(required_ids),
        "criteria": criterion_summaries,
        "blocking": blocking,
        "needs_review": needs_review,
        "result_count": len(results),
    }


def record_gate_verdict(run_id: str, gate: dict[str, Any]) -> dict[str, Any]:
    verifier_verdict = gate.get("verifier_verdict") or VERDICT_BY_GATE.get(
        gate.get("verdict") or "NEEDS_REVIEW_RUNTIME_AC", "NEEDS_REVIEW_RUNTIME_AC"
    )
    feedback.record_outcome(
        run_id,
        verifier_verdict=verifier_verdict,
        notes=f"runtime_ac: {verifier_verdict} - {gate.get('verdict')} for {gate.get('verification_id')}",
    )
    feedback.record_completion_event(
        run_id,
        event_type="verification",
        phase="verification",
        producer="runtime_ac",
        status=gate.get("verdict"),
        payload={
            "acceptance_gate_ids": [gate.get("verification_id") or "runtime-ac"],
            "test_ids": gate.get("required_check_ids") or [],
            "result_hashes": [feedback._completion_hash(gate)],
            "verification": {
                "verifier_verdict": verifier_verdict,
                "verifier_ids": ["runtime_ac"],
                "result_hashes": {"gate": feedback._completion_hash(gate)},
            },
        },
    )
    return {"run_id": run_id, "verifier_verdict": verifier_verdict, "recorded": True}


def _hollow_carry_condition(payload: dict[str, Any]) -> bool:
    """Should a PASSING deliberate-break check still carry local_verify's reason?

    True when the per-node picture is not clean: named hollow nodes, or a per-node verdict that is
    anything other than PASS (it could not attribute, and said why). A payload with no per-node
    fields at all -- an older local_verify -- is treated as clean, so the pre-2026-08-24 behaviour
    is unchanged for it.
    """
    node_verdict = payload.get("node_verdict")
    return bool(payload.get("hollow_nodes")) or (
        node_verdict is not None and node_verdict != "PASS"
    )


MAX_HOLLOW_NODES = 20


def bounded_deliberate_break_result(payload: Any) -> dict[str, Any] | None:
    """Only downstream grading evidence, not the full path-heavy verifier JSON."""
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("verdict"), str)
        or payload.get("verdict")
        not in {
            "PASS",
            "FAIL_BROKEN",
            "FAIL_HOLLOW",
            "ERROR",
            # local_verify's applicability verdict (2026-12-12): no behavioural source file changed.
            "NOT_APPLICABLE",
        }
    ):
        return None
    error = payload.get("error")
    green = payload.get("green", {})
    if error is not None and not isinstance(error, str):
        return None
    if not isinstance(green, dict):
        return None
    code = green.get("returncode")
    if code is not None and type(code) is not int:
        return None
    streams = {key: green.get(key, "") for key in ("stdout_tail", "stderr_tail")}
    if not all(isinstance(value, str) for value in streams.values()):
        return None
    bounded = {
        "verdict": payload["verdict"],
        "error": _tail(error) if error is not None else None,
        "green": {"returncode": code, **{key: _tail(value) for key, value in streams.items()}},
    }
    # The per-node finding, bounded, when the verifier produced one (2026-12-12): the closer:repair
    # brief names the hollow tests (break_premerge.repair_block), and the reason carries five at most.
    nodes = payload.get("hollow_nodes")
    if isinstance(nodes, list) and all(isinstance(n, str) for n in nodes):
        bounded["hollow_nodes"] = [n[:300] for n in nodes[:MAX_HOLLOW_NODES]]
        if "hollow_nodes_total" in payload:
            total = payload["hollow_nodes_total"]
            if type(total) is not int or not (
                total == len(nodes) or (len(nodes) == MAX_HOLLOW_NODES and total > len(nodes))
            ):
                return None
            bounded["hollow_nodes_total"] = total
        else:
            bounded["hollow_nodes_total"] = len(nodes)
    if isinstance(payload.get("node_verdict"), str):
        bounded["node_verdict"] = payload["node_verdict"][:40]
    return bounded


def _completed_result(
    check: dict[str, Any], completed: subprocess.CompletedProcess[str], duration_s: float
) -> dict[str, Any]:
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    combined = stdout + "\n" + stderr
    status = "PASS" if completed.returncode == 0 else "FAIL"
    reason = None
    verifier_result = None

    if check.get("type") == "frontend":
        try:
            parsed = json.loads(stdout or "{}")
        except Exception:
            parsed = None
        status = "PASS" if isinstance(parsed, dict) and parsed.get("ok") else "FAIL"
        reason = (
            None
            if status == "PASS"
            else (
                (parsed or {}).get("error")
                if isinstance(parsed, dict)
                else "frontend verifier output was not JSON"
            )
        )
    elif check.get("type") == "deliberate_break":
        try:
            parsed = json.loads(stdout or "{}")
        except Exception:
            parsed = None
        payload = parsed if isinstance(parsed, dict) else {}
        verifier_result = bounded_deliberate_break_result(payload)
        verdict = payload.get("verdict")
        status = (
            "PASS"
            if verdict in ("PASS", "NOT_APPLICABLE")
            and type(completed.returncode) is int
            and completed.returncode == 0
            and verifier_result is not None
            and not verifier_result["error"]
            and verifier_result["green"]["returncode"] in (None, 0)
            else "FAIL"
        )
        if status == "PASS":
            # A PASS HERE IS NOT ALWAYS SILENT, and dropping the reason threw away the one thing
            # this check exists to establish. local_verify's rolled-up `verdict` grades the whole
            # test COMMAND, so it says PASS as soon as ONE candidate test fails against the base --
            # its per-node pass is what names the tautologies that rode along on that one test, and
            # what says so when it could not attribute at all. Carry the reason whenever the
            # per-node picture is not clean; stay silent on a genuinely clean PASS so this does not
            # become constant noise.
            # SAFE BY CONSTRUCTION: `evaluate_results` computes every verdict from `status` alone
            # and treats `reason` as explanatory text, so a reason on a PASS cannot flip a gate.
            reason = (
                payload.get("reason")
                if verdict == "NOT_APPLICABLE" or _hollow_carry_condition(payload)
                else None
            )
        else:
            reason = (
                payload.get("reason") or payload.get("error") or f"local_verify verdict {verdict!r}"
            )
            if verdict in (None, "ERROR"):
                # local_verify's ERROR means it could not perform the comparison (no test paths,
                # base extraction failed, a non-test failure); no verdict means its output was not
                # read. Neither is a finding about the tests, so the row is ERROR, never FAIL: still
                # blocking for the enforcing gate, and unrunnable for the advisory shadow and the
                # post-merge recheck, which read ERROR that way. FAIL_HOLLOW and FAIL_BROKEN stay FAIL.
                status = "ERROR"
    elif check.get("type") == "command":
        expected = check.get("expected") or "exit_0"
        unrunnable = pytest_unrunnable_exit(check.get("command"), completed.returncode)
        if unrunnable and expected != "exit_nonzero":
            # Could not run is not FAIL: the gate reads NEEDS_REVIEW, never a delivery verdict.
            status, reason = "NEEDS_REVIEW", unrunnable
        elif expected == "exit_0":
            status = "PASS" if completed.returncode == 0 else "FAIL"
        elif expected == "exit_nonzero":
            status = "PASS" if completed.returncode != 0 else "FAIL"
            if status == "FAIL":
                reason = "expected a nonzero exit; command exited 0"
        elif expected == "contains":
            needle = check.get("contains") or ""
            if completed.returncode != 0:
                status = "FAIL"
                reason = f"command exited {completed.returncode}"
            else:
                status = "PASS" if needle in combined else "FAIL"
                reason = None if status == "PASS" else f"expected output to contain {needle!r}"
        elif expected == "regex":
            pattern = check.get("pattern") or ""
            if completed.returncode != 0:
                status = "FAIL"
                reason = f"command exited {completed.returncode}"
            else:
                status = "PASS" if re.search(pattern, combined) else "FAIL"
                reason = None if status == "PASS" else f"expected output to match {pattern!r}"
        elif expected == "manual_review":
            status = "NEEDS_REVIEW" if completed.returncode == 0 else "FAIL"
            reason = "command output requires manual review" if completed.returncode == 0 else None
    elif check.get("type") == "non_regression":
        status = "PASS" if completed.returncode == 0 else "FAIL"

    if reason is None and status == "FAIL":
        reason = f"command exited {completed.returncode}"
    return {
        "id": check["id"],
        "type": check.get("type"),
        "status": status,
        "reason": reason,
        "command": check.get("command"),
        "returncode": completed.returncode,
        "duration_s": round(duration_s, 3),
        "stdout_tail": _tail(stdout),
        "stderr_tail": _tail(stderr),
        **(
            {"deliberate_break_result": verifier_result}
            if check.get("type") == "deliberate_break"
            else {}
        ),
    }


def _repository_python(argv: list[str], interpreter: str | None) -> list[str]:
    """Bind Python launchers, including pytest console scripts, to the checkout."""
    if not interpreter or not argv:
        return argv
    name = Path(argv[0]).name
    if re.fullmatch(r"python(?:\d+(?:\.\d+)*)?(?:\.exe)?", name):
        return [interpreter, *argv[1:]]
    if name in {"pytest", "pytest.exe"}:
        return [interpreter, "-m", "pytest", *argv[1:]]
    return argv


# THE CHILD'S OPEN-FILE LIMIT (2026-12-13). A named test runs here to answer "does it pass as CI
# runs it", but the child inherited the scheduler's limit: launchd gives the tick a soft limit of
# 256 open files, where GitHub's Linux runners give 65536. Orchestrator #1400's merge held 186 Brain
# handles in tests/test_triage_shadow.py (the `_conn` leak #1768 fixed), so the first run of that
# file died on `[Errno 24] Too many open files` and the post-merge recheck recorded UNRUNNABLE
# `incomplete`, which is never rechecked. Under CI's limit the same file passed 168 of 168 (#557
# went the same way on 2026-11-07). The child's SOFT limit is raised to CI's, never lowered, and
# never above the hard limit. The sweep's own limit is untouched, so a leak in the sweep still
# fails loudly. `ORCH_RUNTIME_AC_CHILD_NOFILE=0` inherits the scheduler's limit unchanged.
CHILD_NOFILE_ENV = "ORCH_RUNTIME_AC_CHILD_NOFILE"
CHILD_NOFILE_CI = 65536
# A trampoline, not `preexec_fn`, which can deadlock a parent that has threads. It runs in the
# child, raises its soft limit as far as the system allows, then execs the real command.
_NOFILE_TRAMPOLINE = (
    "import os,resource,sys\n"
    "want=int(sys.argv[1])\n"
    "soft,hard=resource.getrlimit(resource.RLIMIT_NOFILE)\n"
    "cap=want if hard==resource.RLIM_INFINITY else min(want,hard)\n"
    "for value in (cap,10240,4096):\n"
    "    if value<=soft: break\n"
    "    try:\n"
    "        resource.setrlimit(resource.RLIMIT_NOFILE,(value,hard)); break\n"
    "    except (OSError,ValueError): pass\n"
    "os.execvp(sys.argv[2],sys.argv[2:])\n"
)


def _child_nofile(env: Mapping[str, str] | None = None) -> int:
    """The soft open-file limit a test child gets: CI's, unless the switch says inherit (0)."""
    raw = str((os.environ if env is None else env).get(CHILD_NOFILE_ENV, "") or "").strip()
    try:
        return max(0, int(raw)) if raw else CHILD_NOFILE_CI
    except ValueError:
        return CHILD_NOFILE_CI


def _with_child_nofile(argv: list[str], env: Mapping[str, str] | None = None) -> list[str]:
    want = _child_nofile(env)
    if not argv or want <= 0:
        return argv
    # A command that cannot be found stays unwrapped, so it still fails in the parent as before
    # (FileNotFoundError -> an ERROR row), not as an exit status from inside the trampoline.
    path = (os.environ if env is None else env).get("PATH")
    if shutil.which(argv[0], path=path) is None:
        return argv
    return [sys.executable, "-c", _NOFILE_TRAMPOLINE, str(want), *argv]


def _run_command_check(
    check: dict[str, Any],
    *,
    cwd: Path,
    timeout: int,
    python_interpreter: str | None = None,
    propagate_errnos: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    started = time.time()
    argv = _repository_python(shlex.split(check["command"]), python_interpreter)
    normalized = _pytest_without_coverage(argv)
    run_env = os.environ.copy()
    if python_interpreter:
        # Children launched by name must select the same venv as sys.executable.
        # Discard scheduler import paths so they cannot mask a missing repo dependency.
        run_env["PATH"] = (
            str(Path(python_interpreter).parent) + os.pathsep + run_env.get("PATH", "")
        )
        run_env["VIRTUAL_ENV"] = str(Path(python_interpreter).parent.parent)
        run_env.pop("PYTHONHOME", None)
        # Keep these relative: local_verify also runs the tests in an extracted
        # base tree, whose imports must come from that tree rather than the merge.
        run_env["PYTHONPATH"] = os.pathsep.join(("src", "."))
    if normalized != argv or _is_pytest(argv):
        run_env["PYTEST_ADDOPTS"] = shlex.join(
            _strip_coverage_options(shlex.split(run_env.get("PYTEST_ADDOPTS", "")))
        )
        argv = normalized
    try:
        completed = subprocess.run(
            _with_child_nofile(argv, run_env),
            cwd=str(cwd),
            env=run_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return {
            "id": check["id"],
            "type": check.get("type"),
            "status": "ERROR",
            "reason": f"timed out after {timeout}s",
            "command": check.get("command"),
            "interpreter": python_interpreter,
            "duration_s": round(time.time() - started, 3),
            "stdout_tail": _tail((exc.stdout or "") if isinstance(exc.stdout, str) else ""),
            "stderr_tail": _tail((exc.stderr or "") if isinstance(exc.stderr, str) else ""),
        }
    except Exception as exc:
        if isinstance(exc, OSError) and exc.errno in propagate_errnos:
            raise
        return {
            "id": check["id"],
            "type": check.get("type"),
            "status": "ERROR",
            "reason": str(exc),
            "command": check.get("command"),
            "interpreter": python_interpreter,
            "duration_s": round(time.time() - started, 3),
            "stdout_tail": "",
            "stderr_tail": "",
        }
    result = _completed_result(
        {**check, "command": shlex.join(argv)}, completed, time.time() - started
    )
    result["interpreter"] = python_interpreter
    return result


def _is_pytest(argv: list[str]) -> bool:
    return bool(argv) and (
        Path(argv[0]).name in {"pytest", "pytest.exe"}
        or (
            len(argv) > 2
            and argv[1:3] == ["-m", "pytest"]
            and Path(argv[0]).name.startswith("python")
        )
    )


def _strip_coverage_options(argv: list[str]) -> list[str]:
    result = []
    skip_value = False
    for arg in argv:
        if skip_value:
            skip_value = False
            if not arg.startswith("-"):
                continue
        if arg in {"--cov", "--cov-report", "--cov-fail-under", "--cov-config", "--cov-context"}:
            skip_value = True
        elif arg.startswith("--cov") or arg in {"--no-cov", "--no-cov-on-fail"}:
            continue
        else:
            result.append(arg)
    return result


def _pytest_without_coverage(argv: list[str]) -> list[str]:
    if not _is_pytest(argv):
        return argv
    result = _strip_coverage_options(argv)
    offset = 3 if result[1:3] == ["-m", "pytest"] else 1
    return result[:offset] + ["-p", "no:cov", "-o", "addopts="] + result[offset:]


# Every field `_run_command_check` and `_completed_result` read besides `id`: two checks equal on
# all of them execute and grade identically.
_SAME_EXECUTION_FIELDS = ("type", "command", "expected", "contains", "pattern")


def _planned_checks_for_run(
    plan: dict[str, Any], check_ids: set[str] | None
) -> list[dict[str, Any]]:
    checks = [check for check in plan["planned_checks"] if check.get("type") != "runtime_context"]
    checks.extend(plan.get("non_regression") or [])
    if check_ids is None:
        return checks
    return [check for check in checks if check.get("id") in check_ids]


def run_verification(
    spec: dict[str, Any],
    *,
    confirm_run: bool = False,
    allow_command_checks: bool = False,
    timeout: int = 120,
    check_ids: Sequence[str] | None = None,
    propagate_errnos: frozenset[int] = frozenset(),
) -> dict[str, Any]:
    """Run selected checks, letting callers opt in to handling specific OS errors."""
    if not confirm_run:
        raise ValueError("--confirm-run is required before runtime_ac.py executes any check")

    plan = build_dry_run_plan(spec)
    cwd = Path(plan["runtime_context"]["worktree"]).resolve()
    python_interpreter = plan["runtime_context"].get("python_interpreter")
    selected = set(check_ids) if check_ids else None
    results: list[dict[str, Any]] = []
    # One execution per distinct command in a run. Execution and grading read only these fields, so
    # a second check equal on all of them gets the first one's result under its own id: 102 of 243
    # command rows in 30 days of gate events repeated a command already run in the same execution,
    # none with a different result, and a Counter_Risk spec ran one 120 s-timeout file four times a
    # head. A confirmation rerun is its own call to this function, so it still runs again.
    ran: dict[tuple, dict[str, Any]] = {}
    for check in _planned_checks_for_run(plan, selected):
        check_type = check.get("type")
        if check_type == "manual":
            results.append(
                {
                    "id": check["id"],
                    "type": check_type,
                    "status": "NEEDS_REVIEW",
                    "reason": "manual evidence must be supplied externally",
                }
            )
            continue
        # See ORCH-ANCHOR: runtime-ac-command-exec-gate for which types this holds, and why
        # deliberate_break is not one of them.
        if not command_check_admitted(check, allow_command_checks=allow_command_checks):
            results.append(
                {
                    "id": check["id"],
                    "type": check_type,
                    "status": "SKIP",
                    "reason": "--allow-command-checks is required for command/non_regression checks",
                    "command": check.get("command"),
                }
            )
            continue
        command = check.get("command")
        if not _is_nonempty_string(command):
            results.append(
                {
                    "id": check["id"],
                    "type": check_type,
                    "status": "ERROR",
                    "reason": "no command to run",
                }
            )
            continue
        shell_candidate = ""
        if check_type in {"command", "non_regression"}:
            shell_candidate = str(command or "")
        elif check_type == "deliberate_break":
            shell_candidate = check.get("test_cmd") or ""
        if shell_candidate and _has_shell_marker(shell_candidate):
            results.append(
                {
                    "id": check["id"],
                    "type": check_type,
                    "status": "UNSAFE",
                    "reason": "command contains shell control markers; shell execution is not supported by this runner",
                    "command": command,
                }
            )
            continue
        # repr: a spec may carry an unused list-valued field (`pattern: []` on a contains check),
        # which must not make the key unhashable and stop a run that used to work.
        key = tuple(repr(check.get(field)) for field in _SAME_EXECUTION_FIELDS)
        if key in ran:
            results.append({**ran[key], "id": check["id"], "same_run_as": ran[key]["id"]})
            continue
        row = _run_command_check(
            check,
            cwd=cwd,
            timeout=timeout,
            python_interpreter=python_interpreter,
            propagate_errnos=propagate_errnos,
        )
        ran[key] = row
        results.append(row)

    gate = evaluate_results(spec, {"check_results": results})
    return {
        "verification_id": plan["verification_id"],
        "target": plan.get("target"),
        "generated_at": int(time.time()),
        "confirmed_run": True,
        "allow_command_checks": allow_command_checks,
        "timeout": timeout,
        "interpreter": python_interpreter,
        "check_results": results,
        "gate": gate,
    }


def _valid_spec() -> dict[str, Any]:
    return json.loads(json.dumps(RUNTIME_AC_SCHEMA_EXAMPLE))


_ISSUE_TEST_NODE_PATTERN = re.compile(
    r"(?<![\w/])(?:(tests/[\w./-]+\.py)(::[\w:]+(?:\[[^\]\n`]*\])?)?"
    r"|(::(?:\w+::)*test_[\w:]+(?:\[[^\]\n`]*\])?))(?![\w:\[\]])"
)


# A test the issue names beside a bare file path IS the node it means (2026-12-18). Counter_Risk#1315
# asked for "pytest tests/pipeline/test_run_pipeline.py -k test_weekly_review_..." to "finish in
# under two minutes"; authoring kept only the path, and the whole 171-test file timed out at 120 s on
# every shadow head (all 20 timed-out rows ever). A `-k` naming ONE test_ identifier, or a
# backticked `test_...` name on a line with one bare path, becomes path::name: the admitted node
# shape (`machine_shaped_pytest_node`), never a `-k` argv. A name inside a class does not collect
# and exits 4/5, which grades UNRUNNABLE, not FAIL. Any other -k expression keeps the whole file.
_K_SELECTOR = re.compile(r"""[`'"]?\s+-k\s+[`'"]?(test_\w+)[`'"]?(?![\w(\[:]|\s+(?:and|or)\b)""")
_BACKTICKED_TEST_NAME = re.compile(r"(?<!::)`(test_\w+)`")


# Setup files a task may ask to change. pytest finds no test in them and exits 5, so a check that runs
# one can never pass (Orchestrator#2205, 2026-12-29); the task stays a manual item.
_NEVER_TEST_FILES = frozenset({"conftest.py", "__init__.py"})


def _issue_named_test_nodes(line: str, *, include_unsafe: bool = False) -> list[str]:
    """Resolve shorthand within one obligation, never against another line's path."""
    nodes = []
    previous_path = ""
    # Keep parameter IDs intact: dropping [case] changes the named obligation into
    # the entire test. The final boundary also prevents malformed IDs from silently
    # falling back to an unparameterized node or just its file.
    for match in _ISSUE_TEST_NODE_PATTERN.finditer(line):
        if match[1]:
            previous_path = match[1]
            node = previous_path + (match[2] or "")
            selector = None if match[2] else _K_SELECTOR.match(line, match.end())
            if selector:
                node = previous_path + "::" + selector[1]
            elif not match[2] and Path(previous_path).name in _NEVER_TEST_FILES:
                continue
        elif previous_path:
            node = previous_path + match[3]
        else:
            continue
        if include_unsafe or not _has_shell_marker(node):
            nodes.append(node)
    bare = [node for node in nodes if "::" not in node]
    names = _BACKTICKED_TEST_NAME.findall(line)
    if len(set(bare)) == 1 and names and not any("::" in node for node in nodes):
        nodes = [bare[0] + "::" + name for name in names]
    return list(dict.fromkeys(nodes))


def _narrow_whole_files(nodes_by_line: list[list[str]]) -> list[list[str]]:
    """A bare file path stands for the issue's own named tests in that file, when it names any.

    An issue that names `tests/a.py::test_b` (or `tests/a.py -k test_b`) on one line and only
    `tests/a.py` on another asks for test_b, not for every test in the file: Counter_Risk#1315's
    tasks named the 171-test file four times beside one targeted test, so four whole-file checks
    timed out. With one execution per distinct command (#1893), the narrowed checks run once.
    A path the issue names no narrower test in keeps the whole file.
    """
    narrower: dict[str, list[str]] = {}
    for nodes in nodes_by_line:
        for node in nodes:
            if "::" in node:
                narrower.setdefault(node.split("::", 1)[0], []).append(node)
    return [
        list(
            dict.fromkeys(
                narrowed
                for node in nodes
                for narrowed in (narrower.get(node, [node]) if "::" not in node else [node])
            )
        )
        for nodes in nodes_by_line
    ]


def author_issue_spec(
    issue: str, body: str, *, target: str | None = None, worktree: str | None = None
) -> dict[str, Any]:
    """Encode named pytest nodes; retain unencodable obligations as manual evidence.

    This is deterministic authoring, not authority to execute an issue's prose. Only
    literal test paths/nodes become commands; shell snippets never do.
    """
    if not re.fullmatch(r"[\w.-]+/[\w.-]+#[1-9]\d*", issue):
        raise ValueError("issue must be owner/repo#number")
    repo = issue.split("#")[0]
    sections: dict[str, list[str]] = {"tasks": [], "acceptance criteria": []}
    section = ""
    for raw in body.splitlines():
        heading = re.match(r"^#{1,6}\s+(.+?)\s*$", raw)
        if heading:
            section = heading[1].lower()
        elif section in sections and raw.strip():
            if section == "tasks" and not re.match(rf"^\s*{LIST_ITEM}\s+\[[ xX]\]\s+", raw):
                continue
            line = re.sub(
                rf"^\s*(?:[-*]|{LIST_ITEM}(?=\s+\[[ xX]\]))\s*(?:\[[ xX]\]\s*)?", "", raw
            ).strip()
            sections[section].append(line)
    criteria: list[dict[str, Any]] = []
    obligations = [(line, False) for line in sections["acceptance criteria"]] + [
        (line, True) for line in sections["tasks"]
    ]
    nodes_by_line = _narrow_whole_files([_issue_named_test_nodes(line) for line, _ in obligations])
    break_lines = [bool(re.search(r"\bbreak\b.*\brevert\b", line, re.I)) for line, _ in obligations]
    # A break may precede the named tests, or those tests may live in Tasks.
    named_nodes = list(
        dict.fromkeys(
            node
            for nodes, is_break in zip(nodes_by_line, break_lines)
            if not is_break
            for node in nodes
        )
    )
    for (line, is_task), nodes, is_break in zip(obligations, nodes_by_line, break_lines):
        checks: list[dict[str, Any]] = []
        ac_id = f"AC{len(criteria) + 1}"
        break_nodes = nodes or named_nodes
        if is_break and break_nodes:
            checks.append(
                {
                    "id": f"{ac_id}-BREAK",
                    "type": "deliberate_break",
                    "name": line,
                    "test_cmd": "python3 -m pytest -p no:cov " + shlex.join(break_nodes),
                    "test_paths": sorted({node.split("::")[0] for node in break_nodes}),
                    "base_ref": "origin/main",
                    "confidence": 0.7,
                }
            )
            # A base comparison does not prove a prose-only mutation was performed.
            checks.append(
                {
                    "id": f"{ac_id}-MUTATION",
                    "type": "manual",
                    "name": line,
                    "instructions": line,
                    "confidence": 0.0,
                }
            )
        elif nodes and not is_break:
            for idx, node in enumerate(nodes):
                checks.append(
                    {
                        "id": f"{ac_id}-TEST{idx + 1}",
                        "type": "command",
                        "name": node,
                        "command": "python3 -m pytest -p no:cov " + shlex.quote(node),
                        "expected": "exit_0",
                        "confidence": 1.0,
                    }
                )
        else:
            checks.append(
                {
                    "id": f"{ac_id}-TASK" if is_task else f"{ac_id}-MANUAL",
                    "type": "manual",
                    "name": line,
                    "instructions": line,
                    "confidence": 0.0,
                }
            )
        rejected_nodes = [
            node
            for node in _issue_named_test_nodes(line, include_unsafe=True)
            if _has_shell_marker(node)
        ]
        matched_spans = [match.span() for match in _ISSUE_TEST_NODE_PATTERN.finditer(line)]
        unmatched_references = any(
            not any(start <= ref.start() < end for start, end in matched_spans)
            for ref in re.finditer(r"tests/[\w./-]+\.py|::(?:\w+::)*test_\w+", line)
        )
        setup_files = any(
            match[1] and not match[2] and Path(match[1]).name in _NEVER_TEST_FILES
            for match in _ISSUE_TEST_NODE_PATTERN.finditer(line)
        )
        if (rejected_nodes or unmatched_references or setup_files) and not any(
            check["type"] == "manual" for check in checks
        ):
            checks.append(
                {
                    "id": f"{ac_id}-REJECTED",
                    "type": "manual",
                    "name": line,
                    "instructions": line,
                    "confidence": 0.0,
                }
            )
        evidence = sorted(set().union(*(_evidence_for_check(c) for c in checks)))
        criteria.append(
            {"id": ac_id, "statement": line, "evidence_required": evidence, "checks": checks}
        )
    if not criteria:
        criteria = [
            {
                "id": "AC1",
                "statement": "Issue needs explicit acceptance evidence",
                "evidence_required": ["manual_review"],
                "checks": [
                    {
                        "id": "AC1-MANUAL",
                        "type": "manual",
                        "name": "Unencodable issue",
                        "confidence": 0.0,
                        "instructions": body or "Obtain the missing issue body.",
                    }
                ],
            }
        ]
    spec: dict[str, Any] = {
        "verification": {
            "id": re.sub(r"[^a-z0-9]+", "-", (target or issue).lower()).strip("-"),
            "title": f"Shadow acceptance for {target or issue}",
            "goal": issue,
            "target": target or issue,
            "repo": repo,
            "risk_level": "low",
            "shadow_only": True,
            "source_issue": issue,
        },
        "runtime_context": {"notes": ["No merge authority; manual checks remain unmeasured."]},
        "acceptance_criteria": criteria,
        "verdict_policy": {
            "require_runtime_evidence": False,
            "require_deliberate_break_for_tests": False,
            "fail_on_missing_checks": True,
            "min_pass_ratio": 1.0,
            "advisory_only": True,
        },
    }
    if worktree:
        spec["runtime_context"]["worktree"] = worktree
    errors = validate_spec(spec)
    if errors:
        raise ValueError("invalid authored spec: " + "; ".join(errors))
    return spec


def _author_cli(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="Author a non-blocking shadow spec from an issue")
    parser.add_argument("--issue", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--body-file")
    parser.add_argument("--worktree")
    args = parser.parse_args(list(argv))
    if args.body_file:
        body = Path(args.body_file).read_text(encoding="utf-8")
    else:
        repo, number = args.issue.split("#")
        detached = Path.home() / ".codex/bin/detached-net.sh"
        command = ([str(detached)] if detached.exists() else []) + [
            "gh",
            "issue",
            "view",
            number,
            "--repo",
            repo,
            "--json",
            "body",
        ]
        result = subprocess.run(command, capture_output=True, text=True, check=True)
        body = json.loads(result.stdout)["body"]
    spec = author_issue_spec(args.issue, body, worktree=args.worktree)
    destination = Path(args.out)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # Never silently overwrite a hand-authored or already ingested contract.
    with destination.open("x", encoding="utf-8") as stream:
        json.dump(spec, stream, indent=2)
        stream.write("\n")
    print(f"Shadow spec authored: {destination}")
    return 0


def _selftest() -> None:
    authored = author_issue_spec("owner/repo#1", "## Acceptance Criteria\n- Inspect the receipt.")
    assert validate_spec(authored) == [] and authored["verification"]["shadow_only"] is True
    assert authored["acceptance_criteria"][0]["checks"][0]["confidence"] == 0.0
    task_authored = author_issue_spec(
        "owner/repo#1",
        "## Tasks\nComplete these in order.\n"
        "- [ ] Named test: `tests/test_task.py::test_task`.\n"
        "## Acceptance Criteria\n"
        "- Deliberate-break → revert: remove reader → named test FAILS; revert.\n"
        "- Named test: `::test_orphan` needs its own file.\n",
    )
    assert validate_spec(task_authored) == []
    task_criteria = task_authored["acceptance_criteria"]
    assert len(task_criteria) == 3
    assert task_criteria[0]["checks"][0]["type"] == "deliberate_break"
    assert task_criteria[0]["checks"][0]["test_paths"] == ["tests/test_task.py"]
    assert task_criteria[1]["checks"][0]["type"] == "manual"
    assert task_criteria[2]["checks"][0]["type"] == "command"
    assert _issue_named_test_nodes("tests/test_task.py::test_task, ::test_second") == [
        "tests/test_task.py::test_task",
        "tests/test_task.py::test_second",
    ]
    assert _issue_named_test_nodes("::test_orphan") == []
    parameter_node = "tests/test_task.py::TestTask::test_task[case with spaces]"
    parameter_spec = author_issue_spec(
        "owner/repo#1",
        f"## Tasks\n- [ ] Named test: `{parameter_node}`, `::test_second[other]`.\n"
        "## Acceptance Criteria\n- Deliberate-break → revert: remove reader; tests FAIL; revert.\n",
    )
    parameter_checks = parameter_spec["acceptance_criteria"][1]["checks"]
    expected_nodes = [parameter_node, "tests/test_task.py::test_second[other]"]
    assert [shlex.split(check["command"])[-1] for check in parameter_checks] == expected_nodes
    parameter_break = parameter_spec["acceptance_criteria"][0]["checks"][0]
    assert shlex.split(parameter_break["test_cmd"])[-2:] == expected_nodes
    assert _issue_named_test_nodes("tests/test_task.py::test_task[unterminated") == []
    assert _issue_named_test_nodes("tests/test_task.py::test_task[bad;case]") == []
    prompt = build_authoring_prompt(
        goal="Verify course progress end to end",
        repo="owner/repo",
        target="owner/repo#123",
        context="Use the local frontend verifier where possible.",
    )
    assert "runtime acceptance-criteria verification lane" in prompt, prompt
    assert '"acceptance_criteria"' in prompt and "frontend_verify.py" in prompt, prompt
    assert "exit_nonzero" in prompt, prompt

    valid = _valid_spec()
    assert validate_spec(valid) == []
    plan = build_dry_run_plan(valid)
    assert plan["verification_id"] == "course-progress-runtime-ac", plan
    assert plan["execution_policy"]["auto_run"] is False, plan
    assert plan["verdict_policy"]["advisory_only"] is True, plan
    assert plan["evidence_matrix"]["AC1"]["missing_known"] == [], plan["evidence_matrix"]
    commands = [check.get("command") or "" for check in plan["planned_checks"]]
    assert any(
        "frontend_verify.py" in command and "--assert text:Progress" in command
        for command in commands
    ), commands
    assert any(
        "local_verify.py" in command and "--test-path tests/test_course_progress.py" in command
        for command in commands
    ), commands
    assert plan["non_regression"] and plan["non_regression"][0]["review_before_run"] is True, plan[
        "non_regression"
    ]
    endpoint_spec = _valid_spec()
    endpoint_spec["runtime_context"]["browser_endpoint"] = "http://127.0.0.1:9222"
    endpoint_plan = build_dry_run_plan(endpoint_spec)
    endpoint_commands = [check.get("command") or "" for check in endpoint_plan["planned_checks"]]
    assert any(
        "--browser-endpoint http://127.0.0.1:9222" in command for command in endpoint_commands
    ), endpoint_commands

    duplicate_ac = _valid_spec()
    duplicate_ac["acceptance_criteria"][1]["id"] = "AC1"
    assert any("acceptance_criteria[1].id duplicates" in err for err in validate_spec(duplicate_ac))

    duplicate_check = _valid_spec()
    duplicate_check["acceptance_criteria"][1]["checks"][0]["id"] = "AC1-FE"
    assert any("duplicates 'AC1-FE'" in err for err in validate_spec(duplicate_check))

    bad_assertion = _valid_spec()
    bad_assertion["acceptance_criteria"][0]["checks"][0]["assertions"] = ["css:.progress"]
    assert any("must start with 'text:' or 'role:'" in err for err in validate_spec(bad_assertion))

    unsafe = _valid_spec()
    unsafe["acceptance_criteria"][0]["checks"][1]["command"] = "git reset --hard"
    assert any("mutating git subcommand" in err for err in validate_spec(unsafe))

    no_break = _valid_spec()
    no_break["acceptance_criteria"][0]["checks"] = no_break["acceptance_criteria"][0]["checks"][:2]
    no_break["acceptance_criteria"][0]["evidence_required"] = ["runtime_behavior", "test_output"]
    assert any("require_deliberate_break_for_tests" in err for err in validate_spec(no_break))

    parsed = parse_spec_json('```json\n{"verification": {"id": "x"}}\n```')
    assert parsed == {"verification": {"id": "x"}}, parsed

    text = format_plan_text(plan, emit_commands=True)
    assert "Runtime AC verification plan" in text and "Commands:" in text, text

    command_spec = {
        "verification": {
            "id": "command-runtime-ac",
            "title": "Command runtime AC",
            "goal": "Verify a command-backed AC",
            "risk_level": "low",
        },
        "runtime_context": {"worktree": str(ORCH_DIR)},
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
                        "command": f"{shlex.quote(sys.executable)} -c 'print(\"ok\")'",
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
    gate_pass = evaluate_results(
        command_spec, {"check_results": [{"id": "AC1-CMD", "status": "PASS"}]}
    )
    assert (
        gate_pass["verdict"] == "PASS" and gate_pass["verifier_verdict"] == "PASS_RUNTIME_AC"
    ), gate_pass
    gate_fail = evaluate_results(
        command_spec, {"check_results": [{"id": "AC1-CMD", "status": "FAIL"}]}
    )
    assert gate_fail["verdict"] == "FAIL" and gate_fail["blocking"], gate_fail
    try:
        run_verification(command_spec, confirm_run=False, allow_command_checks=True)
        raise AssertionError("run_verification must require confirm_run")
    except ValueError as exc:
        assert "--confirm-run" in str(exc), exc
    skipped = run_verification(command_spec, confirm_run=True, allow_command_checks=False)
    assert skipped["check_results"][0]["status"] == "SKIP", skipped
    assert skipped["gate"]["verdict"] == "FAIL", skipped["gate"]

    # THE SPLIT (ORCH-ANCHOR: runtime-ac-command-exec-gate). ORCH_RUNTIME_AC_ALLOW_COMMANDS decides
    # agent-authored command strings and NOTHING else. A stored switch criterion claimed it also
    # held the template-built deliberate_break check and asked for the flag to be split before it
    # could be flipped; the split was already here, and that stale verdict is what parked
    # `deliberate-break-verifier` in the held-switch bucket.
    assert command_execution_gated("command"), "agent-authored commands must stay opt-in"
    assert command_execution_gated("non_regression"), "agent-authored commands must stay opt-in"
    assert not command_execution_gated(
        "deliberate_break"
    ), "deliberate_break is template-built; gating it here is what made the switch look unflippable"
    assert not command_execution_gated("frontend") and not command_execution_gated("manual")
    assert not command_execution_gated(None)
    # And prove it through the RUNTIME path, not just the predicate: with the flag OFF a
    # deliberate_break check must reach the shell-marker screen (UNSAFE), never be SKIPped. A
    # regression that adds deliberate_break to COMMAND_EXEC_GATED_TYPES turns this into SKIP.
    marker_break = {
        "verification": {"id": "break-not-gated", "title": "t", "goal": "g", "risk_level": "low"},
        "runtime_context": {"worktree": str(ORCH_DIR)},
        "acceptance_criteria": [
            {
                "id": "AC1",
                "statement": "s",
                "evidence_required": ["test_output", "deliberate_break"],
                "checks": [
                    {
                        "id": "AC1-BREAK",
                        "type": "deliberate_break",
                        "name": "n",
                        "test_cmd": "pytest x && echo y",
                        "test_paths": ["t.py"],
                        "target_paths": ["m.py"],
                    }
                ],
            }
        ],
        "verdict_policy": {
            "require_runtime_evidence": False,
            "require_deliberate_break_for_tests": True,
            "fail_on_missing_checks": True,
            "required_check_ids": ["AC1-BREAK"],
            "min_pass_ratio": 1.0,
        },
    }
    not_gated = run_verification(marker_break, confirm_run=True, allow_command_checks=False)
    assert not_gated["check_results"][0]["status"] == "UNSAFE", not_gated["check_results"]
    executed = run_verification(
        command_spec, confirm_run=True, allow_command_checks=True, timeout=30
    )
    assert executed["check_results"][0]["status"] == "PASS", executed
    assert executed["gate"]["verdict"] == "PASS", executed["gate"]

    nonzero_contains = json.loads(json.dumps(command_spec))
    nonzero_contains["verification"]["id"] = "nonzero-contains-runtime-ac"
    nonzero_contains["acceptance_criteria"][0]["checks"][0][
        "command"
    ] = f"{shlex.quote(sys.executable)} -c 'raise SystemExit(\"ok\")'"
    nonzero_run = run_verification(
        nonzero_contains, confirm_run=True, allow_command_checks=True, timeout=30
    )
    assert nonzero_run["check_results"][0]["status"] == "FAIL", nonzero_run
    assert nonzero_run["gate"]["verdict"] == "FAIL", nonzero_run["gate"]

    expected_nonzero = json.loads(json.dumps(command_spec))
    expected_nonzero["verification"]["id"] = "expected-nonzero-runtime-ac"
    expected_nonzero["acceptance_criteria"][0]["checks"][0]["expected"] = "exit_nonzero"
    expected_nonzero["acceptance_criteria"][0]["checks"][0][
        "command"
    ] = f"{shlex.quote(sys.executable)} -c 'raise SystemExit(7)'"
    assert validate_spec(expected_nonzero) == [], expected_nonzero
    nonzero_expected_run = run_verification(
        expected_nonzero, confirm_run=True, allow_command_checks=True, timeout=30
    )
    assert nonzero_expected_run["check_results"][0]["status"] == "PASS", nonzero_expected_run
    assert nonzero_expected_run["gate"]["verdict"] == "PASS", nonzero_expected_run["gate"]

    unexpected_zero = json.loads(json.dumps(expected_nonzero))
    unexpected_zero["verification"]["id"] = "unexpected-zero-runtime-ac"
    unexpected_zero["acceptance_criteria"][0]["checks"][0][
        "command"
    ] = f"{shlex.quote(sys.executable)} -c 'raise SystemExit(0)'"
    zero_run = run_verification(
        unexpected_zero, confirm_run=True, allow_command_checks=True, timeout=30
    )
    assert zero_run["check_results"][0]["status"] == "FAIL", zero_run
    assert zero_run["check_results"][0]["reason"] == (
        "expected a nonzero exit; command exited 0"
    ), zero_run
    assert zero_run["gate"]["verdict"] == "FAIL", zero_run["gate"]

    timeout_spec = json.loads(json.dumps(command_spec))
    timeout_spec["verification"]["id"] = "timeout-runtime-ac"
    timeout_spec["acceptance_criteria"][0]["checks"][0][
        "command"
    ] = f"{shlex.quote(sys.executable)} -c '__import__(\"time\").sleep(2)'"
    timeout_run = run_verification(
        timeout_spec, confirm_run=True, allow_command_checks=True, timeout=1
    )
    assert timeout_run["check_results"][0]["status"] == "ERROR", timeout_run
    assert "timed out" in timeout_run["check_results"][0]["reason"], timeout_run

    # A deliberate_break PASS must carry local_verify's per-node finding, and stay quiet without
    # one. This is a unit on `_completed_result` rather than a run, because the input under test is
    # local_verify's JSON, not a subprocess.
    def _break_result(payload: dict) -> dict:
        return _completed_result(
            {"id": "AC1-BREAK", "type": "deliberate_break", "command": "local_verify.py ..."},
            subprocess.CompletedProcess(
                args=["x"], returncode=0, stdout=json.dumps(payload), stderr=""
            ),
            0.1,
        )

    _clean = _break_result(
        {
            "verdict": "PASS",
            "reason": "pass live, fail against base",
            "node_verdict": "PASS",
            "hollow_nodes": [],
        }
    )
    assert _clean["status"] == "PASS" and _clean["reason"] is None, _clean
    _tautologies = _break_result(
        {
            "verdict": "PASS",
            "reason": "pass live, fail against base; 2 of 3 candidate nodes do not discriminate: t.py::a, t.py::b",
            "node_verdict": "FAIL_HOLLOW_NODES",
            "hollow_nodes": ["t.py::a", "t.py::b"],
        }
    )
    assert _tautologies["status"] == "PASS", _tautologies
    assert "t.py::a" in (_tautologies["reason"] or ""), _tautologies
    _unattributed = _break_result(
        {
            "verdict": "PASS",
            "reason": "pass live, fail against base; per-node attribution unavailable: pytest is not importable",
            "node_verdict": "INDETERMINATE",
            "hollow_nodes": [],
        }
    )
    assert "not importable" in (_unattributed["reason"] or ""), _unattributed
    # An older local_verify with no per-node fields must behave exactly as it did before.
    _legacy = _break_result({"verdict": "PASS", "reason": "pass live, fail against base"})
    assert _legacy["status"] == "PASS" and _legacy["reason"] is None, _legacy
    # A FAIL is untouched, including the case where the JSON is not even an object.
    _failed = _break_result({"verdict": "FAIL_HOLLOW", "reason": "still pass against base"})
    assert _failed["status"] == "FAIL" and _failed["reason"] == "still pass against base", _failed
    # NOT_APPLICABLE (no behavioural source changed) does not block and says why; the hollow node
    # ids ride in the bounded proof for the closer:repair brief.
    _na = _break_result({"verdict": "NOT_APPLICABLE", "reason": "not applicable: docs only"})
    assert _na["status"] == "PASS" and _na["reason"] == "not applicable: docs only", _na
    assert _na["deliberate_break_result"]["verdict"] == "NOT_APPLICABLE", _na
    _named = _break_result(
        {"verdict": "FAIL_HOLLOW", "node_verdict": "FAIL_HOLLOW_NODES", "hollow_nodes": ["t::a"]}
    )
    assert _named["deliberate_break_result"]["hollow_nodes"] == ["t::a"], _named
    assert _named["deliberate_break_result"]["hollow_nodes_total"] == 1, _named
    _garbage = _completed_result(
        {"id": "AC1-BREAK", "type": "deliberate_break", "command": "x"},
        subprocess.CompletedProcess(args=["x"], returncode=0, stdout="[1, 2]", stderr=""),
        0.1,
    )
    # Unreadable output carries no verdict: ERROR (could not perform), still blocking, never FAIL.
    assert _garbage["status"] == "ERROR" and "None" in (_garbage["reason"] or ""), _garbage

    # DELIBERATE BREAK -> REVERT on the carry condition, which IS the fix: go back to dropping the
    # reason on every PASS and the tautology case reverts to a silent PASS indistinguishable from
    # the clean one.
    _saved_unclean = _hollow_carry_condition
    try:
        globals()["_hollow_carry_condition"] = lambda payload: False
        _broken = _break_result(
            {
                "verdict": "PASS",
                "reason": "... 2 of 3 candidate nodes do not discriminate: t.py::a, t.py::b",
                "node_verdict": "FAIL_HOLLOW_NODES",
                "hollow_nodes": ["t.py::a", "t.py::b"],
            }
        )
        assert _broken["reason"] is None, "break did not change behaviour -- test is vacuous"
    finally:
        globals()["_hollow_carry_condition"] = _saved_unclean
    assert "t.py::a" in (
        _break_result(
            {
                "verdict": "PASS",
                "reason": "... 2 of 3 candidate nodes do not discriminate: t.py::a, t.py::b",
                "node_verdict": "FAIL_HOLLOW_NODES",
                "hollow_nodes": ["t.py::a", "t.py::b"],
            }
        )["reason"]
        or ""
    ), "revert did not restore the per-node carry"

    expansion_spec = json.loads(json.dumps(command_spec))
    expansion_spec["verification"]["id"] = "expansion-warning-runtime-ac"
    expansion_spec["acceptance_criteria"][0]["checks"][0]["command"] = "printf $HOME"
    expansion_plan = build_dry_run_plan(expansion_spec)
    assert any(
        "shell expansion marker" in warning for warning in expansion_plan["warnings"]
    ), expansion_plan

    manual_spec = json.loads(json.dumps(command_spec))
    manual_spec["verification"]["id"] = "manual-runtime-ac"
    manual_spec["acceptance_criteria"][0]["evidence_required"] = ["manual_review"]
    manual_spec["acceptance_criteria"][0]["checks"] = [
        {
            "id": "AC1-MANUAL",
            "type": "manual",
            "name": "Manual evidence",
            "instructions": "Inspect the staged environment.",
        }
    ]
    manual_spec["verdict_policy"]["required_check_ids"] = ["AC1-MANUAL"]
    manual_gate = run_verification(manual_spec, confirm_run=True)
    assert manual_gate["gate"]["verdict"] == "NEEDS_REVIEW", manual_gate

    print(
        "runtime_ac.py selftest: OK (authoring prompt, AC-bound schema validation, dry-run plan, "
        "command emission, opt-in execution, result gate, per-node break finding carried on a "
        "PASS w/ break->revert)"
    )


def main(argv: Sequence[str]) -> int:
    if argv and argv[0] == "author":
        return _author_cli(argv[1:])
    parser = argparse.ArgumentParser(
        description="Build or validate an Orchestrator runtime AC verification spec."
    )
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--goal", help="goal/issue to turn into an authoring prompt")
    group.add_argument("--goal-file", help="file containing the goal/issue")
    group.add_argument("--validate", help="runtime AC JSON file to validate")
    group.add_argument("--plan", help="runtime AC JSON file to turn into a dry-run plan")
    group.add_argument("--run", help="runtime AC JSON file to execute with --confirm-run")
    group.add_argument("--results", help="runtime AC JSON file to evaluate against --result-json")
    group.add_argument("--selftest", action="store_true", help="run offline selftests")
    parser.add_argument("--repo", help="optional owner/repo context")
    parser.add_argument("--target", help="optional issue/PR target context")
    parser.add_argument(
        "--context", default="", help="inline context to include in the authoring prompt"
    )
    parser.add_argument(
        "--context-file", help="extra context file to include in the authoring prompt"
    )
    parser.add_argument("--json", action="store_true", help="emit machine-readable output")
    parser.add_argument(
        "--emit-commands", action="store_true", help="include planned commands in text output"
    )
    parser.add_argument(
        "--confirm-run", action="store_true", help="required before --run executes any checks"
    )
    parser.add_argument(
        "--allow-command-checks",
        action="store_true",
        help="allow --run to execute command and non_regression checks",
    )
    parser.add_argument("--timeout", type=int, default=120, help="per-check timeout for --run")
    parser.add_argument(
        "--check-id", action="append", default=[], help="run only this check id; repeatable"
    )
    parser.add_argument("--result-json", help="result JSON file for --results")
    parser.add_argument(
        "--record-run-id", help="optional feedback.run_id to patch with runtime AC verifier verdict"
    )
    args = parser.parse_args(list(argv))

    if args.selftest:
        _selftest()
        return 0

    if args.validate:
        try:
            spec = parse_spec_json(Path(args.validate).read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"Could not read or parse runtime AC JSON: {exc}", file=sys.stderr)
            return 2
        errors = validate_spec(spec)
        if args.json:
            print(json.dumps({"valid": not errors, "errors": errors}, indent=2))
        elif errors:
            print("Validation FAILED:", file=sys.stderr)
            for error in errors:
                print(f"- {error}", file=sys.stderr)
        else:
            print("Validation PASSED")
        return 0 if not errors else 1

    if args.plan:
        try:
            spec = parse_spec_json(Path(args.plan).read_text(encoding="utf-8"))
            plan = build_dry_run_plan(spec)
        except Exception as exc:
            print(f"Could not build runtime AC plan: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(plan, indent=2))
        else:
            print(format_plan_text(plan, emit_commands=args.emit_commands))
        return 0

    if args.run:
        try:
            spec = parse_spec_json(Path(args.run).read_text(encoding="utf-8"))
            run = run_verification(
                spec,
                confirm_run=args.confirm_run,
                allow_command_checks=args.allow_command_checks,
                timeout=args.timeout,
                check_ids=args.check_id or None,
            )
            if args.record_run_id:
                run["feedback"] = record_gate_verdict(args.record_run_id, run["gate"])
        except Exception as exc:
            print(f"Could not run runtime AC checks: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(run, indent=2))
        return 0 if run["gate"]["verdict"] == "PASS" else 1

    if args.results:
        if not args.result_json:
            print("--results requires --result-json", file=sys.stderr)
            return 2
        try:
            spec = parse_spec_json(Path(args.results).read_text(encoding="utf-8"))
            result_doc = json.loads(Path(args.result_json).read_text(encoding="utf-8"))
            gate = evaluate_results(spec, result_doc)
            if args.record_run_id:
                gate["feedback"] = record_gate_verdict(args.record_run_id, gate)
        except Exception as exc:
            print(f"Could not evaluate runtime AC results: {exc}", file=sys.stderr)
            return 2
        print(json.dumps(gate, indent=2))
        return 0 if gate["verdict"] == "PASS" else 1

    goal = args.goal or Path(args.goal_file).read_text(encoding="utf-8")
    prompt = build_authoring_prompt(
        goal=goal,
        repo=args.repo,
        target=args.target,
        context=args.context,
        context_file=args.context_file,
    )
    if args.json:
        print(json.dumps({"prompt": prompt}, indent=2))
    else:
        print(prompt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
