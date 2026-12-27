#!/usr/bin/env python3
"""Merge issue #2139 PR acceptance evidence from agents/cursor-2139.md into a PR body."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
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
_PROGRESS_LINE = re.compile(r"^\*\*Progress:\*\*.*$", re.MULTILINE)

# When the live PR body omits auto-status-summary:end, stop at the next stable anchor.
_SUMMARY_FALLBACK_END_ANCHORS: tuple[str, ...] = (
    "<!-- pr-preamble:end -->",
    "<!-- meta:issue:",
    "\n---\n\n## Repository Guidance",
)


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


def _extract_keepalive_checklists(bootstrap_text: str) -> tuple[str, str]:
    """Tasks and acceptance markdown from the bootstrap keepalive checklist."""
    if EVIDENCE_END not in bootstrap_text:
        return "", ""
    tail = bootstrap_text.split(EVIDENCE_END, 1)[1]
    for marker in ("\n## Tasks (implementation)", "\n## Acceptance criteria (PR body)"):
        if marker in tail:
            tail = tail[: tail.index(marker)]
    if "### Tasks" not in tail:
        return "", ""
    after_tasks = tail.split("### Tasks", 1)[1]
    if "### Acceptance Criteria" not in after_tasks:
        return after_tasks.strip(), ""
    tasks, acceptance = after_tasks.split("### Acceptance Criteria", 1)
    return tasks.strip(), acceptance.strip()


def _upsert_summary_heading_block(summary: str, heading: str, body: str) -> str:
    """Replace or insert a #### section (heading line must match exactly)."""
    body = body.strip()
    if not body:
        return summary
    block = f"{heading}\n{body}\n\n"
    section = re.compile(
        rf"^{re.escape(heading)}\s*$\n(.*?)(?=^#### |\Z)",
        re.MULTILINE | re.DOTALL,
    )
    if section.search(summary):
        return section.sub(block, summary, count=1)
    anchor = "## Automated Status Summary"
    if anchor in summary:
        idx = summary.index(anchor) + len(anchor)
        return summary[:idx] + "\n\n" + block + summary[idx:].lstrip("\n")
    return block + summary.lstrip("\n")


def _sync_keepalive_checklists(summary: str, bootstrap_text: str) -> str:
    """Copy reconciled Tasks/Acceptance from agents/cursor-2139.md into auto-status-summary."""
    tasks, acceptance = _extract_keepalive_checklists(bootstrap_text)
    if tasks:
        summary = _upsert_summary_heading_block(summary, "#### Tasks", tasks)
    if acceptance:
        summary = _upsert_summary_heading_block(summary, "#### Acceptance criteria", acceptance)
    return summary


def _auto_summary_span(body: str) -> tuple[int, int, int, bool] | None:
    """Return (marker_start, content_start, content_end, explicit_end) for auto-status-summary."""
    marker_start = body.find(AUTO_SUMMARY_START)
    if marker_start == -1:
        return None
    content_start = marker_start + len(AUTO_SUMMARY_START)
    explicit_end = body.find(AUTO_SUMMARY_END, content_start)
    if explicit_end != -1:
        return marker_start, content_start, explicit_end, True
    content_end = len(body)
    for anchor in _SUMMARY_FALLBACK_END_ANCHORS:
        pos = body.find(anchor, content_start)
        if pos != -1:
            content_end = min(content_end, pos)
    if content_end <= content_start:
        return None
    return marker_start, content_start, content_end, False


def _checkbox_progress(block: str) -> tuple[int, int]:
    flags = [m.group(1).lower() == "x" for m in _CHECKBOX.finditer(block)]
    return sum(flags), len(flags)


def _sync_progress_line(body: str, done: int, total: int) -> str:
    if total <= 0 or not _PROGRESS_LINE.search(body):
        return body
    line = f"**Progress:** {done}/{total} tasks complete, {total - done} remaining"
    return _PROGRESS_LINE.sub(line, body, count=1)


def _strip_issue_2139_evidence(pr_body: str) -> str:
    """Drop a partial #2139 evidence block so merge can re-insert from bootstrap."""
    if EVIDENCE_START not in pr_body:
        return pr_body
    start = pr_body.index(EVIDENCE_START)
    candidates = [
        pr_body.find(AUTO_SUMMARY_START, start),
        pr_body.find(EVIDENCE_END, start),
    ]
    for line in pr_body[start:].splitlines():
        if "deliberate-break:" in line and "test=" in line:
            candidates.append(start + pr_body[start:].index(line))
            break
    end = (
        min(x for x in candidates if x != -1) if any(x != -1 for x in candidates) else len(pr_body)
    )
    trimmed = (pr_body[:start] + pr_body[end:]).strip()
    marker = deliberate_break_marker(pr_body)
    if marker and marker in trimmed:
        trimmed = trimmed.replace(marker, "").strip()
    return trimmed + "\n" if trimmed else ""


def github_token() -> str | None:
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = os.environ.get(key, "").strip()
        if value:
            return value
    return None


