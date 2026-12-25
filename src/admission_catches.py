#!/usr/bin/env python3
"""What the capability admission gate actually caught (owner decision 2026-12-25).

Until that date the gate's row counted every registered capability that stood complete as a success, so it
could only ever read `works`. Its work is a CATCH: an incomplete capability stopped before it landed.

Two records, both written where the gate runs:
- CI. A pull request that touches `src/capabilities.py` and whose ci.yml run failed on one of GATE_TESTS.
  GitHub deletes job logs after 90 days and the owner's test runs to 2027-06-30, so each red run is read
  once, in the weekly review, and its answer is kept in `$ORCH_STATE_DIR/admission-catches.json`. A run
  whose log was not read stays `pending` and is tried again.
- The preflight. A capability whose recorded `--preflight` named a missing part and whose later preflight
  did not (`capability_admission.preflight_runs_path`).

A PULL REQUEST THAT EDITED THE GATE ITSELF IS NOT A CATCH: there the gate was being changed, not obeyed.
It is listed as `gate_edited`.

Nearest: capability_admission.py - that one judges the capabilities as they stand now; this one reads
which red CI runs and preflights it stopped, and keeps the answers after GitHub deletes the logs.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import capabilities

CAPABILITY_ID = "capability-admission-gate"
REPO = "stranske/Orchestrator"
DECIDED_AT = 1798156800  # 2026-12-25T00:00Z
STATE_NAME = "admission-catches.json"
STATE_ENV = "ORCH_ADMISSION_CATCHES"
# The first is what CI can judge; the second skips on CI's bootstrapped ledger and is kept for a runner
# that has one.
GATE_TESTS = (
    "test_a_new_declaration_carries_every_part_it_can_declare",
    "test_new_capabilities_carry_all_required_parts",
)
FAILED_LINE = re.compile(r"FAILED \S*::(?:" + "|".join(GATE_TESTS) + r")\b")
DECLARATIONS = "src/capabilities.py"
GATE_FILES = frozenset({"src/capability_admission.py", "tests/test_capability_admission.py"})
NEEDED = 5
SEARCH_CAP = 1000  # GitHub returns no more than this from one search
Gh = Callable[[list[str]], tuple[bool, str, str]]


def state_path() -> Path:
    override = os.environ.get(STATE_ENV)
    root = Path(os.environ.get("ORCH_STATE_DIR") or Path.home() / ".codex" / "orchestrator")
    return Path(override) if override else root / STATE_NAME


def load(path: Path | None = None) -> dict[str, Any] | None:
    """The kept answers; None when the file is absent or unreadable (unmeasured, never zero)."""
    try:
        state = json.loads((path or state_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return state if isinstance(state, dict) and isinstance(state.get("runs"), dict) else None


def _json(gh: Gh, args: list[str]) -> Any:
    ok, raw, err = gh(args)
    if not ok:
        raise ValueError(f"gh {args[:2]}: {str(err)[:120]}")
    return json.loads(raw)


def _pull_requests(gh: Gh, since: int, updated_since: int) -> list[dict]:
    """Every PR created since `since`, and touched since `updated_since`, that changes the declarations
    file. A PR with more than 100 files is kept: the part of its list not returned may hold it."""

    def day(ts: int) -> str:
        return time.strftime("%Y-%m-%d", time.gmtime(ts))

    text = f"repo:{REPO} is:pr created:>={day(since)} updated:>={day(updated_since)}"
    out: list[dict] = []
    cursor = ""
    while True:
        query = (
            "query{search(type:ISSUE,first:50,query:"
            + json.dumps(text)
            + (f",after:{json.dumps(cursor)}" if cursor else "")
            + "){issueCount pageInfo{hasNextPage endCursor}nodes{... on PullRequest{number state "
            "headRefName files(first:100){pageInfo{hasNextPage}nodes{path}}}}}}"
        )
        data = _json(gh, ["api", "graphql", "-f", "query=" + query])
        if data.get("errors"):
            raise ValueError("pull request search returned errors")
        page = data["data"]["search"]
        if int(page["issueCount"]) > SEARCH_CAP:
            raise ValueError(f"{page['issueCount']} pull requests, more than one search returns")
        for node in page["nodes"]:
            files = {f["path"] for f in node["files"]["nodes"]}
            if DECLARATIONS in files or node["files"]["pageInfo"]["hasNextPage"]:
                out.append(
                    {
                        "pr": int(node["number"]),
                        "state": node["state"],
                        "branch": node["headRefName"],
                        "gate_edited": bool(files & GATE_FILES),
                    }
                )
        if not page["pageInfo"]["hasNextPage"]:
            return out
        cursor = page["pageInfo"]["endCursor"]


def _run_failed_on_gate(gh: Gh, run_id: int) -> bool:
    jobs = _json(gh, ["api", f"repos/{REPO}/actions/runs/{run_id}/jobs?per_page=100"])
    if int(jobs.get("total_count") or 0) > len(jobs["jobs"]):
        raise ValueError(f"run {run_id}: job list cut short")
    for job in jobs["jobs"]:
        if job.get("conclusion") != "failure":
            continue
        ok, log, err = gh(["api", f"repos/{REPO}/actions/jobs/{job['id']}/logs"])
        if not ok:
            raise ValueError(f"job {job['id']} log: {str(err)[:80]}")
        if FAILED_LINE.search(log):
            return True
    return False


def _red_runs(gh: Gh, branch: str) -> list[int]:
    listed = _json(
        gh,
        [
            "api",
            "-X",
            "GET",
            f"repos/{REPO}/actions/workflows/ci.yml/runs",
            "-f",
            f"branch={branch}",
            "-f",
            "status=failure",
            "-f",
            "per_page=100",
        ],
    )
    return [int(run["id"]) for run in listed["workflow_runs"]]


def scan(gh: Gh, *, now: int | None = None, path: Path | None = None) -> dict[str, Any]:
    """Read every red ci.yml run not read yet and keep the answers. Called by the weekly review.

    Only PRs touched since the last scan are listed, so the search stays small. A run whose log was not
    read is kept as `pending` and tried again next time, whether or not its PR moves."""
    from concurrent.futures import ThreadPoolExecutor

    now = int(time.time() if now is None else now)
    path = path or state_path()
    state = load(path) or {"runs": {}}
    last = int(state.get("scanned_at") or DECIDED_AT)
    # A stamp from a clock ahead of this one would list nothing, for ever.
    pulls = _pull_requests(gh, DECIDED_AT, last if last <= now else DECIDED_AT)
    todo: dict[str, dict] = dict(state.get("pending") or {})
    latest = {pull["pr"]: pull for pull in pulls}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for pull, runs in zip(pulls, pool.map(lambda p: _red_runs(gh, p["branch"]), pulls)):
            todo.update({str(r): pull for r in runs if str(r) not in state["runs"]})

        def read(entry: tuple[str, dict]) -> bool | None:
            try:
                return _run_failed_on_gate(gh, int(entry[0]))
            except (ValueError, KeyError, TypeError):
                return None

        pending: dict[str, dict] = {}
        for (run_id, pull), failed in zip(todo.items(), pool.map(read, todo.items())):
            if failed is None:
                pending[run_id] = pull
            else:
                state["runs"][run_id] = {**pull, "failed_on_gate": failed}
    for run in state["runs"].values():
        run.update(latest.get(run["pr"]) or {})  # a PR that has since merged, closed or grown
    state.update(scanned_at=now, pending=pending)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    return state


def preflight_catches(since: int, now: int, *, path: Path | None = None) -> list[str]:
    """Capabilities whose recorded preflight named a missing part and whose later one named none."""
    import capability_admission

    path = path or capability_admission.preflight_runs_path()
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    blocked: set[str] = set()
    caught: set[str] = set()
    for line in lines:
        try:
            row = json.loads(line)
            cid, missing = str(row["capability_id"]), row["missing"]
            inside = since <= int(row["ts"]) <= now
        except (ValueError, KeyError, TypeError):
            continue  # a line from before the record carried `missing` answers nothing
        if not inside:
            continue
        if missing:
            blocked.add(cid)
        elif cid in blocked:
            caught.add(cid)
    return sorted(caught)


def catches(since: int, now: int, *, state: Mapping[str, Any] | None = None) -> dict | None:
    """{caught, completed, gate_edited, names}; None when no scan has been kept (unmeasured)."""
    state = load() if state is None else state
    if state is None or not state.get("scanned_at"):
        return None
    hits: dict[int, dict] = {}
    for run in state["runs"].values():
        if run.get("failed_on_gate"):
            hits[int(run["pr"])] = run
    real = {pr: run for pr, run in hits.items() if not run.get("gate_edited")}
    early = preflight_catches(max(since, DECIDED_AT), now)
    return {
        "caught": len(real) + len(early),
        # Stopped for good, or completed and landed: only an open PR has not settled yet.
        "completed": sum(run.get("state") != "OPEN" for run in real.values()) + len(early),
        "gate_edited": len(hits) - len(real),
        "unread": len(state.get("pending") or {}),
        "scanned_at": int(state["scanned_at"]),
        "names": [f"#{pr}" for pr in sorted(real)] + early,
    }


def registered_since(ledger: Mapping[str, Any], since: int, now: int) -> list[str]:
    return sorted(
        cid
        for cid, cap in ledger.items()
        if any(
            event.get("type") in ("declaration_registered", "gate_registered")
            and since <= int(event.get("timestamp") or 0) <= now
            for event in cap.get("event_history") or []
        )
    )


def reading(*, now: int, stop: int | None = None) -> dict[str, str]:
    """The owner's test: a real catch before five new capabilities or the stop, else the gate retires."""
    got = catches(DECIDED_AT, now)
    if got is None:
        return {"state": "unmeasured", "line": "no scan of the gate's catches has been kept yet"}
    new = registered_since(capabilities.load_declared(capabilities.REG), DECIDED_AT, now)
    line = (
        f"real catches {got['caught']} ({', '.join(got['names']) or 'none'}); new capabilities "
        f"{len(new)} of {NEEDED}; blocks where the gate was at fault {got['gate_edited']}"
    )
    if got["caught"]:
        return {"state": "pass", "line": line}
    if got["unread"]:
        return {"state": "unmeasured", "line": f"{line}; {got['unread']} red runs unread"}
    if len(new) >= NEEDED or (stop is not None and now >= stop):
        return {"state": "fail", "line": line}
    return {"state": "waiting", "line": line}


def main() -> int:
    state = None
    if "--scan" in sys.argv:
        import switch_review

        state = scan(switch_review._gh_call)
    print(json.dumps(catches(DECIDED_AT, int(time.time()), state=state), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
