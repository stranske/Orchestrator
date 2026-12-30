#!/usr/bin/env python3
"""runtime_ac_hollow.py — a hollow-test finding reaches the agent still working the PR.

WHY THIS EXISTS (owner decision 2026-12-17, "Consumer + derive checks"). The runtime-AC shadow runs
a deliberate break on agent PR heads (`runtime_ac_gate.observe_shadow_spec`). Its most frequent real
finding is FAIL_HOLLOW: the PR's tests pass against the pre-change code too, so they do not test
the change. Nothing consumed it. Production Brain records, 2026-12-17: 81 PRs carried a shadow
deliberate-break row, 63 FAILed, 0 were followed by a later head passing that break, 56 merged.
`renewal_conditions.runtime_ac_real_defect` counts a hollow finding as a real defect only once a
later head or the merge recheck passes the same break check (#1894). This module is that rule's
drain.

ROUTE (dedup: an existing one, extended). Keepalive already takes work from the PR body: a visible
checkbox outside its managed block counts in its dispatch decision and task appendix and survives
the metadata refresh (stranske/Workflows docs/keepalive/GoalsAndPlumbing.md, "PR Tasks and
Acceptance Criteria"). So the route is one checkbox per hollow break check on an OPEN PR that
keepalive works (`agents:keepalive` plus an `agent:*` label, no stand-down label), behind a hidden
marker that makes it idempotent. The closer's pre-merge hold (`head_failure_state`) was not
extended: it is retired and blocks, and this must not.

NON-BLOCKING. closer-core merges fleet agent PRs through merge_guard (59 of 60 merged hollow-FAIL
PRs, merged_by the owner's account), and merge_guard does not count unchecked PR tasks; nothing
here holds a merge. A PR that merges before keepalive's round simply is not strengthened, and the
report counts it as such.

TIMING. Of the 63 FAILed PRs, the first FAIL was observed after the merge for 57. The ingest now
gives open PRs their shadow slots first (keepalive_outcomes, ORCH-ANCHOR: shadow-open-first).

Kill switch: ORCH_RUNTIME_AC_HOLLOW_TASK=0 (no reads, no edits). Rollback: revert the ingest's
call. A posted checkbox stays in its PR body until someone checks or deletes it; with the switch on,
a deleted one is posted again while the same head is still hollow.

Latched-gate check for the one state here, the routed record: (1) it is never a gate, nothing waits
on it; the marker in the live PR body decides idempotency, so a lost body edit is re-routed by the
next ingest; (2) routing runs every ingest while the PR is open; (3) routed and strengthened are
read over the same routed rows; (4) `report` prints `routed 0` and `strengthened 0 of 0` as real
zeros, and names the rows still waiting.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from backlog import LIST_ITEM

ENV_SWITCH = "ORCH_RUNTIME_AC_HOLLOW_TASK"
STORE_NAME = "hollow-tasks.jsonl"
MARKER = "runtime-ac:hollow-task"
KEEPALIVE_LABEL = "agents:keepalive"
# keepalive does not run a PR carrying these (closer_core.KEEPALIVE_STAND_DOWN_LABELS).
STAND_DOWN_LABELS = frozenset({"agents:paused", "agents:pause", "needs-human"})
MAX_NODES_NAMED = 8
# The pass number's sample: the first N routed findings (pending readings, 2026-12-17).
PASS_SAMPLE = 10
# Every outcome `route` returns, plus the ingest's two of its own (the kill switch, an exception).
# The ingest prints each with 0 as a real reading, so its counts sum to the route calls. Until
# 2026-12-19 it kept six keys and dropped `no_hollow` and `not_open`: the 12-18/19 ingests called
# the route 44 and 48 times and printed all zeros, which cannot tell "no hollow finding on an open
# PR" from "the route never ran" (latched-gate check, question 4).
ROUTE_OUTCOMES = (
    "routed",
    "already_routed",
    "no_hollow",
    "not_open",
    "not_keepalive",
    "stood_down",
    "target_unread",
    "head_moved",
    "body_unread",
    "edit_failed",
    "dry_run",
    "switched_off",
    "error",
)


def enabled(env: dict | None = None) -> bool:
    resolved = os.environ if env is None else env
    return str(resolved.get(ENV_SWITCH, "1")).strip().lower() not in {"0", "false", "no", "off"}


def _state_dir() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))


def store_path() -> Path:
    return _state_dir() / "runtime-ac" / STORE_NAME


def read_records(path: Path | None = None) -> tuple[list[dict], list[int]]:
    """The routed rows, and the line numbers of rows that could not be read. An unreadable row is
    named on stderr and counted by the report, so a store of torn lines never reads as `routed 0`.
    """
    p = path or store_path()
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return [], []
    rows, malformed = [], []
    for number, line in enumerate(lines, 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            row = None
        if isinstance(row, dict):
            rows.append(row)
        else:
            malformed.append(number)
            print(f"runtime_ac_hollow: {p}:{number}: unreadable record skipped", file=sys.stderr)
    return rows, malformed


def records(path: Path | None = None) -> list[dict]:
    return read_records(path)[0]


def _append(row: dict, path: Path | None = None) -> None:
    p = path or store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")


# ---- what is hollow ------------------------------------------------------------------------------


def hollow_checks(evidence: list[dict] | None) -> list[dict]:
    """The deliberate-break rows of one observation whose verdict is FAIL_HOLLOW: id and nodes."""
    import runtime_ac_gate

    found = []
    for row in evidence or []:
        if runtime_ac_gate.break_verdict(row) != "FAIL_HOLLOW" or not row.get("id"):
            continue
        found.append({"id": str(row["id"]), "nodes": break_nodes(str(row.get("command") or ""))})
    return found


def break_nodes(command: str) -> list[str]:
    """The test nodes or files a deliberate break's `--test-cmd` runs (local_verify's argv)."""
    try:
        argv = shlex.split(command)
        inner = shlex.split(argv[argv.index("--test-cmd") + 1])
    except (ValueError, IndexError):
        return []
    return [a for a in inner if "::" in a or a.endswith(".py")][:MAX_NODES_NAMED]


# ---- who gets it ---------------------------------------------------------------------------------


def _labels(pr: dict) -> set[str]:
    raw = pr.get("labels") or []
    if isinstance(raw, dict):
        raw = raw.get("nodes") or []
    return {str(item.get("name") if isinstance(item, dict) else item) for item in raw}


def route_target(pr: dict) -> str | None:
    """None when keepalive works this PR (the route reaches its agent), else why not."""
    if str(pr.get("state") or "").upper() != "OPEN":
        return "not_open"
    labels = _labels(pr)
    if KEEPALIVE_LABEL not in labels or not any(lab.startswith("agent:") for lab in labels):
        return "not_keepalive"
    if labels & STAND_DOWN_LABELS:
        return "stood_down"
    return None


_MARKER_LINE = re.compile(
    r"<!--\s*runtime-ac:hollow-task v1 check=([\w.-]+)(?:\s+head=([0-9a-f]+))?[^>]*-->"
)
_BOX = re.compile(rf"^\s*{LIST_ITEM}\s+\[([ xX])\]")


def task_marks(body: str) -> dict[str, list[dict]]:
    """check id -> each posted task for it: the head its marker names, whether its checkbox (the
    line after the marker) is ticked, and the marker's line index."""
    lines = (body or "").split("\n")
    marks: dict[str, list[dict]] = {}
    for i, line in enumerate(lines):
        found = _MARKER_LINE.search(line)
        if not found:
            continue
        box = _BOX.match(lines[i + 1]) if i + 1 < len(lines) else None
        marks.setdefault(found[1], []).append(
            {"head": found[2] or "", "checked": bool(box and box[1] != " "), "line": i}
        )
    return marks