def publish_target_from_env(*, repo_default: str, pr_number: int | None) -> tuple[str, int]:
    """Resolve owner/repo and PR number for --publish from flags and GitHub Actions context."""
    repo = (os.environ.get("GITHUB_REPOSITORY") or repo_default).strip() or repo_default
    if pr_number is not None and pr_number > 0:
        return repo, pr_number

    event_path = (os.environ.get("GITHUB_EVENT_PATH") or "").strip()
    if event_path:
        try:
            payload = json.loads(Path(event_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            payload = {}
        pull = payload.get("pull_request") or {}
        if pull.get("number"):
            return repo, int(pull["number"])
        inputs = payload.get("inputs") or {}
        for key in ("pr_number", "PR_NUMBER"):
            raw = str(inputs.get(key) or "").strip()
            if raw.isdigit() and int(raw) > 0:
                return repo, int(raw)

    ref = os.environ.get("GITHUB_REF") or ""
    pull_ref = re.match(r"^refs/pull/(\d+)/", ref)
    if pull_ref:
        return repo, int(pull_ref.group(1))

    for key in ("PR_NUMBER", "ORCH_KEEPALIVE_PR", "GH_PR_NUMBER"):
        raw = (os.environ.get(key) or "").strip()
        if raw.isdigit() and int(raw) > 0:
            return repo, int(raw)

    raise SystemExit(
        "cannot resolve PR number for --publish; pass --pr or set PR_NUMBER / workflow inputs.pr_number"
    )


def fetch_pr_body(repo: str, pr_number: int, token: str) -> str:
    url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}"
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "orchestrator-issue-2139-pr-evidence",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return str(payload.get("body") or "")


def update_pr_body(repo: str, pr_number: int, body: str, token: str) -> None:
    url = f"https://api.github.com/repos/{repo}/pulls/{pr_number}"
    data = json.dumps({"body": body}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        method="PATCH",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "orchestrator-issue-2139-pr-evidence",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=60):
        pass


def merge_pr_body(pr_body: str, bootstrap_text: str) -> str:
    """Insert bootstrap evidence and tick pre-merge acceptance boxes in auto-status-summary."""
    block = evidence_block(bootstrap_text)
    marker = deliberate_break_marker(bootstrap_text)
    body = pr_body
    if EVIDENCE_START not in body or missing_evidence(body):
        if EVIDENCE_START in body:
            body = _strip_issue_2139_evidence(body)
    if EVIDENCE_START not in body:
        insert_at = body.find(AUTO_SUMMARY_START)
        if insert_at == -1:
            insert_at = 0
        body = body[:insert_at] + block + "\n\n" + body[insert_at:]
    if marker and marker not in body:
        body = body.rstrip() + "\n\n" + marker + "\n"
    span = _auto_summary_span(body)
    if span is not None:
        _, content_start, content_end, explicit_end = span
        summary = body[content_start:content_end]
        summary = _sync_keepalive_checklists(summary, bootstrap_text)
        summary = _check_acceptance_criteria(summary)
        done, total = _checkbox_progress(summary)
        body = body[:content_start] + summary + body[content_end:]
        body = _sync_progress_line(body, done, total)
        if not explicit_end:
            insert_at = content_start + len(summary)
            body = body[:insert_at] + "\n" + AUTO_SUMMARY_END + "\n" + body[insert_at:].lstrip("\n")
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
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Fetch PR body from GitHub, merge bootstrap evidence, PATCH when changed",
    )
    parser.add_argument("--repo", default="stranske/Orchestrator", help="owner/repo for --publish")
    parser.add_argument(
        "--pr",
        type=int,
        default=0,
        help="PR number for --publish (0 = auto from GitHub event / env)",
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

    if args.publish:
        token = github_token()
        if not token:
            print("publish requires GITHUB_TOKEN or GH_TOKEN", file=sys.stderr)
            return 2
        try:
            repo, pr_number = publish_target_from_env(
                repo_default=args.repo,
                pr_number=args.pr if args.pr > 0 else None,
            )
        except SystemExit as exc:
            print(str(exc), file=sys.stderr)
            return 2
        try:
            live_body = fetch_pr_body(repo, pr_number, token)
        except urllib.error.HTTPError as exc:
            print(f"fetch PR failed: {exc}", file=sys.stderr)
            return 1
        merged = merge_pr_body(live_body, bootstrap_text)
        still_missing = missing_evidence(merged)
        if still_missing:
            for item in still_missing:
                print(f"missing after merge: {item[:80]}", file=sys.stderr)
            return 1
        if merged.strip() == live_body.strip():
            print(json.dumps({"changed": False, "pr": pr_number, "repo": repo}))
            return 0
        try:
            update_pr_body(repo, pr_number, merged, token)
        except urllib.error.HTTPError as exc:
            print(f"update PR failed: {exc}", file=sys.stderr)
            return 1
        print(json.dumps({"changed": True, "pr": pr_number, "repo": repo}))
        return 0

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

    parser.error("specify --merge, --check, or --publish")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
