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

ENV_SWITCH = "ORCH_RUNTIME_AC_HOLLOW_TASK"
STORE_NAME = "hollow-tasks.jsonl"
MARKER = "runtime-ac:hollow-task"
_MARKER_RE = re.compile(r"<!--\s*runtime-ac:hollow-task v1 check=([\w.-]+)\b")
KEEPALIVE_LABEL = "agents:keepalive"
# keepalive does not run a PR carrying these (closer_core.KEEPALIVE_STAND_DOWN_LABELS).
STAND_DOWN_LABELS = frozenset({"agents:paused", "agents:pause", "needs-human"})
MAX_NODES_NAMED = 8
# The pass number's sample: the first N routed findings (pending readings, 2026-12-17).
PASS_SAMPLE = 10


def enabled(env: dict | None = None) -> bool:
    resolved = os.environ if env is None else env
    return str(resolved.get(ENV_SWITCH, "1")).strip().lower() not in {"0", "false", "no", "off"}


def _state_dir() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))


def store_path() -> Path:
    return _state_dir() / "runtime-ac" / STORE_NAME


def records(path: Path | None = None) -> list[dict]:
    p = path or store_path()
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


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


def routed_checks(body: str) -> set[str]:
    return set(_MARKER_RE.findall(body or ""))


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
    read_body: Callable[[str, int], str | None] = live_body,
    write_body: Callable[[str, int, str], bool] = patch_body,
    path: Path | None = None,
    now: float | None = None,
) -> str:
    """Route the hollow findings of the PR's CURRENT head's latest shadow evidence. Returns the
    outcome counted by the ingest: routed, already_routed, no_hollow, not_open, not_keepalive,
    stood_down, body_unread, edit_failed or dry_run."""
    checks = hollow_checks(evidence)
    if not checks:
        return "no_hollow"
    why_not = route_target(pr)
    if why_not:
        return why_not
    number, head = int(pr["number"]), str(pr.get("headRefOid") or "")
    # The list's body can be minutes old; the marker is read from, and written to, the live body.
    body = read_body(repo, number)
    if body is None:
        return "body_unread"
    fresh = [c for c in checks if c["id"] not in routed_checks(body)]
    if not fresh:
        return "already_routed"
    if dry_run:
        return "dry_run"
    if not write_body(repo, number, body.rstrip() + "\n\n" + task_block(head, fresh) + "\n"):
        return "edit_failed"
    _append(
        {
            "kind": "routed",
            "ts": int(now if now is not None else time.time()),
            "target": f"{repo}#{number}",
            "head": head,
            "check_ids": [c["id"] for c in fresh],
            "nodes": {c["id"]: c["nodes"] for c in fresh},
            "labels": sorted(_labels(pr)),
        },
        path,
    )
    return "routed"


# ---- the pass number -----------------------------------------------------------------------------


def report(
    *,
    path: Path | None = None,
    events: list[dict] | None = None,
    post_merge: list[dict] | None = None,
    now: int | None = None,
    sample: int = PASS_SAMPLE,
) -> dict:
    """Of the first `sample` routed findings, how many PRs later passed the same break check.

    Strengthened is #1894's rule (`runtime_ac_gate._confirmed_hollow_tests`, one function, two
    callers), read only from rows AFTER the routing: a later head of the same PR passed every
    routed break check id, or the merge commit's recheck did.
    """
    import feedback
    import runtime_ac_gate

    now = int(now if now is not None else time.time())
    routed = sorted(
        (r for r in records(path) if r.get("kind") == "routed"), key=lambda r: r.get("ts", 0)
    )
    first: dict[str, dict] = {}
    for row in routed:
        first.setdefault(str(row.get("target") or "").lower(), row)
    sampled = sorted(first.values(), key=lambda r: r.get("ts", 0))[:sample]
    since = min((int(r.get("ts", now)) for r in sampled), default=now)
    if events is None:
        events = feedback.runtime_ac_gate_events(cutoff_ts=since - 86400, limit=20000)
    if post_merge is None:
        post_merge = runtime_ac_gate._post_merge_rows(since, now)
    shadow = sorted(
        (e for e in events or [] if e.get("shadow_only") and e.get("gate_status") == "executed"),
        key=lambda e: int(e.get("created_ts") or 0),
    )
    strengthened, waiting = [], []
    for row in sampled:
        target, ts = str(row["target"]).lower(), int(row.get("ts") or 0)
        ids = set(row.get("check_ids") or [])
        anchor = {
            "target": row["target"],
            "observed_head_sha": row.get("head"),
            "created_ts": ts,
            "audit_evidence": [
                {"id": i, "type": "deliberate_break", "break_verdict": "FAIL_HOLLOW"} for i in ids
            ],
        }
        later = [
            e
            for e in shadow
            if str(e.get("target") or "").lower() == target and int(e.get("created_ts") or 0) > ts
        ]
        merged = [
            m
            for m in post_merge or []
            if str(m.get("pr") or "").lower() == target and int(m.get("created_ts") or 0) > ts
        ]
        if runtime_ac_gate._confirmed_hollow_tests([anchor, *later], merged):
            strengthened.append(row["target"])
        else:
            waiting.append(row["target"])
    return {
        "routed": len(first),
        "sample": len(sampled),
        "sample_size": sample,
        "strengthened": strengthened,
        "not_strengthened": waiting,
        "condition_met": len(sampled) >= sample,
    }


def format_report(section: dict) -> str:
    head = (
        f"runtime-AC hollow tasks: routed {section['routed']}; strengthened "
        f"{len(section['strengthened'])} of {section['sample']} (pass number over the first "
        f"{section['sample_size']}; before routing existed 0 of 63)"
    )
    if not section["condition_met"]:
        head += f"; condition not met: {section['sample']} of {section['sample_size']} routed"
    if section["not_strengthened"]:
        head += "; not strengthened: " + ", ".join(section["not_strengthened"][:10])
    return head


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--report", action="store_true", help="print the pass-number line")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.report or args.json:
        section = report()
        print(json.dumps(section, indent=2) if args.json else format_report(section))
        return 0
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(main())