def routed_checks(body: str) -> set[str]:
    return set(task_marks(body))


def _decide(check_id: str, head: str, marks: dict[str, list[dict]]) -> str:
    """`post` (no task yet), `covered` (an open task, or one ticked on this same head), or `reopen`
    (every task for the check was ticked on an earlier head, and the current head is still hollow:
    the ticked box did not make the tests discriminate)."""
    posted = marks.get(check_id) or []
    if not posted:
        return "post"
    if any(not m["checked"] for m in posted) or any(
        m["head"] and head.startswith(m["head"]) for m in posted
    ):
        return "covered"
    return "reopen"


def task_block(head: str, checks: list[dict]) -> str:
    """One visible checkbox per hollow break check, each behind its idempotency marker."""
    lines = []
    for check in checks:
        nodes = ", ".join(f"`{n}`" for n in check["nodes"]) or "the break's tests"
        lines += [
            f"<!-- {MARKER} v1 check={check['id']} head={head[:12]} -->",
            f"- [ ] Strengthen the tests so they fail when this PR's source change is reverted. "
            f"A deliberate break (runtime-AC check {check['id']}, head {head[:12]}) ran {nodes} "
            "against the pre-change code (the merge base with main) and they still passed, so "
            "they do not test this change. Make them assert behaviour this PR adds, and confirm "
            "by reverting only the source change locally and seeing them fail.",
        ]
    return "\n".join(lines)


