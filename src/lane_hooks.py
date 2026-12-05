#!/usr/bin/env python3
"""lane_hooks.py — capabilities offered at a lane's own decision points, compared, promoted within a cap.

WHY THIS EXISTS (owner, 2026-11-29). The rebuilt opener, closer and sync lanes are deterministic Python
with named decision points, and none of them consults the capability advisor: the old consult lived in
the retired Codex prompt lanes, where an agent could take or ignore an offer and was trusted to record
it (in September 46 of ~1,630 lane offers were judged useful). The capabilities that delivered were the
ones code called at a fixed moment. So the lanes call THIS module at a decision point, and the offer,
the split and the record no longer depend on an agent's judgment:

  offer(hook, target, ...)  -> the advisor's answer for surface `hook` (bindings, preconditions,
                              auto-declines, ranking), then a DETERMINISTIC arm per bound capability:
                              `invoke` or `hold`, from a hash of (hook, capability, target). The arm is
                              recorded at assignment (intention to treat) through the propensity log:
                              `invoke` as a trigger, `hold` as a decline of kind `deferred`, both
                              carrying {lane_hook, arm, target}. No new store.
  compare(hook, capability)  -> invoke arm vs hold arm on the LANE'S OWN outcome for each target.
  review()                   -> promotion / demotion proposals, FYI only.

PROMOTION TO REQUIRED (owner question, 2026-11-29: "can learning show a capability is useful
regularly enough to be required, without bloating the system?"). Three states per (hook, capability):

  offered  (default) — invoked on EXPLORE_SHARE of eligible targets, held back on the rest.
  required           — invoked on every eligible target EXCEPT a REQUIRED_HOLDBACK share, so its effect
                       keeps being measured and it can lose the status (the gate keeps its drain).
  vetoed             — the owner said no; never proposed again until the veto is cleared.

A capability is PROPOSED for `required` when both arms hold at least MIN_PER_ARM judged targets and
the invoke arm's success rate beats the hold arm's by at least max(MIN_UPLIFT, 2 standard errors). A
proposal applies by itself after PROPOSAL_DAYS unless vetoed (owner-question protocol: non-blocking,
auto-expiring default). Anti-bloat is structural, not advisory: at most MAX_REQUIRED_PER_HOOK required
per hook and MAX_REQUIRED overall; a full hook proposes nothing new until something is demoted. A
required capability is DEMOTED when its hold arm reaches MIN_PER_ARM and the uplift is gone.

Latched-gate check (CLAUDE.md, global): (1) what decrements a proposal: time (PROPOSAL_DAYS, a clock the
module reads, not "someone notices") or a veto; a required status: the hold-arm comparison. (2) Both run
while the status holds: the hold arm keeps collecting under `required`. (3) One window: compare() reads
one population, the arm records of this hook, joined to the lane outcome for the same targets. (4) The
review prints invoke n/success, hold n/success and the decision for every row, including "short: k of
MIN_PER_ARM" and "none bound"; an unreadable outcome source prints `unmeasured`, never zero.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import capabilities

EXPLORE_SHARE = 0.5
REQUIRED_HOLDBACK = 0.1
MIN_PER_ARM = 30
MIN_UPLIFT = 0.10
# An arm is judged only once its outcome window has closed. The closer records `met` sooner than it
# records a failure (2026-10-25..12-02, 317 repaired issues: met median 3.4 h after the repair,
# follow-up 9.5 h, parked 11.1 h), so judging early counts the quick successes first and both arms
# read near 100% (0-48 h on 2026-12-02: 13 of 14 met against a 30-day 65%).
JUDGE_AFTER_HOURS = 48
PROPOSAL_DAYS = 7
MAX_REQUIRED_PER_HOOK = 2
MAX_REQUIRED = 6
HOLD_DECLINE_KIND = "deferred"
HOLD_REASON = "held back for comparison at a lane decision point (lane_hooks control arm)"
STATUSES = ("offered", "required", "vetoed")


def _state_dir() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))


def state_path() -> Path:
    return _state_dir() / "lane-hooks.json"


def load_state(path: Path | None = None) -> dict:
    p = path or state_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict, path: Path | None = None) -> None:
    p = path or state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=p.parent, prefix=".lane-hooks.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2, sort_keys=True)
    os.replace(tmp, p)


def status_of(state: dict, hook: str, capability: str) -> str:
    row = (state.get(hook) or {}).get(capability) or {}
    status = row.get("status")
    return status if isinstance(status, str) and status in STATUSES else "offered"


def arm(hook: str, capability: str, target: str, status: str = "offered") -> str:
    """Deterministic: the same (hook, capability, target) always lands in the same arm."""
    if status == "vetoed":
        return "hold"
    digest = hashlib.sha256(f"{hook}|{capability}|{target}".encode()).hexdigest()
    fraction = int(digest[:8], 16) / 0xFFFFFFFF
    share = (1 - REQUIRED_HOLDBACK) if status == "required" else EXPLORE_SHARE
    return "invoke" if fraction < share else "hold"


def offer(
    hook: str,
    *,
    target: str,
    repository: str,
    text: str,
    context: dict | None = None,
    record: bool = True,
    advise: Callable[..., dict] | None = None,
    recorder: Callable[..., Any] | None = None,
    state: dict | None = None,
    prepare: dict[str, Callable[[dict], str | None]] | None = None,
) -> dict:
    """The lane's one call at a decision point. Never raises: a failure returns no invocations.

    `prepare` maps a capability to the function that builds what invoking it would add HERE, from
    `context`. It runs BEFORE the arm is drawn, for both arms, so the two arms come from one
    population: a capability with nothing to add (`None`) is `not_applicable` and gets no arm, and a
    bound capability with no preparer is `no_invoker` and gets no arm either. The invoke arm's text
    is returned in `payload`; the hold arm's is discarded."""
    out: dict[str, Any] = {
        "hook": hook,
        "target": target,
        "invoke": [],
        "hold": [],
        "declined": [],
        "not_applicable": [],
        "no_invoker": [],
        "payload": {},
    }
    try:
        if advise is None:
            import capability_advisor

            advise = capability_advisor.advise
        answer = advise(
            text,
            repository=repository,
            surface=hook,
            lane=hook.split(":", 1)[0],
            context=context,
            record=record,
        )
    except Exception as exc:  # noqa: BLE001 - an advisor failure must not stop a lane
        out["error"] = f"advisor unavailable: {type(exc).__name__}: {str(exc)[:160]}"
        return out
    experiment = answer.get("experiment_id") or ""
    out["experiment_id"] = experiment
    state = load_state() if state is None else state
    for cap in answer.get("capabilities") or []:
        cid = cap.get("capability_id")
        if not cid or not cap.get("bound"):
            continue
        if cap.get("auto_declined"):
            out["declined"].append(cid)
            continue
        text_for_invoke: str | None = None
        if prepare is not None:
            fn = prepare.get(cid)
            if fn is None:
                out["no_invoker"].append(cid)
                continue
            try:
                text_for_invoke = fn(context or {})
            except Exception:  # noqa: BLE001 - a preparer failure is not an arm
                text_for_invoke = None
            if not text_for_invoke:
                out["not_applicable"].append(cid)
                continue
        side = arm(hook, cid, target, status_of(state, hook, cid))
        out[side].append(cid)
        if side == "invoke" and text_for_invoke:
            out["payload"][cid] = text_for_invoke
        if record and experiment:
            (recorder or _record_arm)(cid, experiment, hook=hook, target=target, side=side)
    return out


