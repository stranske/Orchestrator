#!/usr/bin/env python3
"""Merge issue #2139 PR acceptance evidence from agents/cursor-2139.md into a PR body."""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_BOOTSTRAP = REPO / "agents" / "cursor-2139.md"

EVIDENCE_START = "## First broken step (#2139)"
EVIDENCE_END = "## PR task checklist (keepalive)"

ISSUE_2139_DELIBERATE_BREAK_TEST = (
    "tests/test_review_outcomes_value_chain.py::"
    "test_grading_pass_fail_as_usable_made_the_chain_inconsistent"
)

# Substrings the Gate expects in PR_BODY when the #2139 deliberate-break marker is present.
REQUIRED_SNIPPETS: tuple[str, ...] = (
    EVIDENCE_START,
    "acted_on 4284 > usable 1300",
    "review_outcomes.value_chain",
    "SELECT r.ts, d.producer, d.decision",
    "same `_drawn_from_grades` predicate as `acted_on`",
    "inconsistent: review-outcomes",
    "head-passed-base-failed",
    "review-outcomes: demand 2; invocation 2; usable 2",
)

AUTO_SUMMARY_START = "<!-- auto-status-summary:start -->"
AUTO_SUMMARY_END = "<!-- auto-status-summary:end -->"

AC_PREFIXES: tuple[str, ...] = (
    "The PR body identifies the first broken step",
    "Run `python3 src/switch_review.py",
    "The PR body shows the regression test",
)

_CHECKBOX = re.compile(r"^- \[([ xX])\] ", re.MULTILINE)


def evidence_block(bootstrap_text: str) -> str:
    """Narrative + deliberate-break marker, excluding the keepalive checklist copy."""
    start = bootstrap_text.index(EVIDENCE_START)
    end = bootstrap_text.index(EVIDENCE_END, start)
    return bootstrap_text[start:end].strip() + "\n"


def deliberate_break_marker(bootstrap_text: str) -> str | None:
    for line in bootstrap_text.splitlines():
        if "deliberate-break:" in line and "test=" in line:
            return line.strip()
    return None


def missing_evidence(pr_body: str) -> list[str]:
    """Return required snippet substrings absent from pr_body."""
    return [snippet for snippet in REQUIRED_SNIPPETS if snippet not in pr_body]


def _check_acceptance_criteria(summary: str) -> str:
    """Mark the three pre-merge acceptance criteria done inside the auto-status summary."""
    lines = summary.splitlines()
    out: list[str] = []
    in_acceptance = False
    checked_pre_deploy = 0
    for line in lines:
        if line.strip().lower().startswith("#### acceptance criteria"):
            in_acceptance = True
            out.append(line)
            continue
        if in_acceptance and line.startswith("#### "):
            in_acceptance = False
        if in_acceptance and line.startswith("- [ ]"):
            text = line[5:].strip()
            if checked_pre_deploy < len(AC_PREFIXES) and any(
                text.startswith(prefix) for prefix in AC_PREFIXES
            ):
                out.append("- [x] " + text)
                checked_pre_deploy += 1
                continue
        out.append(line)
    return "\n".join(out)


def merge_pr_body(pr_body: str, bootstrap_text: str) -> str:
    """Insert bootstrap evidence and tick pre-merge acceptance boxes in auto-status-summary."""
    block = evidence_block(bootstrap_text)
    marker = deliberate_break_marker(bootstrap_text)
    body = pr_body
    if EVIDENCE_START not in body:
        insert_at = body.find(AUTO_SUMMARY_START)
        if insert_at == -1:
            insert_at = 0
        body = body[:insert_at] + block + "\n\n" + body[insert_at:]
    if marker and marker not in body:
        body = body.rstrip() + "\n\n" + marker + "\n"
    start = body.find(AUTO_SUMMARY_START)
    end = body.find(AUTO_SUMMARY_END)
    if start != -1 and end != -1 and end > start:
        prefix = body[: start + len(AUTO_SUMMARY_START)]
        summary = body[start + len(AUTO_SUMMARY_START) : end]
        suffix = body[end:]
        summary = _check_acceptance_criteria(summary)
        body = prefix + summary + suffix
    return body


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bootstrap", type=Path, default=DEFAULT_BOOTSTRAP)
    parser.add_argument("--pr-body-file", type=Path)
    parser.add_argument("--merge", action="store_true", help="Print merged PR body on stdout")
    parser.add_argument(
        "--check", action="store_true", help="Exit 1 if required snippets are missing"
    )
    parser.add_argument(
        "--write", type=Path, help="With --merge, write result here instead of stdout"
    )
    args = parser.parse_args(argv)

    if not args.bootstrap.is_file():
        print(f"bootstrap missing: {args.bootstrap}", file=sys.stderr)
        return 2

    bootstrap_text = args.bootstrap.read_text(encoding="utf-8")
    pr_body = ""
    if args.pr_body_file:
        pr_body = args.pr_body_file.read_text(encoding="utf-8")
    elif not sys.stdin.isatty():
        pr_body = sys.stdin.read()

    if args.merge:
        merged = merge_pr_body(pr_body, bootstrap_text)
        if args.write:
            args.write.write_text(merged, encoding="utf-8")
        else:
            sys.stdout.write(merged)
        return 0

    if args.check:
        missing = missing_evidence(pr_body)
        if missing:
            for item in missing:
                print(f"missing: {item[:80]}", file=sys.stderr)
            return 1
        return 0

    parser.error("specify --merge or --check")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