# ---- the edit ------------------------------------------------------------------------------------


def _gh(args: list[str], *, timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)


_LIVE_TARGET_FIELDS = "state,labels,headRefOid,number"


def live_target(repo: str, number: int) -> dict | None:
    """State, labels and head as GitHub holds them now, or None when it did not answer."""
    r = _gh(
        [
            "pr",
            "view",
            str(int(number)),
            "--repo",
            repo,
            "--json",
            _LIVE_TARGET_FIELDS,
        ]
    )
    if r.returncode != 0:
        return None
    try:
        row = json.loads(r.stdout)
    except ValueError:
        return None
    return row if isinstance(row, dict) else None


def live_body(repo: str, number: int) -> str | None:
    """The PR body as GitHub holds it now, or None when it did not answer."""
    r = _gh(["api", f"repos/{repo}/pulls/{int(number)}", "--jq", '.body // ""'])
    return r.stdout.rstrip("\n") if r.returncode == 0 else None


def patch_body(repo: str, number: int, body: str) -> bool:
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as fh:
        json.dump({"body": body}, fh)
        payload = fh.name
    try:
        r = _gh(["api", "-X", "PATCH", f"repos/{repo}/pulls/{int(number)}", "--input", payload])
    finally:
        os.unlink(payload)
    return r.returncode == 0


def route(
    repo: str,
    pr: dict,
    evidence: list[dict] | None,
    *,
    dry_run: bool = False,
    read_target: Callable[[str, int], dict | None] = live_target,
    read_body: Callable[[str, int], str | None] = live_body,
    write_body: Callable[[str, int, str], bool] = patch_body,
    path: Path | None = None,
    now: float | None = None,
) -> str:
    """Route the hollow findings of the PR's CURRENT head's latest shadow evidence. Returns the
    outcome counted by the ingest: routed, already_routed, no_hollow, not_open, not_keepalive,
    stood_down, target_unread, head_moved, body_unread, edit_failed or dry_run."""
    checks = hollow_checks(evidence)
    if not checks:
        return "no_hollow"
    number = int(pr["number"])
    snapshot_head = str(pr.get("headRefOid") or "")
    live = read_target(repo, number)
    if live is None:
        return "target_unread"
    pr = {**pr, **live}
    head = str(pr.get("headRefOid") or "")
    if snapshot_head and head and snapshot_head != head:
        return "head_moved"
    why_not = route_target(pr)
    if why_not:
        return why_not
    # The list snapshot can be minutes old; routing labels, head and body are read live.
    body = read_body(repo, number)
    if body is None:
        return "body_unread"
    marks = task_marks(body)
    decisions = {c["id"]: _decide(c["id"], head, marks) for c in checks}
    target = f"{repo}#{number}"
    ts = int(now if now is not None else time.time())
    fresh = [c for c in checks if decisions[c["id"]] == "post"]
    reopen = [c for c in checks if decisions[c["id"]] == "reopen"]
    if not fresh and not reopen:
        # The body edit landed but its record did not (a failed append): record it now, so the
        # report never loses a PR that was routed.
        known = {
            (str(r.get("target") or "").lower(), i)
            for r in records(path)
            for i in r.get("check_ids") or []
        }
        missing = [c for c in checks if (target.lower(), c["id"]) not in known]
        if missing and not dry_run:
            _append(_routed_row(target, head, missing, pr, ts, recovered=True), path)
        return "already_routed"
    if dry_run:
        return "dry_run"
    lines = body.split("\n")
    for check in reopen:
        # Replace the last ticked task for this check (marker and checkbox) with an open one
        # naming the current head.
        line = marks[check["id"]][-1]["line"]
        lines[line : line + 2] = task_block(head, [check]).split("\n")
    new_body = "\n".join(lines).rstrip()
    if fresh:
        new_body += "\n\n" + task_block(head, fresh)
    if not write_body(repo, number, new_body + "\n"):
        return "edit_failed"
    _append(_routed_row(target, head, fresh + reopen, pr, ts, reopened=reopen), path)
    return "routed"


