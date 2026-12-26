#!/usr/bin/env python3
"""What the capability admission gate actually caught (owner decision 2026-12-25).

Until that date the gate's row counted every registered capability that stood complete as a success, so it
could only ever read `works`. Its work is a CATCH: an incomplete capability stopped before it landed.

Two records, both written where the gate runs:
- CI. A ci.yml run that failed on one of GATE_TESTS for a commit that changed `src/capabilities.py`.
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
from datetime import datetime, timezone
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
SEARCH_CAP = 1000  # GitHub returns no more than this from one listing
DIFF_CAP = 300  # nor more files than this from one comparison
OVERLAP_S = (
    7 * 86_400
)  # a run listed by its creation may have ended, or been run again, after a scan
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


def _red_runs(gh: Gh, since: int) -> dict[str, dict]:
    """Every pull request run of ci.yml created since `since` that ended red, by run id."""
    created = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(since))
    out: dict[str, dict] = {}
    for page in range(1, SEARCH_CAP // 100 + 1):
        listed = _json(
            gh,
            [
                "api",
                "-X",
                "GET",
                f"repos/{REPO}/actions/workflows/ci.yml/runs",
                "-f",
                "event=pull_request",
                "-f",
                "status=failure",
                "-f",
                f"created=>={created}",
                "-f",
                "per_page=100",
                "-f",
                f"page={page}",
            ],
        )
        if int(listed["total_count"]) > SEARCH_CAP:
            raise ValueError(f"{listed['total_count']} red runs, more than one listing returns")
        for run in listed["workflow_runs"]:
            out[str(run["id"])] = {
                "branch": run["head_branch"],
                "owner": run["head_repository"]["owner"]["login"],
                "sha": run["head_sha"],
                "created_at": run["created_at"],
            }
        if len(listed["workflow_runs"]) < 100:
            break
    return out


def _pull_state(pull: Mapping[str, Any]) -> str:
    return "MERGED" if pull.get("merged_at") else str(pull["state"]).upper()


def _changed_files(gh: Gh, sha: str) -> set[str]:
    """What the branch had changed at `sha`. GitHub cuts the list at DIFF_CAP files; past that the files
    this module asks about are compared one by one, so a long list still gets an answer."""
    diff = _json(gh, ["api", f"repos/{REPO}/compare/main...{sha}"])
    if len(diff["files"]) < DIFF_CAP:
        return {f["filename"] for f in diff["files"]}

    def blob(name: str, ref: str) -> str:
        return str(_json(gh, ["api", f"repos/{REPO}/contents/{name}?ref={ref}"])["sha"])

    base = diff["merge_base_commit"]["sha"]
    return {n for n in {DECLARATIONS, *GATE_FILES} if blob(n, sha) != blob(n, base)}


def _judge(gh: Gh, run_id: str, run: Mapping[str, Any]) -> dict[str, Any]:
    """The kept answer for one red run. Raises when any part of it was not read.

    The files are those the branch had changed AT THIS COMMIT: a declaration withdrawn since is still a
    catch, and a run that is red because main itself is broken is not one."""
    if not _run_failed_on_gate(gh, int(run_id)):
        return {**run, "failed_on_gate": False}
    files = _changed_files(gh, run["sha"])
    pulls = _json(
        gh,
        [
            "api",
            "-X",
            "GET",
            f"repos/{REPO}/pulls",
            "-f",
            f"head={run['owner']}:{run['branch']}",
            "-f",
            "state=all",
            "-f",
            "per_page=100",
        ],
    )
    # A branch name can be used again: the run belongs to the newest PR opened before it.
    pull = max((p for p in pulls if p["created_at"] <= run["created_at"]), key=_opened)
    return {
        **run,
        "failed_on_gate": DECLARATIONS in files,
        "gate_edited": bool(files & GATE_FILES),
        "pr": int(pull["number"]),
        "state": _pull_state(pull),
    }


def _opened(pull: Mapping[str, Any]) -> str:
    return str(pull["created_at"])


def scan(gh: Gh, *, now: int | None = None, path: Path | None = None) -> dict[str, Any]:
    """Read every red ci.yml run not read yet and keep the answers. Called by the weekly review.

    It starts from the runs, never from what a pull request changes today, which may no longer include
    the declaration the gate stopped. A run whose log was not read is kept as `pending` and tried again
    next time."""
    from concurrent.futures import ThreadPoolExecutor

    now = int(time.time() if now is None else now)
    path = path or state_path()
    state = load(path) or {"runs": {}}
    last = int(state.get("scanned_at") or DECIDED_AT)
    # A stamp from a clock ahead of this one would list nothing, for ever.
    since = max(DECIDED_AT, last - OVERLAP_S) if last <= now else DECIDED_AT
    todo = {**(state.get("pending") or {}), **_red_runs(gh, since)}
    todo = {run_id: run for run_id, run in todo.items() if run_id not in state["runs"]}

    def read(entry: tuple[str, dict]) -> dict | None:
        try:
            return _judge(gh, *entry)
        except (ValueError, KeyError, TypeError):
            return None

    def refresh(number: int) -> str:
        return _pull_state(_json(gh, ["api", f"repos/{REPO}/pulls/{number}"]))

    pending: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        # A caught PR that has since merged, closed or opened again.
        moving = {
            int(run["pr"])
            for run in state["runs"].values()
            if run.get("failed_on_gate") and run.get("state") != "MERGED"
        }
        states = dict(zip(moving, pool.map(refresh, moving)))
        for run in state["runs"].values():
            if run.get("pr") in states:
                run["state"] = states[run["pr"]]
        for (run_id, run), judged in zip(todo.items(), pool.map(read, todo.items())):
            if judged is None:
                pending[run_id] = run
            else:
                state["runs"][run_id] = judged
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


def _parse_ts(value: Any) -> int | None:
    """UTC epoch seconds for a GitHub ISO-8601 timestamp (or numeric epoch), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def catches(since: int, now: int, *, state: Mapping[str, Any] | None = None) -> dict | None:
    """{caught, completed, gate_edited, names}; None when no scan has been kept (unmeasured)."""
    state = load() if state is None else state
    if state is None or not state.get("scanned_at"):
        return None
    lo = max(since, DECIDED_AT)
    gate_edited_prs = {
        int(run["pr"])
        for run in state["runs"].values()
        if run.get("gate_edited") and run.get("pr") is not None
    }
    unknown_ts = 0
    hits: dict[int, dict] = {}
    for run in state["runs"].values():
        if not run.get("failed_on_gate"):
            continue
        pr = int(run["pr"])
        ts = _parse_ts(run.get("created_at"))
        if ts is None:
            if not run.get("gate_edited") and pr not in gate_edited_prs:
                unknown_ts += 1
            continue
        if not (lo <= ts <= now):
            continue
        prev = hits.get(pr)
        prev_ts = _parse_ts(prev.get("created_at")) if prev is not None else None
        if prev is None or prev_ts is None or ts >= prev_ts:
            hits[pr] = run
    real = {
        pr: run
        for pr, run in hits.items()
        if not run.get("gate_edited") and pr not in gate_edited_prs
    }
    early = preflight_catches(lo, now)
    unread = unknown_ts + sum(
        1
        for run in (state.get("pending") or {}).values()
        if (ts := _parse_ts(run.get("created_at"))) is None or lo <= ts <= now
    )
    return {
        "caught": len(real) + len(early),
        # Stopped for good (CLOSED), or completed and landed (MERGED): only an open PR has not
        # settled yet.
        "completed": sum(run.get("state") in ("MERGED", "CLOSED") for run in real.values())
        + len(early),
        "gate_edited": len(hits) - len(real),
        "unread": unread,
        "scanned_at": int(state["scanned_at"]),
        "names": [f"#{pr}" for pr in sorted(real)] + early,
    }


