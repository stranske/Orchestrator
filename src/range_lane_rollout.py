#!/usr/bin/env python3
"""range_lane_rollout.py - guarded rollout/apply surface for specialized range lanes.

The range-lane helpers (testgen, epic, codemod, cross_repo, runtime_ac) already
produce prompts, strict JSON contracts, dry-run plans, and gates. This module is
the first first-class rollout layer over those helpers: it filters the backlog to
eligible range-lane opener work, asks the normal router for assignments, previews
the concrete dispatches, and only actively dispatches when explicitly confirmed.

POPULATION (owner decision 2026-12-06). Fleet range work does not reach `backlog.json`: it flows
through opener-core, whose judge types each issue it starts (`implement | mechanical | testgen`)
and records it under `<opener state>/targets/*.json`. So the lane also reads those records,
read-only, and counts the range-typed ones as its situation population. The DOUBLE-DISPATCH RULE:
the lane takes only a record the opener judged startable and has NOT started (`state == "ready"`,
younger than the opener's 24 h `FRESH_LOCK`, the issue still open, unheld, and confirmed to have no
open linked PR), and it takes it
through `router.plan`, whose atomic per-target claim opener-core honours (`blocked_reason` ->
"live claim by ..."); once the lane's agent opens a PR the opener records it `pr_linked` and the
closer owns it. Every other opener record, and any backlog item the opener holds in a started
state, is opener-owned and reported as such, never dispatched. An opener source that cannot be
read, or whose last round is older than `OPENER_ROUND_MAX_AGE_S`, BLOCKS with its reason: the lane
cannot apply the rule without it, and an empty list would read as "no work".

Active dispatch requires:
  1. --apply
  2. --confirm-rollout
  3. ORCH_RANGE_LANE_ROLLOUT=1
"""

from __future__ import annotations

import argparse
import calendar
import json
import math
import os
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

import backlog
import capabilities
import capacity
import claims
import codemod_lane
import dispatcher
import env_prereq
import evidence_acquisition
import router

ENV_FLAG = "ORCH_RANGE_LANE_ROLLOUT"
RANGE_TASK_TYPES = ("testgen", "epic", "codemod", "cross_repo", "runtime_ac")
DEFAULT_MAX_DISPATCHES = 2
# The capability whose evidence the acquisition lane routes work to through this module.
EVIDENCE_CAPABILITY = "range-lane-rollout"

# opener-core's state, the same resolution opener_core.STATE uses (`OPENER_CORE_STATE`), else beside
# this tool's state. Both default to ~/.codex/orchestrator/opener-core on the owner's machine.
OPENER_STATE_ENV = "OPENER_CORE_STATE"
# The controller pass runs an opener round every ~15 minutes; two hours without one means the
# records no longer say what the opener is doing, so the double-dispatch rule cannot be applied.
OPENER_ROUND_MAX_AGE_S = 2 * 3600
# The situation population: range-typed opener records started or judged in this window.
OPENER_POPULATION_WINDOW_S = 30 * 86400
# opener_core.FRESH_LOCK: a "ready" row older than this is re-judged by the opener, not started.
OPENER_READY_MAX_AGE_S = 24 * 3600
# The one opener state the lane may take. Every other state is the opener's (or the closer's).
OPENER_HANDOFF_STATES = frozenset({"ready"})
# opener_core.HOLD_LABELS: the opener never starts these, and neither does the lane.
OPENER_HOLD_LABELS = frozenset({"agents:paused", "needs-human", "intake:held", "do-not-merge"})
# THE SLOT'S TRIGGER IS ITS SITUATION, NOT THE CLOCK (2026-12-13). The handoff situation is a
# range-typed record the opener judged startable and could not start because its cap was full
# (`ready-wait-slot`). Over 39.6 days to 2026-12-13 such waits lasted 77-944 min (median ~200) and
# the opener starts every other range-typed issue in the round that judges it, so a once-a-day run
# lands inside a wait only by chance: 143 days without an invocation. The tick now asks `slot_due`
# every pass (local files only) and runs the rollout when a candidate exists. This interval is the
# lane's dispatch rate, one constant read by `slot_due` and written by the apply path, so the
# measuring and the draining window cannot drift apart.
SLOT_DISPATCH_INTERVAL_S = 24 * 3600
TRIAGE_WAIT_REASON = "opener-core holds it one round for triage, then starts it"


def _opener_state_dir() -> Path:
    explicit = os.environ.get(OPENER_STATE_ENV)
    if explicit:
        return Path(explicit)
    base = os.environ.get("ORCH_STATE_DIR") or str(Path.home() / ".codex" / "orchestrator")
    return Path(base) / "opener-core"


