#!/usr/bin/env python3
"""Capabilities that are not succeeding once preliminary evidence exists, raised as owner questions
about how to improve them (owner direction, 2026-12-04).

The owner's words: "find a way to check capabilities that don't appear to be succeeding after
preliminary evidence arrives and force a conversation with a human about options for improving
them." Two halves, and this module is the first:

1. THE CHECK (here, run by the weekly switch review). It reads two measurements that already
   exist and flags a capability whose chain moved far enough to be evidence and then broke:
   - a value-chain monitor row (`value_chain_monitor.report`) that was USED and is not acted on,
     ACTED ON with no outcome, or reached OUTCOMES with no success. Thresholds are in the
     `MONITOR_RULES` table, each with its reason. A row whose chain never moved (invocation 0, or
     every later step unmeasured) is not flagged: that is a wiring or measurement question, which
     the switch review and the monitor's own first break already report.
   - a lane decision-point hook (`lane_hooks.review`) whose invoke arm, with both arms past
     `HOOK_MIN_JUDGED`, does no better than its hold arm.
   Each flagged item becomes ONE owner question, `capability-improve:<capability>[@<hook>]`,
   through the existing non-blocking protocol (`feedback.record_owner_question`): default "keep
   collecting; no change", auto-ratified at `QUESTION_EXPIRY_DAYS`.
2. THE CONVERSATION. Owner questions alone were answered 9 times in 118 (109 expired on their
   default, measured 2026-12-04), so a question nobody puts in front of the owner is a log line.
   The session-start owner-question surface (`feedback.py questions --session-start`) lists open
   `capability-improve:` questions first to an attended Claude Code session, which briefs each item
   (the value chain, the first break, the improvement options with what each changes), asks with
   AskUserQuestion, records the answer and carries out what was decided, by
   docs/CAPABILITY_IMPROVE_PROCEDURE.md. Until 2026-12-15 the weekly scheduled task
   `capability-improvement-conversation` did this; it ran unattended, where AskUserQuestion reaches
   nobody, and recorded 0 answers in its 2 runs.

Attention (human-involvement check, 2026-12-04): 5 items flag on the 2026-11-28 report; at most
`MAX_NEW_PER_WINDOW` (2) are raised per `ASK_WINDOW_DAYS` (7), ~10 minutes each with a prepared
brief: 20 min/week against a 30 min/week budget (ratio 0.67) for the three weeks the first five take,
then the arrival rate of newly failing capabilities (estimated well under 1 a week). Every item is
optional: silence ratifies "keep collecting", nothing waits on an answer, and the cap makes a
backlog of OPEN questions impossible (at most 2 open per window, each expiring in 7 days).

Gate check (latched-gate, the cap): what drains it is the window sliding past each ask's own
timestamp, which runs whatever the cap says; the window that counts asks and the window that
releases them are the one constant `ASK_WINDOW_DAYS`; held items are printed with their count
beside the cap (`held N for a later week`), and a run with nothing flagged prints that it checked
K rows and found none, which is a reachable, tested line.

Re-asking: never while a question on the same key is open. After one expired or was answered,
again only when the evidence count has at least doubled (`REASK_GROWTH`), so a capability stays
one conversation until there is materially more to say. The count the last ask rested on is kept
in that question's `run_id` (`capability-improve/n=<n>`), so the history lives in the Brain's own
table, not a second store.

Kill switch: `ORCH_CAPABILITY_IMPROVE=0` (the section reports itself off). Rollback: drop the
`--raise-improvement` argument from orchestrate.sh; nothing else reads these questions except the
conversation task.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from typing import Any, Callable, Mapping

TARGET_PREFIX = "capability-improve:"
RUN_ID_PREFIX = "capability-improve/n="
DEFAULT_ACTION = "keep collecting; no change"
OPTIONS = ["improve (say how)", "keep collecting", "retire or unbind", "investigate first"]
QUESTION_EXPIRY_DAYS = 7.0
ASK_WINDOW_DAYS = 7.0
MAX_NEW_PER_WINDOW = 2
REASK_GROWTH = 2.0
HOOK_MIN_JUDGED = 15  # per arm; half of lane_hooks.MIN_PER_ARM: preliminary, not a verdict
MIN_ACTIONABLE = 10
KILL_SWITCH = "ORCH_CAPABILITY_IMPROVE"

# (break, evidence field, minimum evidence, test, reason). Evaluated in order; the first that holds
# names the item's break. Evidence is the count that must be large enough before a zero downstream
# means anything.
MONITOR_RULES: tuple[tuple[str, str, int, Callable[[dict, int], bool], str], ...] = (
    (
        "not_acted_on",
        "actionable",
        MIN_ACTIONABLE,
        lambda r, n: (r.get("acted_on") or 0) <= 0.05 * n,
        "at least 10 {results} results, of which 5% or fewer were acted on",
    ),
    (
        "no_outcome",
        "acted_on",
        10,
        lambda r, n: (r.get("outcome") or 0) == 0
        and (r.get("outcome_open") or 0) + (r.get("outcome_awaiting_sweep") or 0) < n / 2,
        "at least 10 acted on, no terminal outcome, and fewer than half still able to resolve",
    ),
    (
        "no_success",
        "outcome",
        3,
        lambda r, n: (r.get("outcome_success") or 0) == 0,
        "at least 3 terminal outcomes and none a success",
    ),
)


def enabled(env: Mapping[str, str] | None = None) -> bool:
    source: Mapping[str, str] = os.environ if env is None else env
    return str(source.get(KILL_SWITCH, "1")).strip() != "0"


def chain_line(row: dict) -> str:
    """The monitor's own numbers, in its order, so the question carries the evidence."""
    demand = row.get("situation_count")
    parts = [
        f"demand {'unmeasured' if demand is None else demand}",
        f"invocation {row.get('invocation_count')}",
        f"usable {'unmeasured' if row.get('usable') is None else row.get('usable')}",
    ]
    if "actionable" in row:
        actionable = row["actionable"]
        parts.append(f"actionable {'unmeasured' if actionable is None else actionable}")
    parts += [
        f"acted_on {row.get('acted_on')}",
        f"outcome {row.get('outcome')}",
        f"success {row.get('outcome_success')}",
    ]
    return "; ".join(parts)