RUNTIME_AC_BLOCK = (
    "Named acceptance commands for this issue (read from its Acceptance criteria and Tasks by the "
    "Orchestrator's runtime-AC authoring). The closer closes the issue only when these pass on the "
    "merge commit. Run each one in your worktree before you push, put its output in the PR body, and "
    "push only when they pass. If one cannot pass for a reason outside the code, say so with its "
    "output instead of changing code to get around it:"
)


def _issue_commands(context: dict) -> list[str]:
    """The issue's named acceptance commands, authored by runtime_ac.author_issue_spec (literal test
    nodes only; shell snippets never become commands). Empty when the issue names none."""
    import runtime_ac

    target, body = str(context.get("target") or ""), str(context.get("issue_body") or "")
    if not target or not body:
        return []
    spec = runtime_ac.author_issue_spec(target, body)
    return list(
        dict.fromkeys(
            str(check["command"])
            for criterion in spec.get("acceptance_criteria") or []
            for check in criterion.get("checks") or []
            if check.get("type") == "command" and check.get("command")
        )
    )


def _command_list(commands: list[str]) -> str:
    """Every named command, one per line. Both blocks once listed only the first 12 and dropped the
    rest without a word, so an issue naming 13 tests never had its 13th run (review, #1575)."""
    return "\n".join(f"- `{c}`" for c in commands)


def runtime_ac_commands(context: dict) -> str | None:
    """runtime-ac-checks at a repair: the issue's named acceptance commands. None when the issue
    names no runnable command, so that issue gets no arm."""
    commands = _issue_commands(context)
    if not commands:
        return None
    return RUNTIME_AC_BLOCK + "\n" + _command_list(commands)


DELIBERATE_BREAK_BLOCK = (
    "Prove your tests catch the defect before you push (deliberate break): with your tests in place, "
    "revert only your source change (for example `git stash push -- <source files>`), run the tests "
    "the issue names and confirm they FAIL, then restore the change and confirm they PASS. Put both "
    "outputs in the PR body. A test that passes without your change does not test it; fix the test. "
    "The tests the issue names:"
)


