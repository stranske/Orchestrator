#!/usr/bin/env python3
"""Park-triage wake probe for stranske/Orchestrator#2072.

Nearest: ci_tested_merge.py - reads GitHub CI/Gate runs for a specific ``main`` head; this module
waits for one pin-changing sync merge and lint-baseline recorder evidence, then writes a
``state_json`` file for closer-core park triage.

After merge commit ``0a106fae`` (#2069), detect the first first-parent ``main`` merged-PR commit
that changes ``.github/workflows/autofix-versions.env`` pin values, require green CI and Gate on
that head, successful ``measure lint baseline`` and ``record lint baseline PR (main only)`` jobs
on the push CI run, an open or merged automated non-draft ``chore(ci): record lint baseline`` PR
from ``record-lint-baseline``, and no separately merged manual baseline-only PR to ``main`` in
the evidence window. It ends at docs PR creation, or at recorder job completion if the stable PR
predates the pin merge. The probe fails closed if the reused PR boundary or manual PR files are
unreadable. Recorder no-op alone records
``recorder_outcome="no_pr_needed"`` without setting ``ready=True``.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

REPO = "stranske/Orchestrator"
AFTER_MERGE_SHA = "0a106fae"
PIN_PATH = ".github/workflows/autofix-versions.env"
BASELINE_DOC = "docs/CI_LINT_BASELINE.md"
CI_WORKFLOW = "ci.yml"
GATE_WORKFLOW = "pr-00-gate.yml"
MEASURE_JOB = "measure lint baseline"
RECORD_JOB = "record lint baseline PR (main only)"
DOCS_PR_SEARCH = "chore(ci): record lint baseline"
RECORDER_MARKER = "record-lint-baseline"
STATE_REL = "park-wake/dev-tool-lint-baseline-2072.json"
REQUIRED_TOOLS = (
    "black",
    "ruff",
    "isort",
    "docformatter",
    "mypy",
    "pytest",
    "pytest-cov",
    "pytest-xdist",
    "coverage",
)
REQUIRED_PIN_KEYS = tuple(f"{tool.upper().replace('-', '_')}_VERSION" for tool in REQUIRED_TOOLS)

# Installed by closer-core park triage after the probe implementation PR (citing #2072) merges.
PARK_TRIAGE_WAKE_PROBE: dict[str, Any] = {
    "kind": "state_json",
    "path": STATE_REL,
    "key": "ready",
    "op": "eq",
    "value": True,
}


def _gh_json(argv: list[str], *, gh_fn: Callable[[list[str]], Any]) -> Any:
    out = gh_fn(argv)
    if isinstance(out, dict | list):
        return out
    raise RuntimeError(f"gh unreadable: {argv!r}")


def _gh_subprocess_env() -> dict[str, str]:
    """Environment for ``gh`` subprocesses (Actions set ``GITHUB_TOKEN``, gh reads ``GH_TOKEN``)."""
    env = dict(os.environ)
    if env.get("GITHUB_TOKEN") and not env.get("GH_TOKEN"):
        env["GH_TOKEN"] = env["GITHUB_TOKEN"]
    return env


def default_gh_json(argv: list[str]) -> Any:
    proc = subprocess.run(
        ["gh", *argv],
        capture_output=True,
        text=True,
        timeout=120,
        env=_gh_subprocess_env(),
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "gh failed").strip()[:240])
    return json.loads(proc.stdout or "null")


def _pin_commits_on_main(*, gh_fn: Callable[[list[str]], Any]) -> list[dict[str, Any]]:
    query = f"repos/{REPO}/commits?sha=main&path={PIN_PATH}&per_page=100"
    batch = _gh_json(["api", query], gh_fn=gh_fn)
    return batch if isinstance(batch, list) else []


def _walk_first_parent_chain(
    *,
    gh_fn: Callable[[list[str]], Any],
    stop_prefix: str | None = None,
) -> list[dict[str, Any]]:
    """First-parent commits from ``main`` HEAD, oldest first; stop before ``stop_prefix`` when set."""
    chain: list[dict[str, Any]] = []
    by_sha: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    cursor = "main"
    pages = 0
    cur_sha: str | None = None
    while pages < 20:
        if stop_prefix and cur_sha is not None and str(cur_sha).startswith(stop_prefix):
            chain.reverse()
            return chain
        if cur_sha is None or cur_sha not in by_sha:
            pages += 1
            batch = _gh_json(
                ["api", f"repos/{REPO}/commits?sha={cursor}&per_page=100"],
                gh_fn=gh_fn,
            )
            if not isinstance(batch, list) or not batch:
                break
            for item in batch:
                sha = str(item.get("sha") or "")[:40]
                if sha and sha not in by_sha:
                    by_sha[sha] = item
            if cur_sha is None:
                cur_sha = str(batch[0].get("sha") or "")[:40]
                if stop_prefix and str(cur_sha).startswith(stop_prefix):
                    return []
        if not cur_sha or cur_sha in seen:
            break
        row = by_sha.get(cur_sha)
        if row is None:
            break
        seen.add(cur_sha)
        chain.append(row)
        parents = row.get("parents")
        if not isinstance(parents, list) or not parents:
            break
        next_sha = str(parents[0].get("sha") or "")[:40]
        if not next_sha:
            break
        cur_sha = next_sha
        cursor = next_sha
    chain.reverse()
    return chain


def _first_parent_commits_after(
    after_sha: str, *, gh_fn: Callable[[list[str]], Any]
) -> list[dict[str, Any]]:
    """First-parent commits on ``main`` strictly after ``after_sha``, oldest first."""
    return _walk_first_parent_chain(gh_fn=gh_fn, stop_prefix=after_sha)


def _commit_touches_pin(commit_sha: str, *, gh_fn: Callable[[list[str]], Any]) -> bool:
    detail = _gh_json(["api", f"repos/{REPO}/commits/{commit_sha}"], gh_fn=gh_fn)
    files = detail.get("files") if isinstance(detail, dict) else None
    if not isinstance(files, list):
        return False
    return any(str(row.get("filename") or "") == PIN_PATH for row in files)


def _commit_is_merged_pr_on_main(commit_sha: str, *, gh_fn: Callable[[list[str]], Any]) -> bool:
    """True when ``commit_sha`` is associated with a PR merged into ``main`` (not a direct push)."""
    pulls = _gh_json(["api", f"repos/{REPO}/commits/{commit_sha}/pulls"], gh_fn=gh_fn)
    if not isinstance(pulls, list) or not pulls:
        return False
    for row in pulls:
        if not isinstance(row, dict) or not row.get("merged_at"):
            continue
        base = row.get("base")
        if isinstance(base, dict) and str(base.get("ref") or "") == "main":
            return True
    return False


def _patch_changes_required_pin_values(patch: str) -> bool:
    old_vals: dict[str, str] = {}
    new_vals: dict[str, str] = {}
    for line in patch.splitlines():
        if not line or line.startswith("@@"):
            continue
        sign, body = line[:1], line[1:].strip()
        if sign not in "-+" or "=" not in body or body.startswith("#"):
            continue
        key, _, value = body.partition("=")
        key = key.strip()
        if key not in REQUIRED_PIN_KEYS:
            continue
        if sign == "-":
            old_vals[key] = value.strip()
        else:
            new_vals[key] = value.strip()
    if not old_vals and not new_vals:
        return False
    touched = set(old_vals) | set(new_vals)
    return any(old_vals.get(key) != new_vals.get(key) for key in touched)


def _pin_values_changed(commit_sha: str, *, gh_fn: Callable[[list[str]], Any]) -> bool:
    """True when ``REQUIRED_PIN_KEYS`` values differ from the first parent at ``commit_sha``."""
    detail = _gh_json(["api", f"repos/{REPO}/commits/{commit_sha}"], gh_fn=gh_fn)
    if not isinstance(detail, dict):
        return False
    files = detail.get("files")
    if isinstance(files, list):
        for row in files:
            if str(row.get("filename") or "") != PIN_PATH:
                continue
            patch = row.get("patch")
            if isinstance(patch, str):
                return _patch_changes_required_pin_values(patch)
            break
    parents = detail.get("parents")
    if not isinstance(parents, list) or not parents:
        return False
    parent_sha = str(parents[0].get("sha") or "")[:40]
    if not parent_sha:
        return False
    at_commit = _parse_pins(_repo_file_at_ref(PIN_PATH, commit_sha, gh_fn=gh_fn))
    at_parent = _parse_pins(_repo_file_at_ref(PIN_PATH, parent_sha, gh_fn=gh_fn))
    return any(at_commit.get(key) != at_parent.get(key) for key in REQUIRED_PIN_KEYS)


def _candidate_pin_merge_on_chain(
    first_parents: list[dict[str, Any]],
    pin_shas: set[str],
    after_sha: str,
    *,
    gh_fn: Callable[[list[str]], Any],
) -> dict[str, Any] | None:
    for row in first_parents:
        sha = str(row.get("sha") or "")[:40]
        if not sha or sha.startswith(after_sha):
            continue
        parents = row.get("parents")
        is_merge = isinstance(parents, list) and len(parents) >= 2
        if sha not in pin_shas and not (is_merge and _commit_touches_pin(sha, gh_fn=gh_fn)):
            continue
        compared = _gh_json(
            ["api", f"repos/{REPO}/compare/{after_sha}...{sha}"],
            gh_fn=gh_fn,
        )
        if str(compared.get("status") or "") not in {"ahead", "identical", "diverged"}:
            continue
        if not _pin_values_changed(sha, gh_fn=gh_fn):
            continue
        if not _commit_is_merged_pr_on_main(sha, gh_fn=gh_fn):
            continue
        return {
            "merge_sha": sha,
            "committed_at": row.get("commit", {}).get("committer", {}).get("date"),
        }
    return None


def _pin_commit_after_anchor_has_value_change(
    sha: str,
    after_sha: str,
    *,
    gh_fn: Callable[[list[str]], Any],
) -> bool:
    compared = _gh_json(
        ["api", f"repos/{REPO}/compare/{after_sha}...{sha}"],
        gh_fn=gh_fn,
    )
    if str(compared.get("status") or "") not in {"ahead", "diverged"}:
        return False
    return _pin_values_changed(sha, gh_fn=gh_fn)


def _any_post_anchor_pin_value_change(
    pin_commits: list[dict[str, Any]],
    after_sha: str,
    *,
    gh_fn: Callable[[list[str]], Any],
) -> bool:
    """Whether any path-filtered ``main`` commit after ``after_sha`` changed pin values."""
    shas = [
        str(row.get("sha") or "")[:40]
        for row in pin_commits
        if row.get("sha") and not str(row.get("sha") or "")[:40].startswith(after_sha)
    ]
    if not shas:
        return False
    if len(shas) == 1 or gh_fn is not default_gh_json:
        return any(
            _pin_commit_after_anchor_has_value_change(sha, after_sha, gh_fn=gh_fn) for sha in shas
        )
    workers = min(6, len(shas))
    pool = ThreadPoolExecutor(max_workers=workers)
    futures = [
        pool.submit(_pin_commit_after_anchor_has_value_change, sha, after_sha, gh_fn=gh_fn)
        for sha in shas
    ]
    try:
        for fut in as_completed(futures):
            if fut.result():
                for other in futures:
                    other.cancel()
                return True
        return False
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def first_pin_merge_after(
    after_sha: str = AFTER_MERGE_SHA, *, gh_fn: Callable[[list[str]], Any]
) -> dict[str, Any] | None:
    """Oldest first-parent ``main`` merged-PR commit after ``after_sha`` with pin value changes.

    Checks path-filtered commits on ``main`` first and compares against ``after_sha``: when no
    post-anchor pin value change exists, returns without walking ``main``. Comment-only touches to
    ``PIN_PATH`` and direct pushes without a merged PR targeting ``main`` are ignored.
    """
    pin_commits = _pin_commits_on_main(gh_fn=gh_fn)
    if not pin_commits:
        return None
    if not _any_post_anchor_pin_value_change(pin_commits, after_sha, gh_fn=gh_fn):
        return None
    first_parents = _first_parent_commits_after(after_sha, gh_fn=gh_fn)
    if not first_parents:
        first_parents = _walk_first_parent_chain(gh_fn=gh_fn, stop_prefix=None)
    pin_shas = {str(row.get("sha") or "")[:40] for row in pin_commits if row.get("sha")}
    return _candidate_pin_merge_on_chain(
        first_parents,
        pin_shas,
        after_sha,
        gh_fn=gh_fn,
    )


def _run_for_head(
    workflow: str,
    head_sha: str,
    *,
    gh_fn: Callable[[list[str]], Any],
) -> dict[str, Any] | None:
    argv = [
        "run",
        "list",
        "-R",
        REPO,
        "-w",
        workflow,
        "-b",
        "main",
        "--commit",
        head_sha,
        "--json",
        "databaseId,headSha,conclusion,status,event",
        "--limit",
        "30",
    ]
    if workflow == CI_WORKFLOW:
        argv.extend(["--event", "push"])
    runs = _gh_json(argv, gh_fn=gh_fn)
    if not isinstance(runs, list):
        return None
    for run in runs:
        if str(run.get("headSha") or "").startswith(head_sha):
            if workflow == CI_WORKFLOW and str(run.get("event") or "") not in {"", "push"}:
                continue
            return run
    return None


def _lint_baseline_jobs_ok(
    run_id: int, *, gh_fn: Callable[[list[str]], Any]
) -> tuple[bool, str, str]:
    payload = _gh_json(
        ["run", "view", str(run_id), "-R", REPO, "--json", "jobs"],
        gh_fn=gh_fn,
    )
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        return False, "ci jobs unreadable", ""
    by_name = {str(job.get("name") or ""): job for job in jobs}
    missing = [name for name in (MEASURE_JOB, RECORD_JOB) if name not in by_name]
    if missing:
        return False, f"missing jobs: {', '.join(missing)}", ""
    bad = [
        f"{name}={by_name[name].get('conclusion') or ''}"
        for name in (MEASURE_JOB, RECORD_JOB)
        if by_name[name].get("conclusion") != "success"
    ]
    if bad:
        return False, f"jobs not success: {', '.join(bad)}", ""
    return True, "lint baseline jobs success", str(by_name[RECORD_JOB].get("completedAt") or "")


def _docs_pr_matches_merge(
    row: dict[str, Any],
    *,
    after_merge_at: str | None,
    merge_sha: str,
    states: tuple[str, ...] = ("OPEN", "MERGED"),
    head_branch: str | None = None,
) -> bool:
    state = str(row.get("state") or "").upper()
    if state not in states or (state != "CLOSED" and row.get("isDraft")):
        return False
    body = str(row.get("body") or "")
    if RECORDER_MARKER not in body or merge_sha not in body:
        return False
    if after_merge_at and str(row.get("createdAt") or "") < after_merge_at:
        if head_branch != STABLE_DOCS_BRANCH:
            return False
        # The stable PR can acquire the SHA in an edit. A terminal PR must have still been
        # open after the pin merge to count as the recorder's outcome for it.
        terminal_field = {"MERGED": "mergedAt", "CLOSED": "closedAt"}.get(state)
        if terminal_field and str(row.get(terminal_field) or "") < after_merge_at:
            return False
    return True


STABLE_DOCS_BRANCH = "chore/lint-baseline"


def docs_pr_head_branches(merge_sha: str) -> tuple[str, str]:
    """Head branches record-lint-baseline may have used for the docs PR of ``merge_sha``."""
    return (STABLE_DOCS_BRANCH, f"{STABLE_DOCS_BRANCH}-{merge_sha[:12]}")


def _automated_docs_pr(
    *,
    gh_fn: Callable[[list[str]], Any],
    after_merge_at: str | None,
    merge_sha: str,
    states: tuple[str, ...] = ("OPEN", "MERGED"),
) -> dict[str, Any] | None:
    # gh pr list --head takes a bare branch name, not owner:branch (see gh pr list --help).
    # record-lint-baseline pushes the stable chore/lint-baseline branch (one PR, edited on each
    # main push); older recorder runs used chore/lint-baseline-<sha12>. Accept either.
    for head_branch in docs_pr_head_branches(merge_sha):
        for state in states:
            items = _gh_json(
                [
                    "pr",
                    "list",
                    "-R",
                    REPO,
                    "--head",
                    head_branch,
                    "--state",
                    state.lower(),
                    "--json",
                    "number,title,isDraft,body,createdAt,state,mergedAt,closedAt",
                ],
                gh_fn=gh_fn,
            )
            if not isinstance(items, list):
                continue
            for row in items:
                if _docs_pr_matches_merge(
                    row,
                    after_merge_at=after_merge_at,
                    merge_sha=merge_sha,
                    states=states,
                    head_branch=head_branch,
                ):
                    return row
    return None


def _repo_file_at_ref(path: str, ref: str, *, gh_fn: Callable[[list[str]], Any]) -> str:
    norm = path.replace("\\", "/")
    payload = _gh_json(["api", f"repos/{REPO}/contents/{norm}?ref={ref}"], gh_fn=gh_fn)
    if not isinstance(payload, dict):
        return ""
    encoded = payload.get("content")
    if not isinstance(encoded, str):
        return ""
    return base64.b64decode(encoded).decode("utf-8", errors="replace")


def _parse_pins(text: str) -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        pins[key.strip()] = value.strip()
    return pins


def _doc_matches_pins(doc: str, pins: dict[str, str]) -> bool:
    """True when ``doc`` contains a complete nine-tool ``measured-with`` marker matching ``pins``."""
    if not doc or any(not pins.get(key) for key in REQUIRED_PIN_KEYS):
        return False
    required = set(REQUIRED_TOOLS)
    for marker in re.findall(r"<!--\s*measured-with:\s*(.*?)\s*-->", doc):
        measured = dict(pair.split("=", 1) for pair in marker.split() if "=" in pair)
        if not required <= measured.keys():
            continue
        if all(
            pins.get(f"{tool.upper().replace('-', '_')}_VERSION") == version
            for tool, version in measured.items()
        ):
            return True
    return False


def _recorder_noop_verified(merge_sha: str, *, gh_fn: Callable[[list[str]], Any]) -> bool:
    """Verify ci.yml's no-op exit path: baseline doc at ``merge_sha`` already matches its pins."""
    pins = _parse_pins(_repo_file_at_ref(PIN_PATH, merge_sha, gh_fn=gh_fn))
    if not pins:
        return False
    doc = _repo_file_at_ref(BASELINE_DOC, merge_sha, gh_fn=gh_fn)
    return _doc_matches_pins(doc, pins)