# ORDER BY CONVERSION, AND INSTRUMENT FIRST (owner decision F5, 2026-12-21). The order was evidence
# size alone (`-n`), so the most-invoked rows took the two weekly slots whatever their conversion:
# runtime-ac-checks@closer:repair (n=81) ahead of rows converting nothing. And 7 of the 8 candidates of
# 2026-12-21 carried a break label their own records contradict, so a question about "improving" them
# would have asked the owner about a counting defect. Now:
# - `ratio` is the rule's downstream step over its upstream step; the lowest is asked first, and
#   evidence size breaks ties;
# - a row the monitor judges `inconsistent` (a downstream count above its upstream one, so the
#   ratio means nothing) is never asked: it is `held_for_instrument`, and the value-chain
#   monitor's instrument findings file an agent issue for the reader, as for every inconsistent row
#   (`instrument_findings.py`, instrument `value-chain-monitor`). The cap stays 2 a week.
RULE_RATIO: dict[str, Callable[[dict, int], float]] = {
    "not_acted_on": lambda r, n: (r.get("acted_on") or 0) / n,
    "no_outcome": lambda r, n: (
        (r.get("outcome") or 0)
        + (r.get("outcome_open") or 0)
        + (r.get("outcome_awaiting_sweep") or 0)
    )
    / n,
    "no_success": lambda r, n: (r.get("outcome_success") or 0) / n,
}


def monitor_candidates(rows: list[dict]) -> list[dict]:
    out = []
    for row in rows or []:
        has_actionable = "actionable" in row
        actionable = row.get("actionable", row.get("usable"))
        if has_actionable and (not isinstance(actionable, int) or actionable < MIN_ACTIONABLE):
            continue
        for brk, field, minimum, test, reason in MONITOR_RULES:
            n = actionable if field == "actionable" else row.get(field)
            if not isinstance(n, int) or n < minimum:
                continue
            if test(row, n):
                reason = reason.format(results="actionable" if has_actionable else "usable")
                out.append(
                    {
                        "key": row["capability"],
                        "capability": row["capability"],
                        "hook": None,
                        "break": brk,
                        "n": n,
                        "ratio": RULE_RATIO[brk](row, n),
                        "integrity": row.get("integrity"),
                        "evidence": f"{chain_line(row)} (rule: {reason})",
                    }
                )
                break
    return out