def deliberate_break_block(context: dict) -> str | None:
    """deliberate-break-verifier as a brief: the break-then-revert proof local_verify performs after the
    fact, asked of the agent before it pushes, on the issue's named tests. None without named tests.
    """
    commands = _issue_commands(context)
    if not commands:
        return None
    return DELIBERATE_BREAK_BLOCK + "\n" + _command_list(commands)


def repo_playbook_block(context: dict) -> str | None:
    """repo-playbook as a brief: repo_knowledge.context_for, the block dispatcher.build_prompt appends.
    Read-only (no heartbeat: append_context records that for a real dispatch). None for a repo the
    playbook does not cover."""
    import repo_knowledge

    target = str(context.get("target") or "")
    if not target:
        return None
    return repo_knowledge.context_for(target, lane=str(context.get("lane") or "opener")) or None


# What invoking a capability adds at a lane decision point. A bound capability without an entry
# here is reported `no_invoker` and never drawn into an arm: an arm that changes nothing would
# measure nothing.
PREPARERS: dict[str, Callable[[dict], str | None]] = {
    "runtime-ac-checks": runtime_ac_commands,
    # Prepared for the paired replay (replay_trial.py, 2026-12-03). A preparer acts at a lane hook only
    # where a `<lane>:<decision>` surface binds its capability. deliberate-break-verifier is bound at
    # closer:repair and opener:start since 2026-12-04; repo-playbook is used by the replay alone,
    # because dispatcher.delegate already appends the playbook to every lane brief.
    "deliberate-break-verifier": deliberate_break_block,
    "repo-playbook": repo_playbook_block,
}


def at_decision(
    hook: str, *, target: str, repository: str, text: str, context: dict | None = None, **kw: Any
) -> dict:
    """offer() with the registered preparers; `append` is the text the lane adds on the invoke arm."""
    got = offer(
        hook,
        target=target,
        repository=repository,
        text=text,
        context={**(context or {}), "target": target},
        prepare=kw.pop("prepare", PREPARERS),
        **kw,
    )
    got["append"] = "\n\n".join(got.get("payload", {}).values())
    return got


def _record_arm(capability: str, experiment: str, *, hook: str, target: str, side: str) -> None:
    import capability_propensity as cp

    meta = {"lane_hook": hook, "arm": side, "target": target}
    try:
        if side == "invoke":
            cp.record_trigger(capability, experiment, deliverable=target, metadata=meta)
        else:
            cp.record_decline(
                capability,
                experiment,
                reason=HOLD_REASON,
                surface=hook,
                kind=HOLD_DECLINE_KIND,
                metadata=meta,
            )
    except (
        Exception
    ):  # noqa: BLE001 - a record failure is visible as a missing arm, never a lane stop
        pass


def arm_records(hook: str, capability: str, *, ledger: dict | None = None) -> list[dict]:
    """Every arm assignment of this capability at this hook, first per target (intention to treat).

    The arm is a pure function of (hook, capability, target), so a target offered again on a later
    attempt lands in the same arm; its first assignment is when the comparison starts counting."""
    caps = ledger if ledger is not None else capabilities.load_declared(capabilities.REG)
    row = caps.get(capability) or {}
    latest: dict[str, dict] = {}
    for event in row.get("event_history") or []:
        meta = event.get("metadata") or {}
        if meta.get("lane_hook") != hook or meta.get("arm") not in ("invoke", "hold"):
            continue
        target = str(meta.get("target") or "")
        if not target:
            continue
        ts = int(event.get("timestamp") or 0)
        if (
            target not in latest or ts < latest[target]["ts"]
        ):  # the first assignment starts the clock
            latest[target] = {"target": target, "arm": meta["arm"], "ts": ts}
    return sorted(latest.values(), key=lambda r: r["ts"])


CLOSER_MET = "met"
CLOSER_NOT_MET = frozenset({"followup", "parked"})


def closer_outcome(path: Path | None = None) -> Callable[[str, int], bool | None]:
    """The closer's own disposition for an issue after `since`, from its outcome log
    ($ORCH_STATE_DIR/closer-core/outcomes.jsonl): `met` -> True; `followup` or `parked` (the repair
    did not finish the issue; the remainder was filed or parked) -> False; `obsolete`, or nothing yet
    -> None (unjudged, never a failure). Read-only.

    Why not the Brain's durability label: the closer's durable-closure rate is ~97%, so a hook whose
    outcome is durability cannot show an uplift; and the label lands days later. The disposition is
    the lane's own verdict, written when it closes the issue, and it varies at the repair point
    (2026-11-01..29: of 294 repaired issues, 181 met, 80 follow-up, 8 parked)."""
    log = Path(path or _state_dir() / "closer-core" / "outcomes.jsonl")
    rows: dict[str, list[tuple[float, str]]] = {}
    with log.open() as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                continue
            rows.setdefault(str(row.get("issue") or ""), []).append(
                (float(row.get("ts") or 0), str(row.get("disposition") or ""))
            )

    def read(target: str, since: int) -> bool | None:
        after = sorted(r for r in rows.get(target, []) if r[0] >= since)
        for _, disposition in after:
            if disposition == CLOSER_MET:
                return True
            if disposition in CLOSER_NOT_MET:
                return False
        return None

    return read


