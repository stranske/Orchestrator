#!/usr/bin/env python3
"""Park-triage wake probe for stranske/Orchestrator#2072.

Nearest: ci_tested_merge.py - reads GitHub CI/Gate runs for a specific ``main`` head; this module
waits for one pin-changing sync merge and lint-baseline recorder evidence, then writes a
``state_json`` file for closer-core park triage.

After merge commit ``0a106fae`` (#2069), detect the first ``main`` merge that changes
``.github/workflows/autofix-versions.env``, require green CI and Gate on that head, successful
``measure lint baseline`` and ``record lint baseline PR (main only)`` jobs on the push CI run, an
an automated ``chore(ci): record lint baseline`` PR from ``record-lint-baseline`` (open, or
merged/closed after review), or a recorder no-op when ``docs/CI_LINT_BASELINE.md`` on ``main`` already
records the sync merge, and no separately merged manual baseline-only PR in the evidence window.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
import time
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


def _main_commits(*, gh_fn: Callable[[list[str]], Any]) -> list[dict[str, Any]]:
    commits: list[dict[str, Any]] = []
    page = 1
    while page <= 10:
        query = f"repos/{REPO}/commits?sha=main&per_page=100&page={page}"
        batch = _gh_json(["api", query], gh_fn=gh_fn)
        if not isinstance(batch, list) or not batch:
            break
        commits.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    return commits


def _commit_touches_pin(commit_sha: str, *, gh_fn: Callable[[list[str]], Any]) -> bool:
    detail = _gh_json(["api", f"repos/{REPO}/commits/{commit_sha}"], gh_fn=gh_fn)
    files = detail.get("files") if isinstance(detail, dict) else None
    if not isinstance(files, list):
        return False
    return any(str(row.get("filename") or "") == PIN_PATH for row in files)


def _compare_touches_pin(compared: dict[str, Any]) -> bool:
    files = compared.get("files")
    if not isinstance(files, list):
        return False
    return any(str(row.get("filename") or "") == PIN_PATH for row in files)


def first_pin_merge_after(
    after_sha: str = AFTER_MERGE_SHA, *, gh_fn: Callable[[list[str]], Any]
) -> dict[str, Any] | None:
    """Oldest ``main`` commit after ``after_sha`` that changed ``PIN_PATH``, or None.

    Uses one ``compare`` from ``after_sha`` to ``main``; if the pin file never changed in
    that range, returns without per-commit history walks.
    """
    on_main = _main_commits(gh_fn=gh_fn)
    if not on_main:
        return None
    head_row = on_main[0]
    head = str((head_row.get("sha") or ""))[:40]
    if not head or head.startswith(after_sha):
        return None
    compared = _gh_json(
        ["api", f"repos/{REPO}/compare/{after_sha}...{head}"],
        gh_fn=gh_fn,
    )
    status = str(compared.get("status") or "")
    if status not in {"ahead", "identical"}:
        return None
    # Net compare files omit PIN_PATH when a pin change was reverted; walk compare commits anyway.
    commits = compared.get("commits")
    if not isinstance(commits, list):
        commits = []
    for row in commits:
        sha = str((row.get("sha") or ""))[:40]
        if not sha or sha.startswith(after_sha):
            continue
        if _commit_touches_pin(sha, gh_fn=gh_fn):
            return {
                "merge_sha": sha,
                "committed_at": row.get("commit", {}).get("committer", {}).get("date"),
            }
    if commits or not _compare_touches_pin(compared):
        return None
    for row in reversed(on_main):
        sha = str((row.get("sha") or ""))[:40]
        if not sha or sha.startswith(after_sha):
            continue
        if _commit_touches_pin(sha, gh_fn=gh_fn):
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


def _docs_pr_matches_merge(
    row: dict[str, Any],
    *,
    after_merge_at: str | None,
    merge_sha: str,
    require_open: bool,
) -> bool:
    state = str(row.get("state") or "").upper()
    if require_open:
        if row.get("isDraft") or state != "OPEN":
            return False
    elif state not in {"MERGED", "CLOSED", "OPEN"}:
        return False
    if state == "CLOSED" and not row.get("mergedAt"):
        return False
    body = str(row.get("body") or "")
    if RECORDER_MARKER not in body or merge_sha not in body:
        return False
    if after_merge_at and str(row.get("createdAt") or "") < after_merge_at:
        return False
    return True


def _automated_docs_pr(
    *,
    gh_fn: Callable[[list[str]], Any],
    after_merge_at: str | None,
    merge_sha: str,
) -> dict[str, Any] | None:
    # gh pr list --head takes a bare branch name, not owner:branch (see gh pr list --help).
    head_branch = f"chore/lint-baseline-{merge_sha[:12]}"
    for state in ("open", "merged", "closed"):
        items = _gh_json(
            [
                "pr",
                "list",
                "-R",
                REPO,
                "--head",
                head_branch,
                "--state",
                state,
                "--json",
                "number,title,isDraft,body,createdAt,state,mergedAt",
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
                require_open=state == "open",
            ):
                return row
    return None


def _baseline_doc_on_main(*, gh_fn: Callable[[list[str]], Any]) -> str:
    path = BASELINE_DOC.replace("\\", "/")
    payload = _gh_json(["api", f"repos/{REPO}/contents/{path}?ref=main"], gh_fn=gh_fn)
    if not isinstance(payload, dict):
        return ""
    encoded = payload.get("content")
    if not isinstance(encoded, str):
        return ""
    return base64.b64decode(encoded).decode("utf-8", errors="replace")


def _baseline_doc_records_merge(merge_sha: str, doc: str) -> bool:
    if not merge_sha or not doc:
        return False
    return f"`{merge_sha}`" in doc or merge_sha in doc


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
            continue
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
    merge_at = merge.get("committed_at")
    docs = _automated_docs_pr(gh_fn=gh, after_merge_at=merge_at, merge_sha=head)
    window_end: str | None = None
    if docs is not None:
        out["docs_pr"] = {
            "number": docs.get("number"),
            "title": docs.get("title"),
            "isDraft": docs.get("isDraft"),
            "state": docs.get("state"),
        }
        window_end = str(docs.get("createdAt") or docs.get("mergedAt") or "")
    else:
        doc = _baseline_doc_on_main(gh_fn=gh)
        if _baseline_doc_records_merge(head, doc):
            out["recorder_outcome"] = "no_pr_needed"
            window_end = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))
        else:
            out["reason"] = (
                "no automated record-lint-baseline docs PR or on-main baseline for merge"
            )
            return out
    manual = _manual_baseline_pr_between(
        gh_fn=gh,
        merge_at=merge_at,
        docs_created_at=window_end,
    )
    if manual is not None:
        out["reason"] = f"manual baseline PR #{manual.get('number')} between sync merge and docs PR"
        out["manual_baseline_pr"] = manual.get("number")
        return out
    out["ready"] = True
    out["reason"] = (
        "evidence complete"
        if docs is not None
        else "recorder no-op; baseline already records merge"
    )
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


def refresh(
    *, gh_fn: Callable[[list[str]], Any] | None = None, state_dir: Path | None = None
) -> dict[str, Any]:
    evaluation = evaluate(gh_fn=gh_fn)
    prev = _read_previous_state(state_dir)
    prev_merge = (prev or {}).get("sync_merge") or {}
    eval_merge = evaluation.get("sync_merge") or {}
    if (
        not evaluation.get("ready")
        and prev
        and prev.get("ready")
        and prev_merge.get("merge_sha")
        and prev_merge.get("merge_sha") == eval_merge.get("merge_sha")
    ):
        evaluation = {
            **evaluation,
            "ready": True,
            "reason": "evidence latched",
            "latched_from_evaluated_at": prev.get("evaluated_at"),
        }
    write_state(evaluation, state_dir=state_dir)
    return evaluation


def _selftest() -> None:
    calls: list[list[str]] = []

    head = "bbbb" + "0" * 36

    def gh(argv: list[str]) -> Any:
        calls.append(argv)
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/commits?"):
            return [
                {
                    "sha": head,
                    "commit": {"committer": {"date": "2026-12-30T00:00:00Z"}},
                },
                {
                    "sha": AFTER_MERGE_SHA + "0" * 32,
                    "commit": {"committer": {"date": "2026-12-24T00:00:00Z"}},
                },
            ]
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/commits/{head}"):
            return {"files": [{"filename": PIN_PATH}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/compare/"):
            return {
                "status": "ahead",
                "files": [{"filename": PIN_PATH}],
                "commits": [
                    {
                        "sha": head,
                        "commit": {"committer": {"date": "2026-12-30T00:00:00Z"}},
                    }
                ],
            }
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
            if state == "open":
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
        if argv[:2] == ["pr", "list"] and "merged" in argv:
            return []
        raise AssertionError(f"unexpected gh call: {argv}")

    good = evaluate(gh_fn=gh)
    assert good["ready"] is True, good
    assert good["docs_pr"]["number"] == 2400
    open_pr_lists = [
        c
        for c in calls
        if c[:2] == ["pr", "list"] and "--state" in c and c[c.index("--state") + 1] == "open"
    ]
    assert len(open_pr_lists) == 1
    head_idx = open_pr_lists[0].index("--head")
    assert open_pr_lists[0][head_idx + 1] == f"chore/lint-baseline-{head[:12]}"
    assert ":" not in open_pr_lists[0][head_idx + 1]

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

    bounded_calls: list[list[str]] = []

    def gh_no_pin_in_range(argv: list[str]) -> Any:
        bounded_calls.append(argv)
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/commits?"):
            return [
                {
                    "sha": "dddd" + "0" * 36,
                    "commit": {"committer": {"date": "2026-12-30T00:00:00Z"}},
                }
            ]
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {"status": "ahead", "files": [], "commits": []}
        raise AssertionError(argv)

    assert first_pin_merge_after(gh_fn=gh_no_pin_in_range) is None
    compare_hits = [c for c in bounded_calls if "/compare/" in c[1]]
    detail_hits = [
        c
        for c in bounded_calls
        if c[0] == "api" and c[1].startswith(f"repos/{REPO}/commits/") and "?" not in c[1]
    ]
    assert len(compare_hits) == 1
    assert detail_hits == []

    revert_head = "eeee" + "0" * 36
    pin_merge = "cccc" + "0" * 36

    def gh_pin_reverted(argv: list[str]) -> Any:
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/commits?"):
            return [
                {"sha": revert_head, "commit": {"committer": {"date": "2026-12-31T00:00:00Z"}}},
                {"sha": pin_merge, "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}}},
            ]
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/commits/{pin_merge}"):
            return {"files": [{"filename": PIN_PATH}]}
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/commits/{revert_head}"):
            return {"files": []}
        if argv[0] == "api" and "/compare/" in argv[1]:
            return {
                "status": "ahead",
                "files": [],
                "commits": [
                    {
                        "sha": pin_merge,
                        "commit": {"committer": {"date": "2026-12-30T12:00:00Z"}},
                    },
                    {
                        "sha": revert_head,
                        "commit": {"committer": {"date": "2026-12-31T00:00:00Z"}},
                    },
                ],
            }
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

    # Recorder no-op: baseline on main already names merge; no PR lists needed.
    calls_no_pr: list[list[str]] = []

    def gh_no_pr(argv: list[str]) -> Any:
        calls_no_pr.append(argv)
        if argv[:2] == ["pr", "list"] and "open" in argv:
            return []
        if argv[:2] == ["pr", "list"]:
            return []
        if argv[0] == "api" and argv[1].startswith(f"repos/{REPO}/contents/"):
            text = f"Measured automatically on `main` commit `{head}` (Python 3.14) using"
            payload = {"content": base64.b64encode(text.encode()).decode()}
            return payload
        return gh(argv)

    noop = evaluate(gh_fn=gh_no_pr)
    assert noop["ready"] is True, noop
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