def _routed_row(
    target: str,
    head: str,
    checks: list[dict],
    pr: dict,
    ts: int,
    *,
    reopened: list[dict] | None = None,
    recovered: bool = False,
) -> dict:
    row = {
        "kind": "routed",
        "ts": ts,
        "target": target,
        "head": head,
        "check_ids": [c["id"] for c in checks],
        "nodes": {c["id"]: c["nodes"] for c in checks},
        "labels": sorted(_labels(pr)),
    }
    if reopened:
        row["reopened"] = [c["id"] for c in reopened]
    if recovered:
        row["recovered"] = True
    return row


# ---- the pass number -----------------------------------------------------------------------------


# One routed finding's state. The pass number (`report`) and the value-chain row's steps past usable
# (`chain`, read by value_chain_monitor) both classify through `finding_state`, and its success test
# is #1894's rule (`runtime_ac_gate._confirmed_hollow_tests`), which the renewal probe reads through
# `defect_audit`: one definition, three readers (owner decision 2026-12-19, "Count once the test is
# fixed": a confirmed hollow test counts as a success only after the agent strengthens it).
STRENGTHENED = (
    "strengthened"  # success: a later head, or the merge, PASSED every routed break check
)
STILL_HOLLOW = (
    "still_hollow"  # failure: a later head, or the merge recheck, found a routed check hollow
)
UNGRADED = "ungraded"  # merged, and the recheck gave the routed checks no verdict the rule grades
WAITING = "waiting"  # nothing graded after the routing yet: the PR may still be strengthened
FINDING_STATES = (STRENGTHENED, STILL_HOLLOW, UNGRADED, WAITING)


def first_routings(rows: list[dict]) -> list[dict]:
    """Each PR's FIRST routed row, in time order: a re-routing of the same PR is not a new finding."""
    routed = sorted((r for r in rows if r.get("kind") == "routed"), key=lambda r: r.get("ts", 0))
    first: dict[str, dict] = {}
    for row in routed:
        first.setdefault(str(row.get("target") or "").lower(), row)
    return sorted(first.values(), key=lambda r: r.get("ts", 0))


def finding_state(row: dict, shadow: list[dict], post_merge: list[dict]) -> str:
    """The state of one routed finding, read only from observations AFTER its routing.

    `shadow` is executed shadow rows in time order, `post_merge` the merge rechecks. Only the routed
    check ids are read: another hollow check on the same PR passing later must not credit this one
    (the shared rule answers per PR, not per check). A head the runner could not grade (SKIP, ERROR,
    a timeout) is neither strengthened nor hollow, so it leaves the finding WAITING; after the merge
    nothing more can be observed, so an ungradable recheck is UNGRADED: excluded, never a failure
    (CLAUDE.md §2: unrunnable is not incapability).
    """
    import runtime_ac_gate

    target, ts = str(row.get("target") or "").lower(), int(row.get("ts") or 0)
    head = row.get("head")
    ids = set(row.get("check_ids") or [])
    anchor = {
        "target": row.get("target"),
        "observed_head_sha": head,
        "created_ts": ts,
        "audit_evidence": [
            {"id": i, "type": "deliberate_break", "break_verdict": "FAIL_HOLLOW"} for i in ids
        ],
    }

    def own(evidence):
        return [r for r in evidence or [] if isinstance(r, dict) and r.get("id") in ids]

    def passes(evidence):
        return [r for r in evidence if runtime_ac_gate.break_verdict(r) == "PASS"]

    later = [
        {**e, "audit_evidence": own(e.get("audit_evidence"))}
        for e in shadow
        if str(e.get("target") or "").lower() == target and int(e.get("created_ts") or 0) > ts
    ]
    merged = [
        {**m, "check_evidence": own(m.get("check_evidence"))}
        for m in post_merge or []
        if str(m.get("pr") or "").lower() == target and int(m.get("created_ts") or 0) > ts
    ]
    # The anchor is the rule's ONLY subject: a later row carries just its passing break rows, so an
    # intermediate head that is hollow on a subset of the routed checks cannot become a subject of
    # its own and be confirmed by a head that passes only that subset. Every routed id must pass on
    # one later head, or in the merge recheck.
    if runtime_ac_gate._confirmed_hollow_tests(
        [anchor, *({**e, "audit_evidence": passes(e["audit_evidence"])} for e in later)], merged
    ):
        return STRENGTHENED

    def hollow(evidence) -> bool:
        return any(runtime_ac_gate.break_verdict(r) == "FAIL_HOLLOW" for r in evidence)

    if any(
        e.get("observed_head_sha")
        and e["observed_head_sha"] != head
        and hollow(e["audit_evidence"])
        for e in later
    ) or any(hollow(m["check_evidence"]) for m in merged):
        return STILL_HOLLOW
    return UNGRADED if merged else WAITING