OUTCOME_READERS: dict[str, Callable[[], Callable[[str, int], bool | None]]] = {
    "closer": closer_outcome,
    # An issue the opener starts is finished by the closer, so its outcome is the same disposition,
    # read after the start (2026-12-03, `opener:start`).
    "opener": closer_outcome,
}


# ---- Where the next hook belongs: closer decision points that fail above baseline (FYI) ----------
#
# WHY (owner, 2026-11-29). A hook is worth placing where work FAILS more often than the lane's norm and
# no capability is offered yet. pattern_miner cannot find those points: its contract needs research-
# subject identity (spec hash, base sha, subject arms) that lane records do not carry, and inventing it
# would corrupt mining (0 of 4,933 events accepted). This reads the closer's own rounds and dispositions.
#
# It is a DEMAND signal, not a cause: work that reaches a repair or a salvage was already struggling, so
# such points sit above baseline by construction. It says where a capability would meet failing work,
# not that the point causes the failure. The three corrections it applies (review of the first draft):
#   overlap   - one issue passes several points; every row counts DISTINCT issues and prints the share
#               of its failing issues already listed in rows above it, so rows are never summed;
#   baseline  - a row is listed only with >= GAP_MIN_JUDGED judged issues and a not-met rate above the
#               lane's baseline by 2 standard errors; rows rank by failures in excess of baseline;
#   infra     - states, waits, errors, holds and outcome-recording actions are not decision points
#               (GAP_NON_DECISION), and infra reasons inside decision actions are dropped (GAP_INFRA).
# Bound points are SHOWN with their capabilities, never hidden (binding prioritises, never conceals).
#
# Expiry: if no new `<lane>:<decision>` binding cites this list by GAP_EXPIRES, remove it; the header
# prints the date, so the stop rule is visible where the list is read.

GAP_WINDOW_DAYS = 30
GAP_MIN_JUDGED = 20
GAP_EXPIRES = "2026-12-27"
GAP_NON_DECISION = frozenset(
    {
        "complete", "deferred", "skip-held", "error", "probe", "probe-unreadable", "await-verdict",
        "close-met", "close-pass", "orphan-close", "merge", "repair-merge", "repair-pr-close",
        "starved", "judge-failed", "judge-unusable", "request-verify", "rerequest-verify",
        "followup",  # records the follow-up disposition itself: 95% "not met" by definition
    }
)  # fmt: skip
GAP_NON_DECISION_PREFIXES = ("wait-", "collect:", "host:")
GAP_INFRA = re.compile(
    r"REST allowance|rate.?limit|machine load|hold label|time budget|provision failed",
    re.IGNORECASE,
)
GAP_HOOK_FOR_ACTION = {"repair-dispatch": "closer:repair"}


def _gap_reason(text: str) -> str:
    text = re.sub(r"[\w.-]+/[\w.-]+#\d+", "<ref>", text or "")
    text = re.sub(r"#\d+", "#<n>", text)
    text = re.sub(r"\b[0-9a-f]{7,40}\b", "<sha>", text)
    text = re.sub(r"\b\d+(?:\.\d+)?\b", "<n>", text)
    return " ".join(text.split())[:80]


def _gap_ts(value: Any) -> float:
    if isinstance(value, int | float):
        return float(value) if math.isfinite(value) else 0.0  # NaN/inf: outside every window
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _is_decision(action: str) -> bool:
    return (
        bool(action)
        and action not in GAP_NON_DECISION
        and not action.startswith(GAP_NON_DECISION_PREFIXES)
    )


