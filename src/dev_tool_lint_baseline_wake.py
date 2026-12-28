#!/usr/bin/env python3
"""Park-triage wake probe for stranske/Orchestrator#2072.

Nearest: capability_outcome_bridge.py - cross-repo GitHub observation rails that credit external
CI; this module evaluates one parked-backlog condition and writes a ``state_json`` file for
closer-core park triage.

After merge commit ``0a106fae`` (#2069), detect the first ``main`` merge that changes
``.github/workflows/autofix-versions.env``, require green CI and Gate on that head, successful
``measure lint baseline`` and ``record lint baseline PR (main only)`` jobs on the push CI run, an
open non-draft automated ``chore(ci): record lint baseline`` PR from ``record-lint-baseline``, and
no separately merged manual baseline-only PR between the sync merge and that docs PR.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

import paths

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


def default_gh_json(argv: list[str]) -> Any:
    proc = subprocess.run(
        ["gh", *argv],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or proc.stdout or "gh failed").strip()[:240])
    return json.loads(proc.stdout or "null")


def _commits_touching_pins(*, gh_fn: Callable[[list[str]], Any]) -> list[dict[str, Any]]:
    commits: list[dict[str, Any]] = []
    page = 1
    while page <= 10:
        query = f"repos/{REPO}/commits?sha=main&path={PIN_PATH}&per_page=100&page={page}"
        batch = _gh_json(["api", query], gh_fn=gh_fn)
        if not isinstance(batch, list) or not batch:
            break
        commits.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return commits


def _is_after(after_sha: str, commit_sha: str, *, gh_fn: Callable[[list[str]], Any]) -> bool:
    if not commit_sha or commit_sha.startswith(after_sha):
        return False
    compared = _gh_json(
        ["api", f"repos/{REPO}/compare/{after_sha}...{commit_sha}"],
        gh_fn=gh_fn,
    )
    status = str(compared.get("status") or "")
    return status in {"ahead", "identical"} and commit_sha != after_sha


def first_pin_merge_after(
    after_sha: str = AFTER_MERGE_SHA, *, gh_fn: Callable[[list[str]], Any]
) -> dict[str, Any] | None:
    """Oldest main commit after ``after_sha`` that changed ``PIN_PATH``, or None."""
    touching = _commits_touching_pins(gh_fn=gh_fn)
    oldest_first = list(reversed(touching))
    for row in oldest_first:
        sha = str((row.get("sha") or ""))[:40]
        if not sha:
            continue
        if _is_after(after_sha, sha, gh_fn=gh_fn):
            return {
                "merge_sha": sha,
                "committed_at": row.get("commit", {}).get("committer", {}).get("date"),
            }
    return None


def _run_for_head(
    workflow: str,
    head_sha: str,
    *,
    gh_fn: Callable[[list[str]], Any],
) -> dict[str, Any] | None:
    runs = _gh_json(
        [
            "run",
            "list",
            "-R",
            REPO,
            "-w",
            workflow,
            "-b",
            "main",
            "--json",
            "databaseId,headSha,conclusion,status",
            "--limit",
            "30",
        ],
        gh_fn=gh_fn,
    )
    if not isinstance(runs, list):
        return None
    for run in runs:
        if str(run.get("headSha") or "").startswith(head_sha):
            return run
    return None


def _lint_baseline_jobs_ok(run_id: int, *, gh_fn: Callable[[list[str]], Any]) -> tuple[bool, str]:
    payload = _gh_json(
        ["run", "view", str(run_id), "-R", REPO, "--json", "jobs"],
        gh_fn=gh_fn,
    )
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list):
        return False, "ci jobs unreadable"
    by_name = {str(j.get("name") or ""): str(j.get("conclusion") or "") for j in jobs}
    missing = [name for name in (MEASURE_JOB, RECORD_JOB) if name not in by_name]
    if missing:
        return False, f"missing jobs: {', '.join(missing)}"
    bad = [name for name in (MEASURE_JOB, RECORD_JOB) if by_name[name] != "success"]
    if bad:
        return False, f"jobs not success: {', '.join(f'{n}={by_name[n]}' for n in bad)}"
    return True, "lint baseline jobs success"


def _automated_docs_pr(
    *,
    gh_fn: Callable[[list[str]], Any],
    after_merge_at: str | None,
) -> dict[str, Any] | None:
    items = _gh_json(
        [
            "search",
            "prs",
            "-R",
            REPO,
            DOCS_PR_SEARCH,
            "state:open",
            "--json",
            "number,title,isDraft,body,createdAt,state",
        ],
        gh_fn=gh_fn,
    )
    if not isinstance(items, list):
        return None
    for row in items:
        if row.get("isDraft") or str(row.get("state") or "").upper() != "OPEN":
            continue
        body = str(row.get("body") or "")
        if RECORDER_MARKER not in body and "ci.yml" not in body:
            continue
        if after_merge_at and str(row.get("createdAt") or "") < after_merge_at:
            continue
        return row
    return None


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
            "search",
            "prs",
            "-R",
            REPO,
            DOCS_PR_SEARCH,
            "is:merged",
            "--json",
            "number,title,body,mergedAt,files",
            "--limit",
            "20",
        ],
        gh_fn=gh_fn,
    )
    if not isinstance(merged, list):
        return None
    for row in merged:
        merged_at = str(row.get("mergedAt") or "")
        if not (merge_at <= merged_at <= docs_created_at):
            continue
        body = str(row.get("body") or "")
        if RECORDER_MARKER in body:
            continue
        files = row.get("files") or []
        if isinstance(files, list) and files == [BASELINE_DOC]:
            return row
        # Search results may omit files; treat non-recorder chore PR as manual suspicion.
        if RECORDER_MARKER not in body:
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
    out["gate_run"] = {"databaseId": gate.get("databaseId"), "conclusion": gate.get("conclusion")}
    if str(gate.get("conclusion") or "") != "success":
        out["reason"] = f"Gate conclusion {gate.get('conclusion')!r}"
        return out
    jobs_ok, jobs_note = _lint_baseline_jobs_ok(int(ci["databaseId"]), gh_fn=gh)
    out["lint_baseline_jobs"] = jobs_note
    if not jobs_ok:
        out["reason"] = jobs_note
        return out
    docs = _automated_docs_pr(gh_fn=gh, after_merge_at=merge.get("committed_at"))
    if docs is None:
        out["reason"] = "no open non-draft automated record-lint-baseline docs PR"
        return out
    out["docs_pr"] = {
        "number": docs.get("number"),
        "title": docs.get("title"),
        "isDraft": docs.get("isDraft"),
        "state": docs.get("state"),
    }
    manual = _manual_baseline_pr_between(
        gh_fn=gh,
        merge_at=merge.get("committed_at"),
        docs_created_at=str(docs.get("createdAt") or ""),
    )
    if manual is not None:
        out["reason"] = f"manual baseline PR #{manual.get('number')} between sync merge and docs PR"
        out["manual_baseline_pr"] = manual.get("number")
        return out
    out["ready"] = True
    out["reason"] = "evidence complete"
    return out


def state_path(state_dir: Path | None = None) -> Path:
    root = state_dir or Path(
        os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator")
    )
    return root / STATE_REL


def write_state(evaluation: dict[str, Any], *, state_dir: Path | None = None) -> Path:
    dest = state_path(state_dir)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(evaluation, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(dest)
    return dest


def refresh(
    *, gh_fn: Callable[[list[str]], Any] | None = None, state_dir: Path | None = None
) -> dict[str, Any]:
    evaluation = evaluate(gh_fn=gh_fn)
    write_state(evaluation, state_dir=state_dir)
    return evaluation


def _selftest() -> None:
    calls: list[list[str]] = []

    def gh(argv: list[str]) -> Any:
        calls.append(argv)
        api = argv[:2]
        if api[0] == "api" and api[1].startswith(f"repos/{REPO}/commits?"):
            return [
                {
                    "sha": "bbbb" + "0" * 36,
                    "commit": {"committer": {"date": "2026-12-30T00:00:00Z"}},
                },
                {
                    "sha": AFTER_MERGE_SHA + "0" * 32,
                    "commit": {"committer": {"date": "2026-12-24T00:00:00Z"}},
                },
            ]
        if api[1].startswith(f"repos/{REPO}/compare/"):
            return {"status": "ahead"}
        if api == ["run", "list"]:
            return [
                {
                    "databaseId": 9001,
                    "headSha": "bbbb" + "0" * 36,
                    "conclusion": "success",
                    "status": "completed",
                }
            ]
        if api == ["run", "view"]:
            return {
                "jobs": [
                    {"name": MEASURE_JOB, "conclusion": "success"},
                    {"name": RECORD_JOB, "conclusion": "success"},
                ]
            }
        if api == ["search", "prs"] and "state:open" in argv:
            return [
                {
                    "number": 2400,
                    "title": f"{DOCS_PR_SEARCH} for bbbbbbbb",
                    "isDraft": False,
                    "state": "OPEN",
                    "createdAt": "2026-12-30T01:00:00Z",
                    "body": f"Generated by `ci.yml` (`{RECORDER_MARKER}`) from the artifact.",
                }
            ]
        if api == ["search", "prs"] and "is:merged" in argv:
            return []
        raise AssertionError(f"unexpected gh call: {argv}")

    good = evaluate(gh_fn=gh)
    assert good["ready"] is True, good
    assert good["docs_pr"]["number"] == 2400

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

    # Live git on this worktree should find no pin merge yet (issue #2072 precondition).
    proc = subprocess.run(
        [
            "git",
            "-C",
            str(paths.REPO_ROOT),
            "log",
            "--reverse",
            f"{AFTER_MERGE_SHA}..HEAD",
            "--format=%H",
            "--",
            PIN_PATH,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.stdout.strip() == "", proc.stdout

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