def _shadow_rows(events: list[dict] | None) -> list[dict]:
    return sorted(
        (e for e in events or [] if e.get("shadow_only") and e.get("gate_status") == "executed"),
        key=lambda e: int(e.get("created_ts") or 0),
    )


def chain(
    *,
    since: int,
    now: int,
    events: list[dict] | None,
    post_merge: list[dict] | None,
    path: Path | None = None,
) -> dict:
    """The value-chain row's steps past usable, in the hollow route's situation.

    acted_on: PRs whose first routing falls in [since, now] (the finding reached the PR's agent).
    outcome: those graded since (STRENGTHENED or STILL_HOLLOW); outcome_success: STRENGTHENED;
    outcome_open: WAITING; outcome_excluded: UNGRADED. Raises OSError when the store cannot be read,
    so the caller prints unmeasured; a store that does not exist yet is a measured zero (no routing
    has ever happened on this machine), as `report` prints it.
    """
    rows, malformed = read_records(path)
    shadow = _shadow_rows([e for e in events or [] if int(e.get("created_ts") or 0) <= now])
    post_merge = [m for m in post_merge or [] if int(m.get("created_ts") or 0) <= now]
    sampled = [r for r in first_routings(rows) if since <= int(r.get("ts") or 0) <= now]
    states = {str(r["target"]): finding_state(r, shadow, post_merge or []) for r in sampled}
    count = {state: sum(v == state for v in states.values()) for state in FINDING_STATES}
    return {
        "acted_on": len(states),
        "outcome": count[STRENGTHENED] + count[STILL_HOLLOW],
        "outcome_success": count[STRENGTHENED],
        "outcome_open": count[WAITING],
        "outcome_excluded": count[UNGRADED],
        "states": states,
        "malformed_records": len(malformed),
    }


def report(
    *,
    path: Path | None = None,
    events: list[dict] | None = None,
    post_merge: list[dict] | None = None,
    now: int | None = None,
    sample: int = PASS_SAMPLE,
) -> dict:
    """Of the first `sample` routed findings, how many PRs later passed the same break check.

    Strengthened is #1894's rule (`runtime_ac_gate._confirmed_hollow_tests`, through
    `finding_state`), read only from rows AFTER the routing: a later head of the same PR passed every
    routed break check id, or the merge commit's recheck did. `strengthened_all` counts it over
    every routed PR, the number the value-chain row's success reads over its window.
    """
    import feedback
    import runtime_ac_gate

    now = int(now if now is not None else time.time())
    rows, malformed = read_records(path)
    first = first_routings(rows)
    sampled = first[:sample]
    since = min((int(r.get("ts", now)) for r in first), default=now)
    if events is None:
        # Every event in the window, as defect_audit reads them: a capped newest-first read could
        # drop a routed PR's later PASS and shrink the count as the window grows.
        events = feedback.runtime_ac_gate_events(cutoff_ts=since - 86400, limit=1_000_000)
    if post_merge is None:
        post_merge = runtime_ac_gate._post_merge_rows(since, now)
    # Nothing recorded after `now` (a replay or backfill passes an earlier one).
    shadow = _shadow_rows([e for e in events or [] if int(e.get("created_ts") or 0) <= now])
    post_merge = [m for m in post_merge or [] if int(m.get("created_ts") or 0) <= now]
    states = {str(r["target"]): finding_state(r, shadow, post_merge) for r in first}
    in_sample = [str(r["target"]) for r in sampled]
    return {
        "routed": len(first),
        "sample": len(sampled),
        "sample_size": sample,
        "strengthened": [t for t in in_sample if states[t] == STRENGTHENED],
        "not_strengthened": [t for t in in_sample if states[t] != STRENGTHENED],
        "strengthened_all": sum(v == STRENGTHENED for v in states.values()),
        "still_hollow_all": sum(v == STILL_HOLLOW for v in states.values()),
        "condition_met": len(sampled) >= sample,
        "malformed_records": len(malformed),
    }