def failure_gaps(
    *,
    now: float | None = None,
    rounds_path: Path | None = None,
    outcome: Callable[[str, int], bool | None] | None = None,
    bindings: dict[str, list[str]] | None = None,
) -> dict:
    """Closer decision points whose issues end `not met` above the lane's baseline. Read-only."""
    now = time.time() if now is None else now
    since = now - GAP_WINDOW_DAYS * 86400
    path = Path(rounds_path or _state_dir() / "closer-core" / "rounds.jsonl")
    read = outcome or closer_outcome()
    bindings = bound_hooks() if bindings is None else bindings
    first_seen: dict[str, float] = {}
    at_point: dict[str, dict[str, float]] = {}
    reasons: dict[str, dict[str, set[str]]] = {}
    unreadable = 0  # printed with the result: a dropped record is disclosed, never silent
    with path.open() as fh:
        for line in fh:
            try:
                row = json.loads(line)
            except ValueError:
                unreadable += line.strip() != ""
                continue
            if not isinstance(row, dict):
                unreadable += 1
                continue
            ts = _gap_ts(row.get("ts"))
            if ts < since:
                continue
            for item in row.get("items") or []:
                target, action = item.get("target"), str(item.get("action") or "")
                if not target:
                    continue
                first_seen[target] = min(ts, first_seen.get(target, ts))
                reason = str(item.get("reason") or item.get("error") or "")
                if not _is_decision(action) or GAP_INFRA.search(reason):
                    continue
                seen = at_point.setdefault(action, {})
                seen[target] = min(ts, seen.get(target, ts))
                reasons.setdefault(action, {}).setdefault(_gap_reason(reason), set()).add(target)
    judged = {t: read(t, int(ts)) for t, ts in first_seen.items()}
    judged = {t: ok for t, ok in judged.items() if ok is not None}
    if not judged:
        return {
            "status": "unmeasured",
            "baseline": None,
            "judged": 0,
            "rows": [],
            "unreadable": unreadable,
        }
    base = sum(not ok for ok in judged.values()) / len(judged)
    rows: list[dict[str, Any]] = []
    for action, targets in at_point.items():
        verdicts = {t: read(t, int(ts)) for t, ts in targets.items()}
        verdicts = {t: ok for t, ok in verdicts.items() if ok is not None}
        n = len(verdicts)
        failing = {t for t, ok in verdicts.items() if not ok}
        if n < GAP_MIN_JUDGED:
            continue
        rate = len(failing) / n
        # strictly above, then by 2 SE: at a 0% or 100% baseline the SE is 0 and equal is not above
        if rate <= base or rate - base < 2 * math.sqrt(base * (1 - base) / n):
            continue
        hook = GAP_HOOK_FOR_ACTION.get(action, f"closer:{action}")
        top = sorted(reasons[action].items(), key=lambda kv: (-len(kv[1]), kv[0]))[:2]
        rows.append(
            {
                "action": action,
                "hook": hook,
                "judged": n,
                "not_met": len(failing),
                "rate": rate,
                "excess": len(failing) - n * base,
                "bound": bindings.get(hook, []),
                "reasons": [(r, len(t)) for r, t in top],
                "_failing": failing,
            }
        )
    rows.sort(key=lambda r: (-r["excess"], r["action"]))
    above: set[str] = set()
    for row in rows:
        failing = row.pop("_failing")
        row["shared_above"] = len(failing & above) / len(failing) if failing else 0.0
        above |= failing
    return {
        # `incomplete`: measured, but some rounds lines could not be read (count beside it)
        "status": "incomplete" if unreadable else "ok",
        "baseline": base,
        "judged": len(judged),
        "rows": rows,
        "unreadable": unreadable,
    }


def format_gaps(out: dict) -> list[str]:
    if out["status"] not in ("ok", "incomplete"):
        return [f"lane failure gaps: unmeasured ({out.get('detail') or 'no judged closer issue'})"]
    head = (
        f"lane failure gaps (closer, {GAP_WINDOW_DAYS} d; where failing work meets a decision, not "
        f"its cause; expires {GAP_EXPIRES} unless a binding cites it): baseline "
        f"{out['baseline']:.0%} not met over {out['judged']} judged issues"
    )
    if out.get("unreadable"):
        head += f"; {out['unreadable']} unreadable rounds line(s) skipped"

    if not out["rows"]:
        return [head, "  no closer decision point fails above baseline"]
    lines = [head]
    for r in out["rows"]:
        bound = f"bound: {', '.join(r['bound'])}" if r["bound"] else "UNBOUND"
        why = "; ".join(f"'{text or '(no reason)'}' ({n})" for text, n in r["reasons"])
        lines.append(
            f"  {r['hook']} ({r['action']}): {r['rate']:.0%} not met of {r['judged']} judged "
            f"(+{100 * (r['rate'] - out['baseline']):.0f} pts, {r['excess']:.0f} more than baseline); "
            f"{bound}; {r['shared_above']:.0%} of its failing issues also in rows above; "
            f"top reasons (issues seen): {why}"
        )
    return lines


def gaps_report(**kw: Any) -> dict:
    """failure_gaps + its lines; an unreadable source prints `unmeasured`, never an empty list."""
    try:
        out = failure_gaps(**kw)
    except OSError as exc:
        out = {"status": "unmeasured", "rows": [], "detail": f"{type(exc).__name__}: {exc}"[:160]}
    return {**out, "lines": format_gaps(out)}