def hook_candidates(rows: list[dict]) -> list[dict]:
    out = []
    for row in rows or []:
        cmp = row.get("compare") or {}
        inv, hold = cmp.get("invoke") or {}, cmp.get("hold") or {}
        if "unmeasured" in cmp or inv.get("rate") is None or hold.get("rate") is None:
            continue
        if min(inv.get("judged", 0), hold.get("judged", 0)) < HOOK_MIN_JUDGED:
            continue
        if inv["rate"] > hold["rate"]:
            continue
        out.append(
            {
                "key": f"{row['capability']}@{row['hook']}",
                "capability": row["capability"],
                "hook": row["hook"],
                "break": "no_uplift",
                "n": inv["judged"] + hold["judged"],
                # The invoke arm's rate against the hold arm's: 1.0 is no uplift, lower is harm.
                "ratio": inv["rate"] / hold["rate"] if hold["rate"] else 0.0,
                "evidence": (
                    f"at {row['hook']}: invoked {inv['success']}/{inv['judged']} met "
                    f"({inv['rate']:.0%}) vs held {hold['success']}/{hold['judged']} "
                    f"({hold['rate']:.0%}); status {row.get('status')}"
                ),
            }
        )
    return out


def question_text(item: dict) -> str:
    where = f" at the {item['hook']} decision point" if item["hook"] else ""
    return (
        f"{item['capability']}{where} is not succeeding on preliminary evidence "
        f"({item['break']}): {item['evidence']}. Improve it (how?), keep collecting, retire or "
        f"unbind it, or investigate first?"
    )


def prior_n(run_id: Any) -> int | None:
    m = re.fullmatch(re.escape(RUN_ID_PREFIX) + r"(\d+)", str(run_id or ""))
    return int(m.group(1)) if m else None


def held_for_instrument(candidates: list[dict]) -> tuple[list[dict], list[dict]]:
    """(askable, held): a candidate whose row the monitor judged `inconsistent` is held for the
    instrument, never put to the owner. Drained by the reader's repair: the next weekly run
    recomputes `integrity` from the repaired row, and a consistent row is askable again."""
    held = [c for c in candidates if c.get("integrity") == "inconsistent"]
    return [c for c in candidates if c.get("integrity") != "inconsistent"], held


def select(
    candidates: list[dict], history: list[dict], *, now: int
) -> tuple[list[dict], list[dict], list[dict]]:
    """(to_raise, held_by_cap, waiting) from the candidates and the Brain's question history.

    `waiting`: an open question on the key, or evidence not yet `REASK_GROWTH`x the last ask's.
    `held_by_cap`: eligible, but this window's `MAX_NEW_PER_WINDOW` asks are spent; next window.
    Eligible items go lowest conversion first (`ratio`), then the larger evidence count.
    """
    last: dict[str, dict] = {}
    for q in history:  # oldest first, so the last write per key wins
        last[str(q["target"])[len(TARGET_PREFIX) :]] = q
    window_start = now - ASK_WINDOW_DAYS * 86400
    asked_in_window = sum(1 for q in history if q["ts"] >= window_start)
    eligible, waiting = [], []
    for item in candidates:
        prev = last.get(item["key"])
        if prev is None:
            eligible.append(item)
            continue
        q = prev
        if q["status"] == "open" and q.get("expires_ts", 0) > now:
            waiting.append({**item, "why": "open question"})
            continue
        before = prior_n(q.get("run_id"))
        if before and item["n"] < REASK_GROWTH * before:
            waiting.append(
                {**item, "why": f"asked at n={before}; re-asks at {int(REASK_GROWTH * before)}"}
            )
            continue
        eligible.append(item)
    eligible.sort(key=lambda it: (it.get("ratio", 1.0), -it["n"], it["key"]))
    room = max(0, MAX_NEW_PER_WINDOW - asked_in_window)
    return eligible[:room], eligible[room:], waiting