def format_report(section: dict) -> str:
    head = (
        f"runtime-AC hollow tasks: routed {section['routed']}; strengthened "
        f"{len(section['strengthened'])} of {section['sample']} (pass number over the first "
        f"{section['sample_size']}; before routing existed 0 of 63)"
    )
    if not section["condition_met"]:
        head += f"; condition not met: {section['sample']} of {section['sample_size']} routed"
    if section.get("malformed_records"):
        head += f"; {section['malformed_records']} routed records unreadable (see stderr)"
    if section.get("routed", 0) > section["sample"]:
        head += (
            f"; all routed: strengthened {section['strengthened_all']}, still hollow "
            f"{section['still_hollow_all']} of {section['routed']}"
        )
    if section["not_strengthened"]:
        head += "; not strengthened: " + ", ".join(section["not_strengthened"][:10])
    return head


def _selftest() -> None:
    """Route, never twice, reopen a box ticked on an earlier head, recover a lost record, and the
    drained report line, against an in-memory body and a private store (no GitHub, no Brain)."""
    hollow = {
        "id": "AC2-BREAK",
        "type": "deliberate_break",
        "status": "FAIL",
        "break_verdict": "FAIL_HOLLOW",
        "command": "python3 local_verify.py --test-cmd 'python3 -m pytest t.py::test_a'",
    }
    pr = {"number": 7, "state": "OPEN", "labels": ["agent:codex", KEEPALIVE_LABEL]}
    body = {"text": "Closes #7"}

    def write(_repo, _number, text):
        body["text"] = text
        return True

    with tempfile.TemporaryDirectory() as tmp:
        store = Path(tmp) / STORE_NAME
        a, b = {**pr, "headRefOid": "a" * 40}, {**pr, "headRefOid": "b" * 40}

        def go(target: dict, now: float) -> str:
            def read_target(_repo: str, _number: int) -> dict | None:
                return target

            return route(
                "o/r",
                target,
                [hollow],
                now=now,
                read_target=read_target,
                read_body=lambda *_: body["text"],
                write_body=write,
                path=store,
            )

        assert go(a, 1) == "routed"
        assert go(a, 2) == "already_routed"
        assert body["text"].count("check=AC2-BREAK") == 1
        # Ticked on head a, still hollow on head b: reopened in place, not a second task.
        body["text"] = body["text"].replace("- [ ] Strengthen", "- [x] Strengthen")
        assert go(b, 3) == "routed"
        assert body["text"].count("check=AC2-BREAK") == 1
        assert "- [ ] Strengthen" in body["text"] and "head=bbbbbbbbbbbb" in body["text"]
        # Ticked on the same head it was posted for: nothing new can be said about that head.
        body["text"] = body["text"].replace("- [ ] Strengthen", "- [x] Strengthen")
        assert go(b, 4) == "already_routed"
        # A lost record is recovered from the marker.
        store.unlink()
        assert go(b, 5) == "already_routed"
        assert [r.get("recovered") for r in records(store)] == [True]
        # #2004: gh pr list can still show OPEN while GitHub already merged the PR.
        stale_open = {**a, "state": "OPEN"}
        merged = {**a, "state": "MERGED", "mergedAt": "2026-12-15T12:00:00Z"}

        def read_merged(_repo: str, _number: int) -> dict | None:
            return merged

        assert (
            route(
                "o/r",
                stale_open,
                [hollow],
                read_target=read_merged,
                read_body=lambda *_: body["text"],
                write_body=write,
                path=store,
            )
            == "not_open"
        )
        zero = report(path=Path(tmp) / "none.jsonl", events=[], post_merge=[], now=10)
        assert "routed 0; strengthened 0 of 0" in format_report(zero), format_report(zero)
        store.write_text("{torn\n", encoding="utf-8")
        torn = report(path=store, events=[], post_merge=[], now=10)
        assert torn["malformed_records"] == 1 and "unreadable" in format_report(torn)
    print(
        "runtime_ac_hollow.py selftest: OK (route, dedup, reopen, recover, stale snapshot, report)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--report", action="store_true", help="print the pass-number line")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    if args.report or args.json:
        section = report()
        print(json.dumps(section, indent=2) if args.json else format_report(section))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main())