def compare(
    hook: str,
    capability: str,
    *,
    outcome: Callable[[str, int], bool | None] | None = None,
    ledger: dict | None = None,
    now: float | None = None,
) -> dict:
    """Invoke arm vs hold arm on the lane's own outcome. `unmeasured` when no reader exists. An
    assignment younger than JUDGE_AFTER_HOURS is counted as `maturing`, never judged."""
    lane = hook.split(":", 1)[0]
    try:
        reader = outcome or OUTCOME_READERS[lane]()
    except Exception as exc:  # noqa: BLE001
        return {"hook": hook, "capability": capability, "unmeasured": f"no outcome reader: {exc}"}
    arms = {"invoke": [0, 0, 0, 0], "hold": [0, 0, 0, 0]}  # assigned, judged, success, maturing
    cutoff = (time.time() if now is None else now) - JUDGE_AFTER_HOURS * 3600
    for rec in arm_records(hook, capability, ledger=ledger):
        tally = arms[rec["arm"]]
        tally[0] += 1
        if rec["ts"] > cutoff:
            tally[3] += 1
            continue
        try:
            result = reader(rec["target"], rec["ts"])
        except Exception:  # noqa: BLE001 - an unreadable outcome stays unjudged
            result = None
        if result is not None:
            tally[1] += 1
            tally[2] += int(result)
    out: dict[str, Any] = {"hook": hook, "capability": capability}
    for side, (assigned, judged, ok, maturing) in arms.items():
        out[side] = {
            "assigned": assigned,
            "judged": judged,
            "success": ok,
            "maturing": maturing,
            "rate": (ok / judged) if judged else None,
        }
    inv, hold = out["invoke"], out["hold"]
    if inv["rate"] is not None and hold["rate"] is not None:
        se = math.sqrt(
            inv["rate"] * (1 - inv["rate"]) / inv["judged"]
            + hold["rate"] * (1 - hold["rate"]) / hold["judged"]
        )
        out["uplift"] = inv["rate"] - hold["rate"]
        out["needed"] = max(MIN_UPLIFT, 2 * se)
    out["per_arm_for_min_uplift"] = per_arm_needed(hold["rate"])
    return out


def per_arm_needed(base_rate: float | None) -> int | None:
    """Judged targets per arm at which 2 standard errors of the difference shrink to MIN_UPLIFT,
    at this base rate. Printed beside `short: k of MIN_PER_ARM`, because MIN_PER_ARM alone hid that a
    30-per-arm trial at a 65% base rate can show only a ~25-point uplift (2026-12-02). None when the
    hold arm has no judged target yet."""
    if base_rate is None:
        return None
    p = min(max(base_rate, 0.05), 0.95)  # a 0% or 100% early read is not a variance estimate
    return math.ceil(2 * p * (1 - p) * (2 / MIN_UPLIFT) ** 2)


def decide(cmp: dict, status: str, required_here: int, required_total: int) -> str:
    """One of: keep, short, propose, demote, full, unmeasured."""
    if "unmeasured" in cmp:
        return "unmeasured"
    if status == "vetoed":
        return "keep"
    inv, hold = cmp["invoke"]["judged"], cmp["hold"]["judged"]
    if min(inv, hold) < MIN_PER_ARM:
        return "short"
    uplift, needed = cmp.get("uplift", 0.0), cmp.get("needed", MIN_UPLIFT)
    if status == "required":
        return "demote" if uplift <= 0 else "keep"
    if uplift >= needed:
        if required_here >= MAX_REQUIRED_PER_HOOK or required_total >= MAX_REQUIRED:
            return "full"
        return "propose"
    return "keep"


def bound_hooks() -> dict[str, list[str]]:
    import capability_advisor

    hooks = {}
    for surface, bindings in capability_advisor.SURFACE_BINDINGS.items():
        lane = surface.split(":", 1)[0]
        if ":" in surface and lane in OUTCOME_READERS and isinstance(bindings, dict):
            hooks[surface] = sorted(k for k in bindings if k != capability_advisor.NO_BINDING)
    return hooks