def registered_since(ledger: Mapping[str, Any], since: int, now: int) -> dict[str, int]:
    """{capability: when it was registered} for each one registered in the window."""
    out: dict[str, int] = {}
    for cid, cap in ledger.items():
        for event in cap.get("event_history") or []:
            at = int(event.get("timestamp") or 0)
            if event.get("type") in ("declaration_registered", "gate_registered"):
                if since <= at <= now:
                    out[cid] = min(out.get(cid, at), at)
    return out


def reading(*, now: int, stop: int | None = None) -> dict[str, str]:
    """The owner's test: a real catch before five new capabilities or the stop, else the gate retires."""
    state = load()
    if state is None or not state.get("scanned_at"):
        return {"state": "unmeasured", "line": "no scan of the gate's catches has been kept yet"}
    new = registered_since(capabilities.load_declared(capabilities.REG), DECIDED_AT, now)
    ends = sorted(new.values())[NEEDED - 1 : NEEDED]
    stopped = stop is not None and now >= stop
    if stop is not None and now >= stop:
        ends.append(stop)
    cutoff = min(ends) if ends else None
    until = cutoff - 1 if cutoff is not None else now
    got = catches(DECIDED_AT, until, state=state)
    if got is None:
        return {"state": "unmeasured", "line": "no scan of the gate's catches has been kept yet"}
    line = (
        f"real catches {got['caught']} ({', '.join(got['names']) or 'none'}; "
        f"completed {got['completed']}); new capabilities "
        f"{len(new)} of {NEEDED}; blocks where the gate was at fault {got['gate_edited']}"
    )
    if got["completed"]:
        return {"state": "pass", "line": line}
    if got["unread"]:
        return {"state": "unmeasured", "line": f"{line}; {got['unread']} red runs unread"}
    if cutoff is None:
        return {"state": "waiting", "line": line}
    # The scan runs weekly and keeps its old answers when it fails: "none" needs one after the end.
    # A scan in the end's own second may have run before it.
    if got["scanned_at"] <= cutoff:
        return {"state": "unmeasured", "line": f"{line}; not scanned since the test ended"}
    if got["caught"]:
        if not stopped:
            return {"state": "waiting", "line": line}
        if stop is not None and got["scanned_at"] <= stop:
            return {"state": "unmeasured", "line": f"{line}; not scanned since the test ended"}
    return {"state": "fail", "line": line}


def main() -> int:
    state = None
    if "--scan" in sys.argv:
        import switch_review

        state = scan(switch_review._gh_call)
    print(json.dumps(catches(DECIDED_AT, int(time.time()), state=state), indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