def section(
    rep: dict,
    *,
    raise_questions: bool,
    now: int | None = None,
    env: Mapping[str, str] | None = None,
    history_fn: Callable[[str], list[dict]] | None = None,
    record_fn: Callable[..., dict] | None = None,
) -> dict:
    """The weekly check. Reads the value chain and lane-hook rows already in `rep`."""
    now = int(time.time()) if now is None else now
    if not enabled(env):
        return {"status": "disabled", "lines": [f"capability improvement: off ({KILL_SWITCH}=0)"]}
    vc_rows = (rep.get("value_chain") or {}).get("rows") or []
    hook_rows = (rep.get("lane_hooks") or {}).get("rows") or []
    candidates = monitor_candidates(vc_rows) + hook_candidates(hook_rows)
    if history_fn is None or record_fn is None:
        import feedback

        history_fn = history_fn or feedback.owner_questions_with_target_prefix
        record_fn = record_fn or feedback.record_owner_question
    try:
        history = history_fn(TARGET_PREFIX)
    except Exception as exc:  # noqa: BLE001 - unreadable history: ask nothing, say why
        return {
            "status": "unknown",
            "candidates": candidates,
            "lines": [f"capability improvement: history unreadable, asked nothing ({exc!r:.160})"],
        }
    askable, instrument_held = held_for_instrument(candidates)
    to_raise, held, waiting = select(askable, history, now=now)
    raised, errors = [], []
    for item in to_raise:
        if not raise_questions:
            continue
        try:
            res = record_fn(
                question_text(item),
                DEFAULT_ACTION,
                run_id=f"{RUN_ID_PREFIX}{item['n']}",
                target=f"{TARGET_PREFIX}{item['key']}",
                repo="orchestrator",
                options=OPTIONS,
                expires_days=QUESTION_EXPIRY_DAYS,
            )
            raised.append({**item, "question_id": res.get("question_id")})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{item['key']}: {str(exc)[:120]}")
    out = {
        "status": "ok",
        "checked": {"value_chain_rows": len(vc_rows), "hook_rows": len(hook_rows)},
        "candidates": candidates,
        "raised": raised,
        "would_raise": [] if raise_questions else to_raise,
        "held_by_cap": held,
        "held_for_instrument": instrument_held,
        "waiting": waiting,
        "errors": errors,
    }
    out["lines"] = format_lines(out)
    return out


def format_lines(sec: dict) -> list[str]:
    checked = sec.get("checked", {})
    head = (
        f"capability improvement: {len(sec['candidates'])} not succeeding on preliminary evidence "
        f"(checked {checked.get('value_chain_rows', 0)} value-chain rows, "
        f"{checked.get('hook_rows', 0)} lane-hook pairs)"
    )
    if not sec["candidates"]:
        return [head + "; none flagged"]
    asked = sec["raised"] or sec["would_raise"]
    verb = "raised" if sec["raised"] else "would raise (no --raise-improvement)"
    lines = [
        head + f"; {verb} {len(asked)} (cap {MAX_NEW_PER_WINDOW} per {ASK_WINDOW_DAYS:g}d), "
        f"held {len(sec['held_by_cap'])} for a later week, waiting {len(sec['waiting'])}, "
        f"held for instrument: {len(sec.get('held_for_instrument') or [])}"
    ]
    label = "asked" if sec["raised"] else "would ask"
    for it in asked:
        lines.append(f"  {label}: {it['key']} ({it['break']}): {it['evidence']}")
    for it in sec["held_by_cap"]:
        lines.append(f"  held by cap: {it['key']} ({it['break']}, n={it['n']})")
    for it in sec.get("held_for_instrument") or []:
        lines.append(
            f"  held for instrument: {it['key']} ({it['break']} on an inconsistent row; its reader "
            "goes to an agent issue, not to the owner)"
        )
    for it in sec["waiting"]:
        lines.append(f"  waiting: {it['key']} ({it['why']})")
    for err in sec["errors"]:
        lines.append(f"  error: {err}")
    return lines


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument(
        "--report",
        default=os.path.join(
            os.environ.get("ORCH_STATE_DIR", os.path.expanduser("~/.codex/orchestrator")),
            "switch-review.json",
        ),
        help="the weekly switch review's JSON (default: the tick's)",
    )
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    with open(args.report, encoding="utf-8") as fh:
        rep = json.load(fh)
    sec = section(rep, raise_questions=False)
    print(json.dumps(sec, indent=2, default=str) if args.json else "\n".join(sec["lines"]))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