def _last_round_ts(rounds: Path) -> float | None:
    """The `ts` of the last parseable line of rounds.jsonl, reading only its tail."""
    with rounds.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - 65536))
        tail = fh.read().decode("utf-8", errors="replace").splitlines()
    for line in reversed(tail):
        try:
            stamp = json.loads(line).get("ts")
            return float(calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")))
        except Exception:  # noqa: BLE001 - a torn or foreign line: try the previous one
            continue
    return None


def load_opener_payload(
    state_dir: Path | None = None, now: float | None = None, *, require_fresh: bool = True
) -> dict[str, Any]:
    """opener-core's target records, or a payload that says why they cannot be used.

    Never raises and never answers an empty `records` for an unreadable source: `readable` is False
    and `reason` names what is missing and what clears it. `require_fresh=False` is for a reader of
    HISTORY (the value-chain monitor counting situations): a stale last round makes the records an
    unsafe basis for dispatch (the double-dispatch rule), not an unreadable record of the past."""
    root = state_dir or _opener_state_dir()
    clock = time.time() if now is None else now
    base = {"source": str(root), "readable": False, "records": {}}
    if not require_fresh:
        # History needs the records, not a recent round: an opener that has not run lately still
        # has the records it wrote. Only a missing state directory is unread.
        if not root.is_dir():
            return {
                **base,
                "reason": f"opener-core state {root} is absent",
                "detail": "opener_source_unreadable",
            }
        return _read_opener_records(root, base, round_age_s=None)
    rounds = root / "rounds.jsonl"
    try:
        last = _last_round_ts(rounds)
    except OSError as exc:
        return {
            **base,
            "reason": f"opener-core rounds unreadable ({type(exc).__name__}: {exc})"[:300]
            + "; cleared by an opener-core round (the controller pass runs one every ~15 min)",
            "detail": "opener_source_unreadable",
        }
    if last is None:
        return {
            **base,
            "reason": f"{rounds} holds no parseable round; cleared by an opener-core round",
            "detail": "opener_source_unreadable",
        }
    age = max(0, int(clock - last))
    if require_fresh and age > OPENER_ROUND_MAX_AGE_S:
        return {
            **base,
            "round_age_s": age,
            "reason": (
                f"opener-core's last round is {age // 60} min old (bound "
                f"{OPENER_ROUND_MAX_AGE_S // 60} min), so its records may not show what it has "
                "started; cleared by an opener-core round (controller.py)"
            ),
            "detail": "opener_source_stale",
        }
    return _read_opener_records(root, base, round_age_s=age)


def _read_opener_records(root: Path, base: dict[str, Any], *, round_age_s: int | None) -> dict:
    """The target records under `root/targets`, counting (never dropping) unreadable ones."""
    age = round_age_s
    records: dict[str, dict] = {}
    unreadable = 0
    try:
        paths = sorted((root / "targets").glob("*.json"))
    except OSError as exc:
        return {
            **base,
            "round_age_s": age,
            "reason": f"opener-core targets unreadable ({type(exc).__name__}: {exc})"[:300],
            "detail": "opener_source_unreadable",
        }
    for path in paths:
        try:
            row = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001 - counted and reported, never silently dropped
            unreadable += 1
            continue
        if isinstance(row, dict) and isinstance(row.get("target"), str):
            records[row["target"]] = row
        else:
            unreadable += 1
    return {
        "source": str(root),
        "readable": True,
        "round_age_s": age,
        "records": records,
        "unreadable_records": unreadable,
    }


def _record_ts(row: dict) -> float:
    for key in ("at", "started_at"):
        value = row.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return 0.0


def opener_range_targets(
    payload: dict[str, Any], since: float, now: float, task_types: Any = RANGE_TASK_TYPES
) -> list[str]:
    """The range-typed opener records stamped in [since, now]: the lane's situation population over
    any window. ONE rule (task type and record stamp) for this lane's own 30-day scan and for the
    value-chain monitor's window, so the two cannot count different populations."""
    return [
        target
        for target, row in sorted((payload.get("records") or {}).items())
        if str(row.get("task_type") or "") in set(task_types) and since <= _record_ts(row) <= now
    ]


def _opener_population(
    payload: dict[str, Any], task_types: set[str], now: float
) -> tuple[list[dict], list[dict], int]:
    """(handoff candidates, opener-owned skips, population) from readable opener records."""
    candidates: list[dict] = []
    owned: list[dict] = []
    # No upper bound here, as before: a record stamped after `now` is still a current one.
    in_population = opener_range_targets(
        payload, now - OPENER_POPULATION_WINDOW_S, math.inf, task_types
    )
    population = len(in_population)
    records = payload.get("records") or {}
    for target in in_population:
        row = records[target]
        task_type = str(row.get("task_type") or "")
        age = now - _record_ts(row)
        state = str(row.get("state") or "")
        if state in OPENER_HANDOFF_STATES and row.get("triage_wait"):
            # opener_core holds a LOCAL start one round for the triage role and starts it next
            # round: a start in progress, not work it cannot start. Taking it would skip triage.
            owned.append(
                {
                    "target": target,
                    "task_type": task_type,
                    "lane": "opener",
                    "reason": TRIAGE_WAIT_REASON,
                }
            )
            continue
        if state in OPENER_HANDOFF_STATES and age <= OPENER_READY_MAX_AGE_S:
            candidates.append(
                {
                    "target": target,
                    "task_type": task_type,
                    "lane": "opener",
                    "labels": [],
                    "title": "",
                    "body": "",
                    "prompt": "",
                    "source": "opener-core",
                }
            )
            continue
        reason = (
            f"opener-core owns it (state {state or 'unrecorded'})"
            if state not in OPENER_HANDOFF_STATES
            else "opener-core ready row older than 24 h: the opener re-judges it"
        )
        owned.append({"target": target, "task_type": task_type, "lane": "opener", "reason": reason})
    return candidates, owned, population


def last_dispatch_path() -> Path:
    base = os.environ.get("ORCH_STATE_DIR") or str(Path.home() / ".codex" / "orchestrator")
    return Path(base) / "range-rollout-last-dispatch.json"


def _last_dispatch_ts(path: Path | None = None) -> float | None:
    try:
        value = json.loads((path or last_dispatch_path()).read_text()).get("ts")
    except (OSError, ValueError, AttributeError):
        return None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _dispatch_age_s(now: float, path: Path | None = None) -> int | None:
    last = _last_dispatch_ts(path)
    return None if last is None else max(0, int(now - last))


def _dispatch_window_open(age_s: int | None) -> bool:
    return age_s is None or age_s >= SLOT_DISPATCH_INTERVAL_S


def record_slot_dispatch(targets: list[str], now: float | None = None, path: Path | None = None):
    """The apply path's write of the rate stamp `slot_due` reads. Never raises: a stamp that fails
    to write lets the next due check dispatch again, which is motion, not silence."""
    target_path = path or last_dispatch_path()
    try:
        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = target_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"ts": int(time.time() if now is None else now), "targets": targets})
        )
        os.replace(tmp, target_path)
    except OSError:
        pass


def slot_due(
    now: float | None = None,
    *,
    opener_payload: dict[str, Any] | None = None,
    stamp_path: Path | None = None,
) -> dict[str, Any]:
    """Whether this pass should run the rollout: a fresh range-typed ready record exists and the
    slot has not dispatched within SLOT_DISPATCH_INTERVAL_S. Reads local files only (no GitHub);
    the rollout itself confirms each candidate live before anything launches. Prints the blocking
    and the drainable quantity together: `ready N, last dispatch Xh ago`."""
    clock = time.time() if now is None else now
    src = opener_payload if opener_payload is not None else load_opener_payload(now=clock)
    age = _dispatch_age_s(clock, stamp_path)
    out: dict[str, Any] = {
        "due": False,
        "ready": None,
        "last_dispatch_age_s": age,
        "interval_s": SLOT_DISPATCH_INTERVAL_S,
    }
    if not src.get("readable"):
        out["reason"] = str(src.get("reason") or "opener-core source unreadable")
    else:
        candidates, _owned, _population = _opener_population(src, set(RANGE_TASK_TYPES), clock)
        out["ready"] = len(candidates)
        out["targets"] = [c["target"] for c in candidates][:10]
        if not candidates:
            out["reason"] = "no range-typed record the opener judged startable and could not start"
        elif age is not None and not _dispatch_window_open(age):
            out["reason"] = (
                f"the slot dispatched {age // 3600} h ago; next allowed in "
                f"{(SLOT_DISPATCH_INTERVAL_S - age) // 3600} h"
            )
        else:
            out["due"] = True
            out["reason"] = "a candidate is waiting and the slot's daily dispatch is unspent"
    return out


def format_slot_due(due: dict[str, Any]) -> str:
    ready = "unread" if due.get("ready") is None else due["ready"]
    age = due.get("last_dispatch_age_s")
    last = "never" if age is None else f"{age // 3600} h ago"
    verdict = "due" if due.get("due") else "not due"
    return f"range slot: ready {ready}, last dispatch {last}: {verdict} ({due.get('reason')})"


def _gh_issue_state(target: str) -> dict[str, Any]:
    """{'state': 'OPEN'|..., 'labels': [...]} for owner/repo#N, read live. Raises on failure."""
    repo, _, number = target.partition("#")
    out = subprocess.run(
        ["gh", "issue", "view", number, "-R", repo, "--json", "state,labels"],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    ).stdout
    data = json.loads(out)
    return {
        "state": data.get("state"),
        "labels": [lab.get("name") for lab in data.get("labels") or [] if isinstance(lab, dict)],
    }