def review(
    *,
    now: int | None = None,
    hooks: dict[str, list[str]] | None = None,
    state: dict | None = None,
    path: Path | None = None,
    compare_fn: Callable[[str, str], dict] | None = None,
    write: bool = True,
) -> dict:
    """Apply due proposals and demotions, file new proposals; FYI lines for the weekly review."""
    now = int(time.time()) if now is None else now
    state = load_state(path) if state is None else state
    hooks = bound_hooks() if hooks is None else hooks
    # The default comparator judges on the review's own clock, so an explicit `now` moves both.
    compare_fn = compare_fn or (lambda h, c: compare(h, c, now=now))
    lines, rows = [], []
    if not hooks:
        lines.append("lane hooks: none bound (no `<lane>:<decision>` surface binds a capability)")
    for hook, caps in sorted(hooks.items()):
        for cid in caps:
            entry = state.setdefault(hook, {}).setdefault(cid, {"status": "offered"})
            required_here = sum(1 for e in state[hook].values() if e.get("status") == "required")
            required_total = sum(
                1 for h in state.values() for e in h.values() if e.get("status") == "required"
            )
            cmp = compare_fn(hook, cid)
            verdict = decide(cmp, entry.get("status", "offered"), required_here, required_total)
            proposed = entry.get("proposed_at")
            if proposed is not None and entry.get("status") == "offered":
                # A proposal applies only if the comparison STILL supports it when it comes due; an
                # uplift that faded, or a hook that filled meanwhile, withdraws it.
                if verdict != "propose":
                    entry.pop("proposed_at", None)
                    entry["withdrawn_at"] = now
                    verdict = "withdrawn"
                elif now - proposed >= PROPOSAL_DAYS * 86400:
                    entry.update(status="required", required_at=now)
                    entry.pop("proposed_at", None)
                    verdict = "promoted"
            elif verdict == "propose":
                entry["proposed_at"] = now
            elif verdict == "demote":
                entry.update(status="offered", demoted_at=now)
            rows.append(
                {
                    "hook": hook,
                    "capability": cid,
                    "status": entry["status"],
                    "decision": verdict,
                    "compare": cmp,
                }
            )
            lines.append(_line(hook, cid, entry, verdict, cmp, now))
    if write:
        save_state(state, path)
    return {"rows": rows, "lines": lines, "state": state}


def _line(hook: str, cid: str, entry: dict, verdict: str, cmp: dict, now: int) -> str:
    if verdict == "unmeasured":
        return (
            f"lane hook {hook} {cid}: {entry['status']}; outcome unmeasured ({cmp['unmeasured']})"
        )
    i, h = cmp["invoke"], cmp["hold"]
    arms = (
        f"invoke {i['success']}/{i['judged']} judged ({i.get('assigned', i['judged'])} assigned, "
        f"{i.get('maturing', 0)} maturing), "
        f"hold {h['success']}/{h['judged']} judged ({h.get('assigned', h['judged'])} assigned, "
        f"{h.get('maturing', 0)} maturing)"
    )
    need = cmp.get("per_arm_for_min_uplift")
    power = (
        f"; a {round(MIN_UPLIFT * 100)}-point uplift needs ~{need} judged per arm at this base rate"
        if need
        else ""
    )
    tail = {
        "short": f"short: {min(i['judged'], h['judged'])} of {MIN_PER_ARM} per arm",
        "propose": "proposed for required"
        + (
            f", applies in {max(0, PROPOSAL_DAYS - (now - entry['proposed_at']) // 86400)} d unless vetoed"
            if entry.get("proposed_at") is not None
            else ""
        ),
        "full": f"would qualify; hook or system at its cap ({MAX_REQUIRED_PER_HOOK}/{MAX_REQUIRED})",
        "demote": "demoted: the uplift is gone",
        "promoted": f"promoted to required after {PROPOSAL_DAYS} d with no veto",
        "withdrawn": "proposal withdrawn: the comparison no longer supports it",
        "keep": "no change",
    }[verdict]
    return f"lane hook {hook} {cid}: {entry['status']}; {arms}; {tail}{power}"


def veto(hook: str, capability: str, *, path: Path | None = None, clear: bool = False) -> dict:
    state = load_state(path)
    entry = state.setdefault(hook, {}).setdefault(capability, {"status": "offered"})
    entry["status"] = "offered" if clear else "vetoed"
    entry.pop("proposed_at", None)
    save_state(state, path)
    return entry