def _manual_baseline_pr_between(
    *,
    gh_fn: Callable[[list[str]], Any],
    merge_at: str | None,
    docs_created_at: str | None,
) -> dict[str, Any] | None:
    if not merge_at or not docs_created_at:
        return None
    merged = _gh_json(
        [
            "pr",
            "list",
            "-R",
            REPO,
            "--base",
            "main",
            "--state",
            "merged",
            "--json",
            "number,title,body,mergedAt",
            "--limit",
            "100",
        ],
        gh_fn=gh_fn,
    )
    if not isinstance(merged, list):
        return None
    for row in merged:
        merged_at = str(row.get("mergedAt") or "")
        if not (merge_at <= merged_at <= docs_created_at):
            continue
        if RECORDER_MARKER in str(row.get("body") or ""):
            continue
        detail = _gh_json(
            ["pr", "view", str(row.get("number")), "-R", REPO, "--json", "files"],
            gh_fn=gh_fn,
        )
        files = detail.get("files") if isinstance(detail, dict) else None
        if not isinstance(files, list):
            raise RuntimeError("pr files unreadable")
        paths = [str(entry.get("path") or "") for entry in files]
        if paths == [BASELINE_DOC]:
            return row
    return None


def evaluate(*, gh_fn: Callable[[list[str]], Any] | None = None) -> dict[str, Any]:
    gh = gh_fn or default_gh_json
    now = int(time.time())
    out: dict[str, Any] = {
        "issue": 2072,
        "after_merge_sha": AFTER_MERGE_SHA,
        "ready": False,
        "evaluated_at": now,
        "park_triage_probe": PARK_TRIAGE_WAKE_PROBE,
    }
    try:
        merge = first_pin_merge_after(gh_fn=gh)
        if merge is None:
            out["reason"] = f"no {PIN_PATH} change on main after {AFTER_MERGE_SHA}"
            return out
        head = merge["merge_sha"]
        out["sync_merge"] = merge
        ci = _run_for_head(CI_WORKFLOW, head, gh_fn=gh)
        if ci is None:
            out["reason"] = f"no CI run for merge head {head[:8]}"
            return out
        out["ci_run"] = {"databaseId": ci.get("databaseId"), "conclusion": ci.get("conclusion")}
        if str(ci.get("conclusion") or "") != "success":
            out["reason"] = f"CI conclusion {ci.get('conclusion')!r}"
            return out
        gate = _run_for_head(GATE_WORKFLOW, head, gh_fn=gh)
        if gate is None:
            out["reason"] = f"no Gate run for merge head {head[:8]}"
            return out
        out["gate_run"] = {
            "databaseId": gate.get("databaseId"),
            "conclusion": gate.get("conclusion"),
        }
        if str(gate.get("conclusion") or "") != "success":
            out["reason"] = f"Gate conclusion {gate.get('conclusion')!r}"
            return out
        jobs_ok, jobs_note, recorder_finished_at = _lint_baseline_jobs_ok(
            int(ci["databaseId"]), gh_fn=gh
        )
        out["lint_baseline_jobs"] = jobs_note
        if not jobs_ok:
            out["reason"] = jobs_note
            return out
        merge_at = merge.get("committed_at")
        docs = _automated_docs_pr(gh_fn=gh, after_merge_at=merge_at, merge_sha=head)
        if docs is not None:
            out["docs_pr"] = {
                "number": docs.get("number"),
                "title": docs.get("title"),
                "isDraft": docs.get("isDraft"),
                "state": docs.get("state"),
            }
            window_end = str(docs.get("createdAt") or docs.get("mergedAt") or "")
            if merge_at and window_end < merge_at:
                # Completion bounds the body edit without relying on unrelated later PR updates.
                if recorder_finished_at < merge_at:
                    out["reason"] = "recorder completion time unavailable for reused docs PR"
                    return out
                window_end = recorder_finished_at
            manual = _manual_baseline_pr_between(
                gh_fn=gh,
                merge_at=merge_at,
                docs_created_at=window_end,
            )
            if manual is not None:
                out["reason"] = (
                    f"manual baseline PR #{manual.get('number')} between sync merge and docs PR"
                )
                out["manual_baseline_pr"] = manual.get("number")
                return out
            out["ready"] = True
            out["reason"] = "evidence complete"
            return out
        closed = _automated_docs_pr(
            gh_fn=gh, after_merge_at=merge_at, merge_sha=head, states=("CLOSED",)
        )
        if closed is not None:
            out["recorder_outcome"] = "pr_closed"
            out["reason"] = (
                "no open or merged non-draft automated record-lint-baseline docs PR; "
                "matching recorder PR closed without merging"
            )
            return out
        if _recorder_noop_verified(head, gh_fn=gh):
            out["recorder_outcome"] = "no_pr_needed"
            out["reason"] = (
                "recorder no-op (baseline doc at merge already records sync pins); "
                "no open or merged non-draft automated record-lint-baseline docs PR"
            )
            return out
        out["reason"] = (
            "no open or merged non-draft automated record-lint-baseline docs PR "
            "and baseline doc at merge does not record sync pins"
        )
        return out
    except RuntimeError as exc:
        out["reason"] = f"github unavailable: {exc}"
        return out