def _linked_pr_block_reason(
    target: str,
    linked_prs_fn: Any = None,
    *,
    gh_defer_reason: str | None = None,
) -> str | None:
    """Fail-closed linked-PR check: None only when zero open PRs link to `target`."""
    if gh_defer_reason:
        return f"linked PR state unchecked: gh deferred ({gh_defer_reason})"
    fn = linked_prs_fn or dispatcher.linked_open_prs
    try:
        linked = fn(target)
    except Exception as exc:  # noqa: BLE001 - fail closed on any read error
        return f"linked PR state unreadable ({type(exc).__name__}: {exc})"[:300]
    if linked is None:
        detail = (
            dispatcher._linked_pr_read_error.get() if fn is dispatcher.linked_open_prs else ""
        ) or "GitHub linked-PR read failed"
        return f"linked PR state unreadable ({detail})"[:300]
    if not isinstance(linked, list) or any(type(n) is not int or n <= 0 for n in linked):
        return f"linked PR state unreadable (invalid response: {linked!r})"[:300]
    if linked:
        names = ", ".join(f"#{n}" for n in sorted(set(linked)))
        return f"linked open PR owns it ({names})"
    return None


def _confirm_open(
    candidates: list[dict],
    issue_state_fn: Any,
    gh_defer_reason: str | None,
    linked_prs_fn: Any = None,
) -> tuple[list[dict], list[dict]]:
    """Keep opener candidates whose issue is open, unheld, and has no open linked PR."""
    kept: list[dict] = []
    dropped: list[dict] = []
    for item in candidates:
        base = {"target": item["target"], "task_type": item["task_type"], "lane": "opener"}
        if gh_defer_reason:
            dropped.append(
                {**base, "reason": f"issue state unchecked: gh deferred ({gh_defer_reason})"}
            )
            continue
        try:
            live = issue_state_fn(item["target"])
        except Exception as exc:  # noqa: BLE001 - named per item, never a silent drop
            dropped.append(
                {**base, "reason": f"issue state unreadable ({type(exc).__name__}: {exc})"[:300]}
            )
            continue
        held = OPENER_HOLD_LABELS & set(live.get("labels") or [])
        if str(live.get("state") or "").upper() != "OPEN":
            dropped.append({**base, "reason": f"issue is {live.get('state')}"})
        elif held:
            dropped.append({**base, "reason": "held: " + ",".join(sorted(held))})
        else:
            linked_reason = _linked_pr_block_reason(item["target"], linked_prs_fn)
            if linked_reason:
                dropped.append({**base, "reason": linked_reason})
            else:
                kept.append({**item, "labels": list(live.get("labels") or [])})
    return kept, dropped


def _live_backlog_payload() -> dict[str, Any]:
    items = backlog.build_backlog(
        backlog.SUPPORTED_REPOS,
        backlog.strict_fetch_issues,
        backlog.strict_fetch_prs,
        scoped=backlog.load_scoped_blockers(),
    )
    return {"source": "live", "items": items}


def _cached_backlog_payload(path: Path = backlog.BACKLOG_JSON) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            return {**payload, "source": payload.get("source") or "cached"}
        return {"source": "cached-invalid", "items": []}
    except Exception:
        return {"source": "cached-missing", "items": []}


# A cached backlog older than this is not the population of today. `backlog.json` is written only by
# the tick's discovery step, which runs only while the dispatch lane is live (ORCH_DISPATCH_LANE);
# that lane has been off since 2026-09-03, so on 2026-12-06 the daily preview was planning against a
# file generated 2026-09-17 (80 days old) and printing "no eligible items" as if it had looked. A
# live rollout would have dispatched from the same file. Past this age the rollout reads the backlog
# live instead, and if that read fails it BLOCKS and says what would clear it.
MAX_CACHED_BACKLOG_AGE_S = 7 * 86400


def _elapsed_cache_age_s(payload: dict[str, Any], now: float | None = None) -> float | None:
    stamp = payload.get("generated_at")
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    try:
        if not math.isfinite(stamp):
            return None
        elapsed = (time.time() if now is None else now) - stamp
    except OverflowError:  # an int too large for a float is an unreadable stamp
        return None
    if not math.isfinite(elapsed) or elapsed < 0:
        return None
    return elapsed


def _cache_age_s(payload: dict[str, Any], now: float | None = None) -> int | None:
    elapsed = _elapsed_cache_age_s(payload, now)
    # Check the seven-day boundary before rounding.
    if elapsed is None or elapsed > MAX_CACHED_BACKLOG_AGE_S:
        return None
    return max(0, int(elapsed))


def _load_backlog_payload(
    *, cached: bool = False, now: float | None = None, gh_defer_reason: str | None = None
) -> dict[str, Any]:
    if not cached:
        return _live_backlog_payload()
    payload = _cached_backlog_payload()
    age = _cache_age_s(payload, now)
    if age is not None:
        return {**payload, "cache_age_s": age}
    # For stale/unreadable cache, compute the age for reporting even if it exceeds the boundary
    elapsed = _elapsed_cache_age_s(payload, now)
    reporting_age = None if elapsed is None else max(0, int(elapsed))
    if gh_defer_reason:
        return {
            **payload,
            "cache_age_s": reporting_age,
            "stale": True,
            "live_error": gh_defer_reason,
        }
    try:
        live = _live_backlog_payload()
    except Exception as exc:  # noqa: BLE001 - a failed live read is reported, never raised
        return {
            **payload,
            "cache_age_s": reporting_age,
            "stale": True,
            "live_error": f"{type(exc).__name__}: {exc}"[:300],
        }
    return {
        **live,
        "replaced_stale_cache": {"source": payload.get("source"), "age_s": reporting_age},
    }


def _stale_backlog_reason(payload: dict[str, Any]) -> str:
    age = payload.get("cache_age_s")
    age_text = "of unknown age" if age is None else f"{age / 86400:.0f} days old"
    return (
        f"cached backlog ({payload.get('source')}) is {age_text} and the live read failed "
        f"({payload.get('live_error')}); cleared by a fresh backlog.json (tick discovery, which "
        "runs only while ORCH_DISPATCH_LANE=1) or by a live read that succeeds"
    )


def _backlog_items(backlog_payload: dict[str, Any] | None = None) -> list[dict]:
    payload = backlog_payload if backlog_payload is not None else _load_backlog_payload()
    items = payload.get("items") if isinstance(payload, dict) else []
    return [item for item in items or [] if isinstance(item, dict)]