def _selftest() -> None:
    # Arms are deterministic and roughly balanced.
    sides = [arm("closer:t", "cap", f"o/r#{n}") for n in range(400)]
    assert sides == [arm("closer:t", "cap", f"o/r#{n}") for n in range(400)]
    assert 150 < sides.count("invoke") < 250, sides.count("invoke")
    req = [arm("closer:t", "cap", f"o/r#{n}", "required") for n in range(400)]
    assert req.count("hold") < 70 and req.count("hold") > 15, req.count("hold")
    assert all(arm("closer:t", "cap", f"o/r#{n}", "vetoed") == "hold" for n in range(20))
    # offer(): bound and not declined capabilities get an arm and a record; failures never raise.
    recorded = []
    answer = {
        "experiment_id": "advice:x",
        "capabilities": [
            {"capability_id": "a", "bound": True},
            {"capability_id": "b", "bound": True, "auto_declined": {"kind": "scope_too_small"}},
            {"capability_id": "c", "bound": False},
        ],
    }
    res = offer(
        "closer:t",
        target="o/r#1",
        repository="o/r",
        text="t",
        advise=lambda *a, **k: answer,
        recorder=lambda *a, **k: recorded.append((a, k)),
        state={},
    )
    assert res["declined"] == ["b"] and len(res["invoke"] + res["hold"]) == 1 and len(recorded) == 1
    boom = offer(
        "closer:t",
        target="o/r#1",
        repository="o/r",
        text="t",
        advise=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")),
        state={},
    )
    assert boom["invoke"] == [] and "advisor unavailable" in boom["error"]

    # decide(): short, propose, full, demote, keep.
    def cmp(i_ok, i_n, h_ok, h_n):
        c = {
            "invoke": {"judged": i_n, "success": i_ok, "rate": i_ok / i_n},
            "hold": {"judged": h_n, "success": h_ok, "rate": h_ok / h_n},
        }
        se = math.sqrt(
            c["invoke"]["rate"] * (1 - c["invoke"]["rate"]) / i_n
            + c["hold"]["rate"] * (1 - c["hold"]["rate"]) / h_n
        )
        c.update(uplift=c["invoke"]["rate"] - c["hold"]["rate"], needed=max(MIN_UPLIFT, 2 * se))
        return c

    assert decide(cmp(9, 10, 5, 10), "offered", 0, 0) == "short"
    assert decide(cmp(36, 40, 20, 40), "offered", 0, 0) == "propose"
    assert decide(cmp(36, 40, 20, 40), "offered", MAX_REQUIRED_PER_HOOK, 0) == "full"
    assert decide(cmp(21, 40, 20, 40), "offered", 0, 0) == "keep"
    assert decide(cmp(20, 40, 24, 40), "required", 1, 1) == "demote"
    assert decide({"unmeasured": "x"}, "offered", 0, 0) == "unmeasured"
    # review(): a proposal applies after PROPOSAL_DAYS, a veto stops it, lines name both arms.
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp) / "s.json"
        good = lambda h, c: cmp(36, 40, 20, 40)  # noqa: E731
        r1 = review(now=1000, hooks={"closer:t": ["a"]}, path=p, compare_fn=good)
        assert r1["rows"][0]["decision"] == "propose" and "applies in 7 d" in r1["lines"][0], r1[
            "lines"
        ]
        r2 = review(
            now=1000 + PROPOSAL_DAYS * 86400, hooks={"closer:t": ["a"]}, path=p, compare_fn=good
        )
        assert load_state(p)["closer:t"]["a"]["status"] == "required", r2["lines"]
        veto("closer:t", "a", path=p)
        r3 = review(now=1000 + 9 * 86400, hooks={"closer:t": ["a"]}, path=p, compare_fn=good)
        assert r3["rows"][0]["status"] == "vetoed" and r3["rows"][0]["decision"] == "keep"
        empty = review(now=1, hooks={}, path=p, compare_fn=good)
        assert empty["lines"] == [
            "lane hooks: none bound (no `<lane>:<decision>` surface binds a capability)"
        ]
    # failure gaps: an empty list says so, an unreadable source says unmeasured (never silence).
    drained = {"status": "ok", "baseline": 0.25, "judged": 40, "rows": []}
    assert format_gaps(drained)[1] == "  no closer decision point fails above baseline"
    with tempfile.TemporaryDirectory() as tmp:
        missing = gaps_report(rounds_path=Path(tmp) / "none.jsonl", outcome=lambda *a: None)
    assert missing["status"] == "unmeasured" and "unmeasured" in missing["lines"][0]
    assert not _is_decision("wait-repair") and not _is_decision("followup")
    assert _is_decision("repair-dispatch") and GAP_INFRA.search("REST allowance exhausted")

    # An arm inside its outcome window is maturing, never judged; the line's size is finite.
    day, now = 86400, 10 * 86400
    young_old = {
        "cap": {
            "event_history": [
                {
                    "timestamp": now - 3 * day,
                    "metadata": {"lane_hook": "h:x", "arm": "hold", "target": "o/r#1"},
                },
                {
                    "timestamp": now - 3600,
                    "metadata": {"lane_hook": "h:x", "arm": "hold", "target": "o/r#2"},
                },
            ]
        }
    }
    matured = compare("h:x", "cap", outcome=lambda t, ts: True, ledger=young_old, now=now)
    assert matured["hold"]["judged"] == 1 and matured["hold"]["maturing"] == 1
    assert per_arm_needed(None) is None and per_arm_needed(0.65) == 182
    print(
        "lane_hooks selftest OK (deterministic arms, offer never raises, decide, review, veto, gaps,"
        " maturing)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("review", help="apply due proposals, file new ones, print FYI lines")
    sub.add_parser("gaps", help="closer decision points failing above baseline (FYI)")
    v = sub.add_parser("veto", help="never promote this capability at this hook")
    v.add_argument("hook")
    v.add_argument("capability")
    v.add_argument("--clear", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    if args.cmd == "gaps":
        print("\n".join(gaps_report()["lines"]))
        return 0
    if args.cmd == "veto":
        print(json.dumps(veto(args.hook, args.capability, clear=args.clear)))
        return 0
    result = review(write=not args.dry_run)
    print("\n".join(result["lines"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