def state_path(state_dir: Path | None = None) -> Path:
    root = state_dir or Path(
        os.environ.get("ORCH_STATE_DIR") or str(Path.home() / ".codex" / "orchestrator")
    )
    return root / STATE_REL


def write_state(evaluation: dict[str, Any], *, state_dir: Path | None = None) -> Path:
    dest = state_path(state_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(evaluation, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(dest)
    return dest


def _read_previous_state(state_dir: Path | None) -> dict[str, Any] | None:
    path = state_path(state_dir)
    if not path.is_file():
        return None
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"dev_tool_lint_baseline_wake: unreadable state {path}: {exc}", file=sys.stderr)
        return None
    return loaded if isinstance(loaded, dict) else None


def _evaluation_disqualifies_latch(evaluation: dict[str, Any]) -> bool:
    if evaluation.get("manual_baseline_pr"):
        return True
    if evaluation.get("recorder_outcome") in ("no_pr_needed", "pr_closed"):
        return True
    if "pr files unreadable" in str(evaluation.get("reason") or ""):
        return True
    ci = evaluation.get("ci_run")
    if isinstance(ci, dict) and str(ci.get("conclusion") or "") not in {"", "success"}:
        return True
    gate = evaluation.get("gate_run")
    if isinstance(gate, dict) and str(gate.get("conclusion") or "") not in {"", "success"}:
        return True
    jobs = evaluation.get("lint_baseline_jobs")
    if isinstance(jobs, str) and jobs and jobs != "lint baseline jobs success":
        return True
    return False


def _prev_state_is_latchable(prev: dict[str, Any] | None) -> bool:
    if not prev or not prev.get("ready"):
        return False
    if prev.get("recorder_outcome") == "no_pr_needed":
        return False
    docs_pr = prev.get("docs_pr")
    if isinstance(docs_pr, dict) and str(docs_pr.get("state") or "").upper() == "CLOSED":
        return False
    return True


def refresh(
    *, gh_fn: Callable[[list[str]], Any] | None = None, state_dir: Path | None = None
) -> dict[str, Any]:
    evaluation = evaluate(gh_fn=gh_fn)
    prev = _read_previous_state(state_dir)
    prev_merge = (prev or {}).get("sync_merge") or {}
    eval_merge = evaluation.get("sync_merge") or {}
    if (
        not evaluation.get("ready")
        and not _evaluation_disqualifies_latch(evaluation)
        and _prev_state_is_latchable(prev)
        and prev is not None
        and prev_merge.get("merge_sha")
        and prev_merge.get("merge_sha") == eval_merge.get("merge_sha")
    ):
        latched = {
            **evaluation,
            "ready": True,
            "reason": "evidence latched",
            "latched_from_evaluated_at": prev.get("evaluated_at"),
        }
        for key in ("docs_pr", "recorder_outcome"):
            if key not in latched and key in prev:
                latched[key] = prev[key]
        evaluation = latched
    write_state(evaluation, state_dir=state_dir)
    return evaluation


def _selftest() -> None:
    calls: list[list[str]] = []
    docs_head = [STABLE_DOCS_BRANCH]

    head = "bbbb" + "0" * 36
    anchor = AFTER_MERGE_SHA + "0" * 32
    parent_pins = "\n".join(f"{key}=0.9.0" for key in REQUIRED_PIN_KEYS) + "\n"
    sample_pins = "\n".join(f"{key}=1.0.0" for key in REQUIRED_PIN_KEYS) + "\n"
    sample_marker = (
        "<!-- measured-with: " + " ".join(f"{tool}=1.0.0" for tool in REQUIRED_TOOLS) + " -->"
    )

    def gh(argv: list[str]) -> Any:
        calls.append(argv)
        if argv[0] == "api" and f"path={PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T00:00:00Z"}},
                    "parents": [{"sha": anchor}],
                }
            ]
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/commits?"):
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T00:00:00Z"}},
                    "parents": [{"sha": anchor}],
                },
                {
                    "sha": anchor,
                    "commit": {"committer": {"date": "2026-12-24T00:00:00Z"}},
                    "parents": [],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{REPO}/commits/{head}":
            return {"files": [{"filename": PIN_PATH}], "parents": [{"sha": anchor}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/compare/"):
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].endswith("/pulls"):
            return [{"merged_at": "2026-12-30T00:00:00Z", "base": {"ref": "main"}}]
        if argv[:2] == ["run", "list"]:
            return [
                {
                    "databaseId": 9001,
                    "headSha": head,
                    "conclusion": "success",
                    "status": "completed",
                    "event": "push",
                }
            ]
        if argv[:2] == ["run", "view"]:
            return {
                "jobs": [
                    {"name": MEASURE_JOB, "conclusion": "success"},
                    {"name": RECORD_JOB, "conclusion": "success"},
                ]
            }
        if argv[:2] == ["pr", "list"] and "--state" in argv:
            state = argv[argv.index("--state") + 1]
            if state == "open" and argv[argv.index("--head") + 1] == docs_head[0]:
                return [
                    {
                        "number": 2400,
                        "title": f"{DOCS_PR_SEARCH} for bbbbbbbb",
                        "isDraft": False,
                        "state": "OPEN",
                        "createdAt": "2026-12-30T01:00:00Z",
                        "body": (
                            f"After `{head}` on `main`. Generated by `ci.yml` "
                            f"(`{RECORDER_MARKER}`) from the artifact."
                        ),
                    }
                ]
            return []
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/contents/{PIN_PATH}"):
            ref = head
            if "?ref=" in argv[1]:
                ref = argv[1].split("?ref=", 1)[1]
            text = parent_pins if ref == anchor else sample_pins
            return {"content": base64.b64encode(text.encode()).decode()}
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/contents/{BASELINE_DOC}"):
            return {"content": base64.b64encode(b"# outdated baseline\n").decode()}
        raise AssertionError(f"unexpected gh call: {argv}")

    # The docs PR is found on the stable chore/lint-baseline branch and on the legacy per-SHA one.
    for branch in docs_pr_head_branches(head):
        docs_head[0] = branch
        calls.clear()
        good = evaluate(gh_fn=gh)
        assert good["ready"] is True, (branch, good)
        assert good["docs_pr"]["number"] == 2400
        open_heads = [
            c[c.index("--head") + 1]
            for c in calls
            if c[:2] == ["pr", "list"] and "--state" in c and c[c.index("--state") + 1] == "open"
        ]
        assert branch in open_heads, (branch, open_heads)
        assert all(":" not in h for h in open_heads)
    assert docs_pr_head_branches(head) == (
        "chore/lint-baseline",
        f"chore/lint-baseline-{head[:12]}",
    )

    def gh_no_merge(argv: list[str]) -> Any:
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/commits?"):
            return []
        raise AssertionError(argv)

    pending = evaluate(gh_fn=gh_no_merge)
    assert pending["ready"] is False
    assert "no " in pending["reason"]

    # Deliberate-break revert: drop measure job -> not ready.
    def gh_bad_jobs(argv: list[str]) -> Any:
        if argv[:2] == ["run", "view"]:
            return {"jobs": [{"name": RECORD_JOB, "conclusion": "success"}]}
        return gh(argv)

    broken = evaluate(gh_fn=gh_bad_jobs)
    assert broken["ready"] is False
    assert "missing jobs" in broken["reason"]

    # Idle fast path: latest pin commit is behind anchor -> 2 API calls, zero history walk.
    bounded_calls: list[list[str]] = []

    def gh_no_pin_in_range(argv: list[str]) -> Any:
        bounded_calls.append(argv)
        if argv[0] == "api" and f"path={PIN_PATH}" in argv[1]:
            return [{"sha": "ebfba022" + "0" * 32}]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "behind"}
        raise AssertionError(argv)

    assert first_pin_merge_after(gh_fn=gh_no_pin_in_range) is None
    assert len(bounded_calls) == 2

    # Merge-commit sync: side-branch commit touched PIN_PATH; first-parent merge commit must be chosen.
    branch_commit = "51de" + "0" * 36
    merge_commit = "9e9e" + "0" * 36

    def gh_merge_commit(argv: list[str]) -> Any:
        if argv[0] == "api" and f"path={PIN_PATH}" in argv[1]:
            return [
                {
                    "sha": branch_commit,
                    "commit": {"committer": {"date": "2026-12-30T11:00:00Z"}},
                    "parents": [{"sha": anchor}],
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/commits?"):
            return [
                {
                    "sha": merge_commit,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": anchor}, {"sha": branch_commit}],
                },
                {
                    "sha": branch_commit,
                    "commit": {"committer": {"date": "2026-12-30T11:00:00Z"}},
                    "parents": [{"sha": anchor}],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{REPO}/commits/{branch_commit}":
            return {"files": [{"filename": PIN_PATH}], "parents": [{"sha": anchor}]}
        if argv[0] == "api" and argv[1] == f"repos/{REPO}/commits/{merge_commit}":
            return {
                "files": [{"filename": PIN_PATH}],
                "parents": [{"sha": anchor}, {"sha": branch_commit}],
            }
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/contents/{PIN_PATH}"):
            ref = argv[1].split("?ref=", 1)[1]
            text = parent_pins if ref == anchor else sample_pins
            return {"content": base64.b64encode(text.encode()).decode()}
        if argv[0] == "api" and argv[1].endswith("/pulls"):
            return [{"merged_at": "2026-12-30T12:00:00Z", "base": {"ref": "main"}}]
        raise AssertionError(argv)

    merged_sync = first_pin_merge_after(gh_fn=gh_merge_commit)
    assert merged_sync is not None and merged_sync["merge_sha"] == merge_commit, merged_sync

    # Reverted pin change: oldest post-anchor pin change is still returned.
    revert_head = "eeee" + "0" * 36
    pin_merge = "cccc" + "0" * 36

    def gh_pin_reverted(argv: list[str]) -> Any:
        if argv[0] == "api" and f"path={PIN_PATH}" in argv[1]:
            return [
                {"sha": revert_head, "commit": {"committer": {"date": "2026-12-31T00:00:00Z"}}},
                {"sha": pin_merge, "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}}},
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead"}
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/commits?"):
            return [
                {
                    "sha": revert_head,
                    "commit": {"committer": {"date": "2026-12-31T00:00:00Z"}},
                    "parents": [{"sha": pin_merge}],
                },
                {
                    "sha": pin_merge,
                    "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    "parents": [{"sha": anchor}],
                },
            ]
        if argv[0] == "api" and argv[1] == f"repos/{REPO}/commits/{revert_head}":
            return {"parents": [{"sha": pin_merge}], "files": []}
        if argv[0] == "api" and argv[1] == f"repos/{REPO}/commits/{pin_merge}":
            return {"parents": [{"sha": anchor}], "files": [{"filename": PIN_PATH}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/contents/{PIN_PATH}"):
            ref = argv[1].split("?ref=", 1)[1]
            text = parent_pins if ref == anchor else sample_pins
            return {"content": base64.b64encode(text.encode()).decode()}
        if argv[0] == "api" and argv[1].endswith("/pulls"):
            return [{"merged_at": "2026-12-30T12:00:00Z", "base": {"ref": "main"}}]
        raise AssertionError(argv)

    found = first_pin_merge_after(gh_fn=gh_pin_reverted)
    assert found is not None and found["merge_sha"] == pin_merge, found

    # Merged docs PR (no open PR) -> ready without latch.
    def gh_merged_docs(argv: list[str]) -> Any:
        if argv[:2] == ["pr", "list"]:
            if "--state" in argv and argv[argv.index("--state") + 1] == "merged":
                return [
                    {
                        "number": 2501,
                        "title": f"{DOCS_PR_SEARCH} for bbbbbbbb",
                        "isDraft": False,
                        "state": "MERGED",
                        "createdAt": "2026-12-30T01:00:00Z",
                        "mergedAt": "2026-12-30T02:00:00Z",
                        "body": f"`{head}` `{RECORDER_MARKER}`",
                    }
                ]
            return []
        return gh(argv)

    merged_ready = evaluate(gh_fn=gh_merged_docs)
    assert merged_ready["ready"] is True, merged_ready
    assert merged_ready["docs_pr"]["state"] == "MERGED"

    # Recorder no-op: baseline at merge_sha already records the nine pins (without mentioning merge_sha).
    def gh_no_pr(argv: list[str]) -> Any:
        if argv[:2] == ["pr", "list"]:
            return []
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/contents/{BASELINE_DOC}"):
            doc = f"# Prior measurement\n\n{sample_marker}\n"
            return {"content": base64.b64encode(doc.encode()).decode()}
        return gh(argv)

    noop = evaluate(gh_fn=gh_no_pr)
    assert noop["ready"] is False, noop
    assert noop.get("recorder_outcome") == "no_pr_needed"
    assert noop.get("docs_pr") is None

    print("dev_tool_lint_baseline_wake selftest ok")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument(
        "--evaluate-only",
        action="store_true",
        help="Evaluate live GitHub state without writing the park-triage state file.",
    )
    args = ap.parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    result = evaluate() if args.evaluate_only else refresh()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