def _capacity_snapshot(
    capacity_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return capacity_payload if capacity_payload is not None else capacity.build()


def _filter_backlog(
    backlog_payload: dict[str, Any] | None,
    *,
    task_types: set[str],
    max_items: int,
    triage_held: set[str] | None = None,
) -> tuple[list[dict], list[dict]]:
    selected: list[dict] = []
    skipped: list[dict] = []
    for item in _backlog_items(backlog_payload):
        target = str(item.get("target") or "")
        task_type = str(item.get("task_type") or "implement")
        lane = str(item.get("lane") or "")
        reason = ""
        if lane != "opener":
            reason = "not opener lane"
        elif task_type not in task_types:
            reason = "not a range-lane task type"
        elif not target:
            reason = "missing target"
        elif triage_held and target in triage_held:
            reason = TRIAGE_WAIT_REASON
        if reason:
            skipped.append(
                {
                    "target": target,
                    "task_type": task_type,
                    "lane": lane,
                    "reason": reason,
                }
            )
            continue
        selected.append(
            {
                "target": target,
                "task_type": task_type,
                "lane": "opener",
                "labels": item.get("labels") or [],
                "title": item.get("title") or "",
                "body": item.get("body") or "",
                "prompt": item.get("prompt") or "",
            }
        )
        if len(selected) >= max_items:
            break
    return selected, skipped


def _release_rejected_claims(rejected: list[dict]) -> None:
    for row in rejected:
        assignment = row.get("assignment") or {}
        target = assignment.get("target")
        agent = assignment.get("agent")
        if target and agent:
            try:
                claims.release(target, agent)
            except Exception:
                pass


def _sanitize_decision(
    decision: dict, task_types: set[str], allowed_targets: set[str] | None = None
) -> tuple[dict, list[dict]]:
    kept = []
    rejected = []
    for assignment in decision.get("assignments") or []:
        reason = ""
        if assignment.get("lane") != "opener":
            reason = "not opener lane"
        elif assignment.get("task_type") not in task_types:
            reason = "not a selected range-lane task type"
        elif assignment.get("agent") in router.BACKUP_AGENTS:
            reason = "backup/paygo agent is not allowed in automatic range-lane rollout"
        elif allowed_targets is not None and assignment.get("target") not in allowed_targets:
            reason = "assignment escaped the explicit campaign targets"
        if reason:
            rejected.append({"assignment": assignment, "reason": reason})
        else:
            kept.append(assignment)
    clean = {**decision, "assignments": kept}
    if rejected:
        notes = list(clean.get("notes") or [])
        notes.append(f"rejected {len(rejected)} unsafe range-lane assignments")
        clean["notes"] = notes
    return clean, rejected


def _guard_assignments_for_launch(
    assignments: list[dict],
    *,
    linked_prs_fn: Any = None,
    gh_defer_reason: str | None = None,
) -> tuple[list[dict], list[dict]]:
    """Fail-closed linked-PR check immediately before launching through dispatcher.run."""
    kept: list[dict] = []
    rejected: list[dict] = []
    for assignment in assignments:
        target = str((assignment or {}).get("target") or "")
        reason = _linked_pr_block_reason(target, linked_prs_fn, gh_defer_reason=gh_defer_reason)
        if reason:
            rejected.append({"assignment": assignment, "reason": reason})
        else:
            kept.append(assignment)
    return kept, rejected


def _dispatch_preview(decision: dict) -> list[dict]:
    preview = dispatcher.run(decision, dry_run=True, heartbeat=False)
    rows = []
    for row in preview.get("launched") or []:
        rows.append(
            {
                "target": row.get("target"),
                "task_type": row.get("task_type"),
                "lane": row.get("lane"),
                "agent": row.get("agent"),
                "mode": row.get("mode"),
                "model": row.get("model"),
                "worktree": row.get("cwd"),
                "worktree_missing": bool(row.get("worktree_missing")),
            }
        )
    return rows


def build_rollout(
    *,
    task_types: set[str] | None = None,
    max_dispatches: int = DEFAULT_MAX_DISPATCHES,
    backlog_payload: dict[str, Any] | None = None,
    cached_backlog: bool = False,
    capacity_payload: dict[str, Any] | None = None,
    dry_run: bool = True,
    campaign: dict[str, Any] | None = None,
    gh_defer_reason: str | None = None,
    opener_payload: dict[str, Any] | None = None,
    opener_only: bool = False,
    issue_state_fn: Any = None,
    linked_prs_fn: Any = None,
    evidence_plan: Path | None = None,
) -> dict[str, Any]:
    """Plan from confirmed opener records alone in opener-only mode. Otherwise, consult the
    opener population when discovering the backlog or when given an explicit opener payload."""
    if campaign is not None and opener_only:
        raise ValueError("campaign input cannot be combined with opener-only mode")
    if campaign is not None and (backlog_payload is not None or cached_backlog):
        raise ValueError("campaign input cannot be combined with discovered/cached backlog")
    if campaign is not None and task_types and task_types != {"codemod"}:
        raise ValueError("campaign input supports only codemod tasks")
    selected_task_types = task_types or (
        {"codemod"} if campaign is not None else set(RANGE_TASK_TYPES)
    )
    cap = max(0, int(max_dispatches))
    effective_backlog_payload: dict[str, Any]
    if opener_only:
        effective_backlog_payload = {"source": "opener-core", "items": []}
    elif campaign is not None:
        effective_backlog_payload = codemod_lane.campaign_backlog(campaign)
    else:
        effective_backlog_payload = (
            backlog_payload
            if backlog_payload is not None
            else _load_backlog_payload(cached=cached_backlog, gh_defer_reason=gh_defer_reason)
        )
    # THE CONSUMER OF EVIDENCE ACQUISITION'S `routed` (2026-12-06). Targets that lane routed to
    # this capability go to the front of the backlog, so the daily cap spends on them first; the
    # assignments they become carry the `evidence-acquisition` tag, and `feedback.record_run` turns
    # that tag into the influence edge the value-chain monitor counts as acted on. A campaign run
    # plans only its own filed targets and ignores the plan.
    evidence = None
    if evidence_plan is not None and campaign is None and evidence_acquisition.live_enabled():
        evidence = evidence_acquisition.routed_for(evidence_plan, EVIDENCE_CAPABILITY)
    if evidence is None and evidence_plan is not None:
        evidence = {"plan": str(evidence_plan), "targets": [], "status": "live_disabled"}
    routed_targets = list((evidence or {}).get("targets") or [])
    routed_rank = {target: i for i, target in enumerate(routed_targets)}
    if routed_targets and isinstance(effective_backlog_payload, dict):
        items = _backlog_items(effective_backlog_payload)
        items = sorted(
            items, key=lambda item: routed_rank.get(str(item.get("target") or ""), len(routed_rank))
        )
        effective_backlog_payload = {**effective_backlog_payload, "items": items}
    consult_opener = campaign is None and (
        opener_only or backlog_payload is None or opener_payload is not None
    )
    now = time.time()
    opener_src: dict[str, Any] = {}
    if consult_opener:
        opener_src = opener_payload if opener_payload is not None else load_opener_payload(now=now)
    records = opener_src.get("records") or {}
    triage_held = {
        target
        for target, row in records.items()
        if row.get("state") in OPENER_HANDOFF_STATES and row.get("triage_wait")
    }
    selected, skipped = _filter_backlog(
        effective_backlog_payload,
        task_types=selected_task_types,
        max_items=cap,
        triage_held=triage_held,
    )
    blocked_reasons: list[str] = []
    blocked_details: list[dict] = []
    if isinstance(effective_backlog_payload, dict) and effective_backlog_payload.get("stale"):
        # The first break, ahead of "no eligible items" and zero-cap: an old snapshot was never today's look.
        blocked_reasons.append(_stale_backlog_reason(effective_backlog_payload))
        blocked_details.append(
            {
                "reason": "stale_cached_backlog",
                "cache_age_s": effective_backlog_payload.get("cache_age_s"),
                "max_age_s": MAX_CACHED_BACKLOG_AGE_S,
            }
        )
        selected = []
    opener: dict[str, Any] = {"consulted": consult_opener}
    if consult_opener:
        opener.update(
            source=opener_src.get("source"),
            readable=bool(opener_src.get("readable")),
            round_age_s=opener_src.get("round_age_s"),
            unreadable_records=opener_src.get("unreadable_records", 0),
        )
        if not opener_src.get("readable"):
            # Without the opener's records the double-dispatch rule cannot be applied to ANY item,
            # backlog-sourced ones included (a backlog issue may be one the opener started).
            blocked_reasons.append(str(opener_src.get("reason") or "opener-core source unreadable"))
            blocked_details.append(
                {
                    "reason": opener_src.get("detail") or "opener_source_unreadable",
                    "source": opener_src.get("source"),
                    "round_age_s": opener_src.get("round_age_s"),
                    "max_round_age_s": OPENER_ROUND_MAX_AGE_S,
                }
            )
            selected = []
            opener.update(population=None, opener_owned=None, drainable=None)
        else:
            kept_backlog = []
            backlog_linked_dropped: set[str] = set()
            for item in selected:
                row = records.get(item["target"]) or {}
                state = str(row.get("state") or "")
                if row and state not in OPENER_HANDOFF_STATES:
                    skipped.append(
                        {
                            "target": item["target"],
                            "task_type": item["task_type"],
                            "lane": "opener",
                            "reason": f"opener-core owns it (state {state or 'unrecorded'})",
                        }
                    )
                else:
                    linked_reason = _linked_pr_block_reason(
                        item["target"], linked_prs_fn, gh_defer_reason=gh_defer_reason
                    )
                    if linked_reason:
                        backlog_linked_dropped.add(item["target"])
                        skipped.append(
                            {
                                "target": item["target"],
                                "task_type": item["task_type"],
                                "lane": "opener",
                                "reason": linked_reason,
                            }
                        )
                    else:
                        kept_backlog.append({**item, "source": "backlog"})
            candidates, owned, population = _opener_population(opener_src, selected_task_types, now)
            seen = {item["target"] for item in kept_backlog} | backlog_linked_dropped
            candidates = [c for c in candidates if c["target"] not in seen]
            confirmed, dropped = _confirm_open(
                candidates,
                issue_state_fn or _gh_issue_state,
                gh_defer_reason,
                linked_prs_fn=linked_prs_fn,
            )
            skipped = owned + dropped + [row for row in skipped if row not in owned]
            pool = kept_backlog + confirmed
            if routed_targets:
                # Evidence acquisition's routed targets first across BOTH sources (stable sort).
                pool.sort(key=lambda item: routed_rank.get(item["target"], len(routed_rank)))
            selected = pool[:cap] if cap > 0 else []
            opener.update(
                population=population,
                opener_owned=len(owned),
                candidates=len(candidates),
                confirmed=len(confirmed),
                drainable=len(kept_backlog) + len(confirmed),
            )
            if dropped:
                blocked_details.append(
                    {
                        "reason": "opener_candidates_dropped",
                        "count": len(dropped),
                        "targets": [row["target"] for row in dropped][:10],
                    }
                )
    capacity_snapshot = _capacity_snapshot(capacity_payload)
    if cap <= 0:
        blocked_reasons.append("max dispatch cap is zero")
        blocked_details.append({"reason": "max_dispatch_cap_zero", "max_dispatches": cap})
    if not selected:
        if opener.get("population") is not None:
            blocked_reasons.append(
                "no eligible range-lane items: opener range population "
                f"{opener['population']}, opener-owned {opener['opener_owned']}, drainable 0"
            )
        else:
            blocked_reasons.append("no eligible range-lane opener backlog items selected")
        blocked_details.append(
            {
                "reason": "no_eligible_range_backlog",
                "skipped_count": len(skipped),
            }
        )

    decision: dict[str, Any] = {
        "generated_at": int(time.time()),
        "dry_run": True,
        "assignments": [],
        "lane_cap": 0,
        "pressure": False,
        "backoff_ticks": 1,
        "shed": [],
        "notes": ["range lane rollout blocked"],
    }
    rejected_assignments: list[dict] = []
    if not blocked_reasons:
        decision = router.plan(
            selected,
            capacity_snapshot,
            max_concurrent=cap,
            dry_run=dry_run,
            learned=router.learned_ranks(),
        )
        allowed_targets = {i["target"] for i in selected} if campaign is not None else None
        decision, rejected_assignments = _sanitize_decision(
            decision, selected_task_types, allowed_targets
        )
        if campaign is not None:
            prompts = {i["target"]: i["prompt"] for i in selected}
            for assignment in decision.get("assignments") or []:
                assignment["prompt"] = prompts[assignment["target"]]
                assignment["capability_ids"] = list(
                    dict.fromkeys(
                        list(assignment.get("capability_ids") or []) + ["codemod-campaign"]
                    )
                )
        if not dry_run and rejected_assignments:
            _release_rejected_claims(rejected_assignments)
        for row in rejected_assignments:
            blocked_details.append(
                {
                    "reason": "unsafe_assignment_rejected",
                    "target": (row.get("assignment") or {}).get("target"),
                    "detail": row.get("reason"),
                }
            )
        if not decision.get("assignments"):
            for row in decision.get("rejections") or []:
                blocked_details.append(dict(row))
                reason = str(row.get("reason") or "router_rejected")
                target = row.get("target") or "unknown target"
                detail = f"{target}: {reason}"
                if row.get("claimed_by"):
                    detail += f" by {row['claimed_by']}"
                blocked_reasons.append(detail)
            if not decision.get("rejections"):
                blocked_reasons.append("router produced zero assignments without a candidate")
                blocked_details.append(
                    {
                        "reason": "router_zero_assignments",
                        "notes": decision.get("notes") or [],
                    }
                )

    blocked_reasons = list(dict.fromkeys(blocked_reasons))
    selected_count = len(selected)
    assigned_count = len(decision.get("assignments") or [])
    evidence_report = None
    if evidence is not None:
        routed_set = set(routed_targets)
        for assignment in decision.get("assignments") or []:
            if isinstance(assignment, dict) and assignment.get("target") in routed_set:
                assignment["capability_ids"] = list(
                    dict.fromkeys(
                        list(assignment.get("capability_ids") or [])
                        + [evidence_acquisition.CAPABILITY_ID]
                    )
                )
        selected_targets = {row["target"] for row in selected}
        assigned_targets = {
            a.get("target") for a in decision.get("assignments") or [] if isinstance(a, dict)
        }
        skip_reason = {row.get("target"): row.get("reason") for row in skipped}
        evidence_report = {
            **{k: v for k, v in evidence.items() if k != "targets"},
            "routed": routed_targets,
            "selected": [t for t in routed_targets if t in selected_targets],
            "assigned": [t for t in routed_targets if t in assigned_targets],
            # Every routed target that was not assigned, with the reason: never silently dropped.
            "not_assigned": [
                {
                    "target": t,
                    "reason": (
                        skip_reason.get(t)
                        or (
                            "selected, but no assignment (see blocked_reasons)"
                            if t in selected_targets
                            else "not in the backlog this run read"
                        )
                    ),
                }
                for t in routed_targets
                if t not in assigned_targets
            ],
            "dispatched": [],
        }

    return {
        "generated_at": int(time.time()),
        "read_only": dry_run,
        "active_dispatch": not dry_run,
        "backlog_source": (
            effective_backlog_payload.get("source")
            if isinstance(effective_backlog_payload, dict)
            else ""
        ),
        "backlog_cache_age_s": (
            effective_backlog_payload.get("cache_age_s")
            if isinstance(effective_backlog_payload, dict)
            else None
        ),
        "backlog_replaced_stale_cache": (
            effective_backlog_payload.get("replaced_stale_cache")
            if isinstance(effective_backlog_payload, dict)
            else None
        ),
        "task_types": sorted(selected_task_types),
        "max_dispatches": cap,
        "eligible": not blocked_reasons and bool(decision.get("assignments")),
        "blocked_reasons": blocked_reasons,
        "blocked_details": blocked_details,
        "counts": {
            "selected": selected_count,
            "assigned": assigned_count,
            "dispatched": 0,
            # Blocking and drainable side by side (latched-gate rule), when the opener population
            # was consulted: the range-typed situations the opener recorded, how many it owns, and
            # how many the lane may take. None (not 0) when its source could not be read.
            **(
                {
                    "opener_range_population": opener.get("population"),
                    "opener_owned": opener.get("opener_owned"),
                    "drainable": opener.get("drainable"),
                }
                if consult_opener
                else {}
            ),
        },
        "opener_source": opener,
        "claimed_by": decision.get("claimed_by") or {},
        "capacity_rejections": decision.get("capacity_rejections") or [],
        "already_routed": decision.get("already_routed") or [],
        "selected_backlog": selected,
        "skipped_backlog": skipped[:40],
        "rejected_assignments": rejected_assignments,
        "decision": decision,
        "dispatch_preview": (_dispatch_preview(decision) if decision.get("assignments") else []),
        "safety": {
            "requires_apply": True,
            "requires_confirm_rollout": True,
            "requires_env": f"{ENV_FLAG}=1",
            "opener_only": True,
            "range_task_types": list(RANGE_TASK_TYPES),
            "backup_paygo_allowed": False,
            "default_policy_change": False,
            "double_dispatch_rule": (
                "take only opener-core records in state 'ready' (judged startable, not started, "
                "< 24 h, issue open, unheld, and confirmed to have no open linked PR); "
                "router.plan's per-target claim makes opener-core skip the target; "
                "every other opener record is opener-owned"
            ),
        },
        "campaign": effective_backlog_payload.get("program") if campaign is not None else None,
        "evidence_acquisition": evidence_report,
    }


def format_human(rollout: dict) -> str:
    lines = [
        "range_lane_rollout: "
        f"eligible={rollout['eligible']} dry_run={rollout['read_only']} "
        f"max_dispatches={rollout['max_dispatches']}",
        f"task_types={','.join(rollout.get('task_types') or [])}",
        f"selected_backlog={(rollout.get('counts') or {}).get('selected', 0)} "
        f"assignments={(rollout.get('counts') or {}).get('assigned', 0)} "
        f"dispatched={(rollout.get('counts') or {}).get('dispatched', 0)}",
    ]
    counts = rollout.get("counts") or {}
    if (rollout.get("opener_source") or {}).get("consulted"):
        lines.append(
            "opener range population="
            f"{counts.get('opener_range_population')} opener-owned={counts.get('opener_owned')} "
            f"drainable={counts.get('drainable')}"
        )
    if rollout.get("blocked_reasons"):
        lines.append("blocked:")
        for reason in rollout["blocked_reasons"]:
            lines.append(f"  - {reason}")
    preview = rollout.get("dispatch_preview") or []
    if preview:
        lines.append("dispatch preview:")
        for row in preview:
            marker = " missing-worktree" if row.get("worktree_missing") else ""
            lines.append(
                f"  {row['target']}: {row['task_type']} -> " f"{row['agent']}/{row['mode']}{marker}"
            )
    evidence = rollout.get("evidence_acquisition")
    if evidence is not None:
        lines.append(
            f"evidence-acquisition: {evidence.get('status')} routed "
            f"{len(evidence.get('routed') or [])} assigned {len(evidence.get('assigned') or [])} "
            f"dispatched {len(evidence.get('dispatched') or [])}"
        )
    lines.append(f"active dispatch requires --apply --confirm-rollout and {ENV_FLAG}=1")
    if rollout.get("campaign"):
        rows = rollout["campaign"].get("repos", {}).values()
        lines.append(
            f"campaign: repos {len(rollout['campaign'].get('repos', {}))}, "
            f"dispatched {rollout['counts']['dispatched']}, "
            f"merged {sum(r.get('merged') is True for r in rows)}"
        )
    return "\n".join(lines)


def _selftest() -> None:
    old_handoff = os.environ.get("HANDOFF_DIR")
    old_rate = os.environ.get("ORCH_EXPLORATION_RATE")
    with tempfile.TemporaryDirectory(prefix="range-rollout-selftest-") as tmp:
        os.environ["HANDOFF_DIR"] = tmp
        os.environ["ORCH_EXPLORATION_RATE"] = "0"
        backlog_payload = {
            "items": [
                {"target": "o/r#1", "task_type": "testgen", "lane": "opener"},
                {"target": "o/r#2", "task_type": "epic", "lane": "opener"},
                {"target": "o/r#3", "task_type": "implement", "lane": "opener"},
                {"target": "o/r#4", "task_type": "runtime_ac", "lane": "closer"},
                {"target": "o/r#5", "task_type": "codemod", "lane": "opener"},
            ]
        }
        capacity_payload = {
            "agents": {
                "claude": {"state": "ok"},
                "codex": {"state": "ok"},
                "gemini": {"state": "ok"},
                "cursor": {"state": "ok"},
                "vibe": {"state": "ok"},
            }
        }
        dry = build_rollout(
            task_types={"testgen", "epic", "codemod"},
            max_dispatches=2,
            backlog_payload=backlog_payload,
            capacity_payload=capacity_payload,
            dry_run=True,
        )
        assert dry["read_only"] is True and dry["active_dispatch"] is False, dry
        assert dry["eligible"] is True, dry
        assert [item["target"] for item in dry["selected_backlog"]] == [
            "o/r#1",
            "o/r#2",
        ], dry
        assert all(a["lane"] == "opener" for a in dry["decision"]["assignments"]), dry
        assert all(
            a["task_type"] in {"testgen", "epic", "codemod"} for a in dry["decision"]["assignments"]
        ), dry
        assert dry["dispatch_preview"], dry
        assert dry["counts"] == {"selected": 2, "assigned": 2, "dispatched": 0}, dry
        assert "ORCH_RANGE_LANE_ROLLOUT=1" in format_human(dry), format_human(dry)

        blocked = build_rollout(
            task_types={"cross_repo"},
            backlog_payload=backlog_payload,
            capacity_payload=capacity_payload,
            dry_run=True,
        )
        assert blocked["eligible"] is False and blocked["blocked_reasons"], blocked
        assert blocked["blocked_details"], blocked
        assert any(
            row["reason"] == "not a range-lane task type" for row in blocked["skipped_backlog"]
        ), blocked

        no_capacity = build_rollout(
            task_types={"testgen"},
            backlog_payload=backlog_payload,
            capacity_payload={
                "agents": {
                    agent: {"state": "shed"}
                    for agent in ("claude", "codex", "gemini", "cursor", "vibe")
                }
            },
            dry_run=True,
        )
        assert no_capacity["eligible"] is False, no_capacity
        assert no_capacity["counts"]["selected"] == 1, no_capacity
        assert no_capacity["counts"]["assigned"] == 0, no_capacity
        assert no_capacity["capacity_rejections"], no_capacity
        assert any(
            row.get("reason") == "capacity_rejected" for row in no_capacity["blocked_details"]
        ), no_capacity

        stale = Path(tmp) / "claims" / claims._slug("o/r#1")
        stale.mkdir(parents=True)
        (stale / "meta").write_text(
            json.dumps(
                {
                    "target": "o/r#1",
                    "agent": "research",
                    "pid": 2147480000,
                    # genuinely stale: past the item-13 reap grace window (a FRESH dead-pid
                    # claim is now deliberately protected as the router→dispatcher handoff)
                    "ts": time.time() - (claims.REAP_GRACE_SECONDS + 5),
                }
            )
        )
        stale_dry = build_rollout(
            task_types={"testgen", "epic", "codemod"},
            max_dispatches=2,
            backlog_payload=backlog_payload,
            capacity_payload=capacity_payload,
            dry_run=True,
        )
        assert stale_dry["decision"]["assignments"][0]["target"] == "o/r#1", stale_dry
        assert stale.exists(), "read-only preview should not mutate claim state"
        stale_active = build_rollout(
            task_types={"testgen", "epic", "codemod"},
            max_dispatches=2,
            backlog_payload=backlog_payload,
            capacity_payload=capacity_payload,
            dry_run=False,
        )
        assert stale_active["decision"]["assignments"][0]["target"] == "o/r#1", stale_active
        assert any(
            "reaped stale claims" in note and "o/r#1" in note
            for note in stale_active["decision"].get("notes", [])
        ), stale_active
        # Opener population (2026-12-06): a ready range record is taken, a started one never is,
        # and an absent opener source is a named block whose counts are None, not 0.
        opener_root = Path(tmp) / "opener-core"
        (opener_root / "targets").mkdir(parents=True)
        now = time.time()
        (opener_root / "rounds.jsonl").write_text(
            json.dumps({"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}) + "\n"
        )
        for n, state in ((11, "ready"), (12, "pr_linked")):
            (opener_root / "targets" / f"o_r_{n}.json").write_text(
                json.dumps(
                    {"target": f"o/r#{n}", "task_type": "testgen", "state": state, "at": now}
                )
            )
        opener_payload = load_opener_payload(opener_root, now=now)
        from_opener = build_rollout(
            task_types={"testgen"},
            max_dispatches=2,
            backlog_payload={
                "items": [{"target": "o/r#12", "task_type": "testgen", "lane": "opener"}]
            },
            opener_payload=opener_payload,
            issue_state_fn=lambda _t: {"state": "OPEN", "labels": []},
            linked_prs_fn=lambda _t: [],
            capacity_payload=capacity_payload,
            dry_run=True,
        )
        assert [i["target"] for i in from_opener["selected_backlog"]] == ["o/r#11"], from_opener
        assert from_opener["counts"]["opener_owned"] == 1, from_opener["counts"]
        linked_blocked = build_rollout(
            task_types={"testgen"},
            max_dispatches=2,
            backlog_payload={"items": []},
            opener_payload=opener_payload,
            issue_state_fn=lambda _t: {"state": "OPEN", "labels": []},
            linked_prs_fn=lambda _t: [42],
            capacity_payload=capacity_payload,
            dry_run=True,
        )
        assert linked_blocked["selected_backlog"] == [], linked_blocked
        assert linked_blocked["eligible"] is False, linked_blocked
        absent = build_rollout(
            task_types={"testgen"},
            backlog_payload={"items": []},
            opener_payload=load_opener_payload(Path(tmp) / "absent", now=now),
            capacity_payload=capacity_payload,
            dry_run=True,
        )
        assert absent["blocked_details"][0]["reason"] == "opener_source_unreadable", absent
        assert absent["counts"]["drainable"] is None, absent["counts"]
    if old_handoff is None:
        os.environ.pop("HANDOFF_DIR", None)
    else:
        os.environ["HANDOFF_DIR"] = old_handoff
    if old_rate is None:
        os.environ.pop("ORCH_EXPLORATION_RATE", None)
    else:
        os.environ["ORCH_EXPLORATION_RATE"] = old_rate
    print(
        "range_lane_rollout.py selftest: OK (selected/assigned/dispatched counts, "
        "claim/capacity/already-routed diagnostics, guarded dispatch, opener population)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Guarded rollout/apply surface for range lanes.")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--task-type", action="append", choices=RANGE_TASK_TYPES)
    parser.add_argument("--max-dispatches", type=int, default=DEFAULT_MAX_DISPATCHES)
    parser.add_argument("--apply", action="store_true", help="actively dispatch the rollout")
    parser.add_argument("--confirm-rollout", action="store_true", help="required with --apply")
    parser.add_argument(
        "--cached-backlog",
        action="store_true",
        help="use ~/.codex/handoff/backlog.json instead of refreshing live GitHub state",
    )
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument(
        "--due",
        action="store_true",
        help="print whether the slot should run now (local files only); exit 0 when due, 1 when not",
    )
    parser.add_argument(
        "--dispatch-window-open",
        action="store_true",
        help="exit 0 when the rolling dispatch interval has elapsed or no dispatch is recorded",
    )
    parser.add_argument(
        "--opener-only",
        action="store_true",
        help="plan only from fresh opener records confirmed open, unheld and without a linked PR",
    )
    parser.add_argument("--campaign", type=Path, help="use only the filed targets of this campaign")
    parser.add_argument(
        "--record-campaign",
        action="store_true",
        help="save the refreshed campaign outcome report without enabling dispatch",
    )
    parser.add_argument(
        "--gh-defer-reason",
        type=str,
        default=None,
        help="preflight deferral reason to use when cached backlog needs live refresh",
    )
    parser.add_argument(
        "--evidence-plan",
        type=Path,
        default=None,
        help="evidence-acquisition plan whose routed targets this rollout acts on first",
    )
    args = parser.parse_args(argv)

    if args.selftest:
        # Every `build_rollout` here runs a dry dispatch preview, and a codex assignment resolves
        # an EXACT profile — which needs the version-capable Codex binary and fails closed rather
        # than falling back to PATH. That is the whole selftest's spine, not one section of it, so
        # the gate is the selftest. The reason names the binary; verify.py counts it and bounds it.
        if env_prereq.selftest_skipped(
            "range_lane_rollout.py", env_prereq.codex_profile_binary_absent()
        ):
            return 0
        _selftest()
        return 0

    if args.due:
        due = slot_due()
        print(json.dumps(due) if args.as_json else format_slot_due(due))
        return 0 if due.get("due") else 1

    if args.dispatch_window_open:
        return 0 if _dispatch_window_open(_dispatch_age_s(time.time())) else 1

    if args.apply and (not args.confirm_rollout or os.environ.get(ENV_FLAG) != "1"):
        result: dict[str, Any] = {
            "error": f"active dispatch requires --confirm-rollout and {ENV_FLAG}=1",
            "read_only": True,
        }
        print(json.dumps(result, indent=2) if args.as_json else result["error"])
        return 2
    if args.record_campaign and not args.campaign:
        parser.error("--record-campaign requires --campaign")

    try:
        campaign = (
            codemod_lane.parse_campaign_json(args.campaign.read_text()) if args.campaign else None
        )
        rollout = build_rollout(
            task_types=set(args.task_type) if args.task_type else None,
            max_dispatches=args.max_dispatches,
            cached_backlog=args.cached_backlog,
            opener_only=args.opener_only,
            dry_run=not args.apply,
            campaign=campaign,
            gh_defer_reason=args.gh_defer_reason,
            evidence_plan=args.evidence_plan,
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc), "read_only": True}))
        return 2
    if args.record_campaign and campaign is not None:
        codemod_lane._write_program(
            codemod_lane.campaign_program_path(campaign), rollout["campaign"]
        )
    if args.apply:
        dispatched = 0
        decision = dict(rollout.get("decision") or {})
        assignments = list(decision.get("assignments") or [])
        linked_rejected: list[dict] = []
        if rollout.get("eligible") and assignments:
            assignments, linked_rejected = _guard_assignments_for_launch(
                assignments, gh_defer_reason=args.gh_defer_reason
            )
            if linked_rejected:
                _release_rejected_claims(linked_rejected)
                decision["assignments"] = assignments
                retained_targets = {a.get("target") for a in assignments if isinstance(a, dict)}
                rejected_reasons = {
                    str((row.get("assignment") or {}).get("target") or ""): str(
                        row.get("reason") or ""
                    )
                    for row in linked_rejected
                    if (row.get("assignment") or {}).get("target")
                }
                updates: dict[str, Any] = {
                    "eligible": bool(assignments),
                    "decision": decision,
                    "dispatch_preview": [
                        row
                        for row in (rollout.get("dispatch_preview") or [])
                        if isinstance(row, dict) and row.get("target") in retained_targets
                    ],
                    "blocked_reasons": list(
                        dict.fromkeys(
                            list(rollout.get("blocked_reasons") or [])
                            + [
                                f"{(row.get('assignment') or {}).get('target') or 'unknown target'}: "
                                f"{row['reason']}"
                                for row in linked_rejected
                            ]
                        )
                    ),
                    "blocked_details": list(rollout.get("blocked_details") or [])
                    + [
                        {
                            "reason": "linked_pr_launch_blocked",
                            "target": (row.get("assignment") or {}).get("target"),
                            "detail": row.get("reason"),
                        }
                        for row in linked_rejected
                    ],
                    "rejected_assignments": list(rollout.get("rejected_assignments") or [])
                    + linked_rejected,
                    "counts": {
                        **(rollout.get("counts") or {}),
                        "assigned": len(assignments),
                    },
                }
                evidence = rollout.get("evidence_acquisition")
                if isinstance(evidence, dict):
                    routed_targets = list(evidence.get("routed") or [])
                    existing_not_assigned = {
                        row.get("target"): row.get("reason")
                        for row in (evidence.get("not_assigned") or [])
                        if isinstance(row, dict) and row.get("target")
                    }
                    updates["evidence_acquisition"] = {
                        **evidence,
                        "assigned": [t for t in routed_targets if t in retained_targets],
                        "not_assigned": [
                            {
                                "target": t,
                                "reason": (
                                    rejected_reasons.get(t)
                                    or existing_not_assigned.get(t)
                                    or "rejected before launch (see blocked_reasons)"
                                ),
                            }
                            for t in routed_targets
                            if t not in retained_targets
                        ],
                    }
                rollout = {**rollout, **updates}
        if not rollout.get("eligible") or not assignments:
            result = {**rollout, "dispatch_result": {"count": 0, "blocked": True}}
        else:
            capabilities.production_heartbeat(
                "range-lane-rollout",
                "match",
                metadata={"assignment_count": len(assignments)},
            )
            # Tag the runs this rollout is about to launch, so the outcome can come back to the
            # capability. The heartbeats below already fire ONLY on this live-apply branch (preview
            # never reaches here), and these are the very assignments dispatcher.run launches — so
            # the tag is the same recorded fact, carried to the run that can terminate. Without it
            # the capability logged 13 live invocations and zero outcome edges. (2026-08-21)
            for assignment in assignments:
                if isinstance(assignment, dict):
                    assignment["capability_ids"] = list(
                        dict.fromkeys(
                            list(assignment.get("capability_ids") or []) + ["range-lane-rollout"]
                        )
                    )
            router.HANDOFF.mkdir(parents=True, exist_ok=True)
            router.DECISION_JSON.write_text(json.dumps(decision, indent=2) + "\n")
            capabilities.production_heartbeat(
                "range-lane-rollout",
                "invocation",
                ref=str(router.DECISION_JSON),
                metadata={"assignment_count": len(assignments)},
            )
            dispatch_result = dispatcher.run(decision, dry_run=False)
            dispatched = len((dispatch_result or {}).get("launched") or [])
            result = {
                **rollout,
                "dispatch_result": dispatch_result,
                "counts": {
                    **(rollout.get("counts") or {}),
                    "dispatched": dispatched,
                },
            }
            if dispatched:
                record_slot_dispatch(
                    [
                        str(row.get("target"))
                        for row in (dispatch_result or {}).get("launched") or []
                        if isinstance(row, dict)
                    ]
                )
                capabilities.production_heartbeat(
                    "range-lane-rollout",
                    "success",
                    ref=str(router.DECISION_JSON),
                    metadata={"dispatched": dispatched},
                )
            evidence = result.get("evidence_acquisition")
            if evidence is not None:
                routed_set = set(evidence.get("routed") or [])
                evidence["dispatched"] = [
                    str(row.get("target"))
                    for row in (result.get("dispatch_result") or {}).get("launched") or []
                    if row.get("target") in routed_set
                ]
                if evidence["dispatched"]:
                    # The routed plan was USED: its consumer launched work on it. The run itself
                    # carries the `evidence-acquisition` tag, so its outcome comes back as an edge.
                    capabilities.production_heartbeat(
                        evidence_acquisition.CAPABILITY_ID,
                        "success",
                        ref=str(router.DECISION_JSON),
                        metadata={
                            "consumer": "range_lane_rollout",
                            "dispatched": len(evidence["dispatched"]),
                        },
                    )
        if campaign is not None and (args.record_campaign or dispatched > 0):
            program = rollout["campaign"]
            for launched in result.get("dispatch_result", {}).get("launched") or []:
                repo = str(launched.get("target", "")).split("#", 1)[0]
                row = program["repos"].get(repo)
                if row is not None:
                    row.setdefault("dispatches", []).append(launched)
            codemod_lane._write_program(codemod_lane.campaign_program_path(campaign), program)
        print(json.dumps(result, indent=2) if args.as_json else format_human(result))
        return 0

    print(json.dumps(rollout, indent=2) if args.as_json else format_human(rollout))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
