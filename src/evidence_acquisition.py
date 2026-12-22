#!/usr/bin/env python3
"""Layer 3 — the evidence-acquisition lane.

Routes a BOUNDED amount of matching work at capabilities that are plausibly useful but
evidence-starved, so a gate that needs N independent durable reuses can actually reach them.

Why this is a lane and not a loop. `capabilities.unblock()` already decides WHETHER a capability is
worth feeding and this module does not re-decide it: exactly one branch there returns `feed: True`
(gate fully evaluated, no recorded failure/rework, just short of its reuse threshold). Everything
else -- retired, gate-blocked, unmeasured, trigger-less, or held by a documented default-off switch
-- is `feed: False`, and this lane simply obeys that. Re-deriving the decision here would create a
second opinion about the same question, which is how two evidence standards end up in one ledger.

LIVE BY DEFAULT SINCE 2026-12-06 (owner decision: "pass it candidates from the tick, wire a reader
for its routed output, and turn ORCH_EVIDENCE_ACQUISITION on"). `ORCH_EVIDENCE_ACQUISITION=0` is the
kill switch: plan-only, `routed` stays empty. Live, this lane still dispatches NOTHING itself. It
writes `routed` into its plan, and the capability's own consumer (`CONSUMERS`) reads it: today the
one consumer is `range_lane_rollout.build_rollout`, which puts routed targets first and tags the run
it launches `evidence-acquisition`, so `feedback.record_run` writes the influence edge the
value-chain monitor counts as acted on. That launch still needs the range lane's own triple guard
(`ORCH_RANGE_LANE_ROLLOUT=1`, `--apply`, `--confirm-rollout`, active tick), so turning this switch on
spends no capacity on its own.

CANDIDATES COME FROM THE TICK (2026-12-06). The tick passes `--candidates-from-backlog`: the
population the range lane itself plans from, read through its readers (the backlog, cached when
fresh and live when stale, plus opener-core's startable range records), and only when a capability
is feedable, because with nothing feedable the
plan is the same whatever the backlog holds. "Unread" and "read, zero" are different values
(`candidates_count` None vs 0) and the summary prints them differently.

EVERY CAPABILITY SHORT OF ITS THRESHOLD IS NAMED (`short_of_threshold`), in the bucket `unblock()`'s
own order puts it in: feedable, held by failures, threshold not encoded, `unacquirable` (the gate
requires an observation run records cannot supply, so no amount of routed work can lift it),
`awaiting_count` (a countable required observation is short of its count or measured unmet),
otherwise unevaluated, or held by a default-off switch (with the flag that would lift it, or "no
mapped flag"). Nothing is dropped silently.

WHAT IT WILL NOT DO, by construction:
  * feed a capability `unblock()` did not mark feedable, including a default-off switch;
  * exceed `MAX_FEEDS_PER_CYCLE` capabilities or `MAX_ITEMS_PER_CAPABILITY` items in one cycle;
  * invent work -- it only nominates items already present in the caller's candidate list;
  * create a queue for the owner. There is no approval step and nothing accumulates: an unfed
    capability is simply reconsidered next cycle, and the plan artifact is FYI.

HONEST STATE AT BUILD TIME (2026-08-22): the feedable set is 0 of 42. Every capability short of its
threshold is held by a documented default-off switch, which `unblock()` correctly refuses to feed.
So this lane no-ops today and says so in one line. That is deliberate: it was built to a design that
was already owner-approved, and it reports `nothing_to_feed` rather than looking broken or silently
doing nothing. Do NOT "fix" a persistent `nothing_to_feed` by relaxing the feed decision -- that
decision is the safety property, and the empty set is the honest answer until a switch is flipped.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import capabilities

# Bounded on both axes. A lane that can feed everything at once is a capacity incident, and the cap
# is per-cycle rather than cumulative so a backlog can never build up inside the lane itself.
MAX_FEEDS_PER_CYCLE = int(os.environ.get("ORCH_EVIDENCE_ACQUISITION_MAX_FEEDS") or 1)
MAX_ITEMS_PER_CAPABILITY = int(os.environ.get("ORCH_EVIDENCE_ACQUISITION_MAX_ITEMS") or 3)
LIVE_FLAG = "ORCH_EVIDENCE_ACQUISITION"
CAPABILITY_ID = "evidence-acquisition"
# How old a plan a consumer may still act on. ONE constant, read by the producer (it stamps the plan)
# and by every consumer (`routed_for`), so the window that writes a nomination and the window that
# drains it cannot drift apart. Two days: the step is daily (cadence_days 0 fires at >= 24h), and a
# plan one missed tick old is still today's population; older is not.
ROUTED_MAX_AGE_S = 2 * 86400


# Who acts on what this lane routes. A feedable capability with no entry here is still planned and
# reported (`unconsumed`), never routed: a nomination nothing reads is the defect this table closes.
# `accepts` returns the subset of candidates the consumer can execute, using the consumer's OWN filter,
# so there is one acceptance rule, not a copy of it here.
def _range_lane_accepts(items: list[dict]) -> list[dict]:
    import range_lane_rollout  # local: range_lane_rollout imports this module's constants

    selected, _skipped = range_lane_rollout._filter_backlog(
        {"items": items},
        task_types=set(range_lane_rollout.RANGE_TASK_TYPES),
        max_items=len(items) + 1,
    )
    wanted = {row["target"] for row in selected}
    return [item for item in items if item.get("target") in wanted]


CONSUMERS: dict[str, dict[str, Any]] = {
    "range-lane-rollout": {
        "consumer": "range_lane_rollout.py:build_rollout",
        "accepts": _range_lane_accepts,
    },
}


def live_enabled(env: Mapping[str, str] | None = None) -> bool:
    """True unless the kill switch is set to 0 (default ON since the 2026-12-06 owner decision)."""
    env = os.environ if env is None else env
    return str(env.get(LIVE_FLAG, "1")).strip() != "0"


def short_of_threshold(
    ledger: dict[str, Any] | None = None, *, now: int | None = None
) -> list[dict[str, Any]]:
    """Every live gated capability whose gate has not lifted, bucketed in `unblock()`'s own order.

    Observers are left out (unblock(): their gate is never chased with work). A capability whose
    liveness is not `deliberately_gated` is bucketed by that liveness, so it stays visible.

    Reporting only: the feed decision stays `unblock()`'s (`bucket == "feedable"` exactly when it
    says `feed: True`). The other buckets say WHY a capability cannot be fed and what would change
    that, so a held capability is a name with a reason rather than an absent row.
    """
    source = ledger if ledger is not None else capabilities.load_declared(capabilities.REG)
    caps = source.get("capabilities", source) if isinstance(source, dict) else {}
    rows: list[dict[str, Any]] = []
    for cap_id, cap in sorted(caps.items()):
        if cap.get("status") in capabilities.NOT_LIVE_STATES or not cap.get("gate_reason"):
            continue
        live = capabilities.classify_liveness(cap, now=now)
        if live == "observing":
            # unblock(): a report has no delivery outcome; its gate is never chased with work.
            continue
        gate = capabilities.gate_readiness(cap, now=now)
        if gate.get("ready"):
            continue
        verdict = capabilities.unblock(cap, now=now)
        debt = capabilities.evidence_debt(cap)
        requires = list(capabilities.gate_policy(cap).get("requires") or [])
        flags: list[str] = []
        if verdict.get("feed"):
            bucket = "feedable"
        elif live != "deliberately_gated":
            # Short of its threshold, but unblock() reads its liveness first (e.g. range-lane-rollout
            # `matched_not_invoked` when its own population had nothing drainable): named by it.
            bucket = live
        elif debt.get("blocked_by"):
            bucket = "held_by_failures"
        elif not gate.get("encoded"):
            bucket = "unencoded"
        elif requires:
            bucket = "unacquirable"
        elif any(r.get("met") is False for r in (gate.get("counted") or {}).values()):
            # A countable `requires` short of its count or measured unmet (role-triage's
            # role_disagreement): routed work cannot move it, and its blocker line says why.
            bucket = "awaiting_count"
        elif gate.get("unevaluated"):
            bucket = "unevaluated"
        elif capabilities._has_default_off_switch(cap):
            bucket = "held_by_switch"
            try:
                import switch_review  # local: switch_review imports capabilities

                flags = sorted(
                    f
                    for f, c in switch_review.SWITCH_CAPABILITY.items()
                    if c == cap.get("capability_id", cap_id)
                )
            except Exception:  # noqa: BLE001 - an unreadable table reports "no mapped flag"
                flags = []
        else:
            bucket = "other"
        rows.append(
            {
                "capability_id": cap_id,
                "bucket": bucket,
                "remaining": int(debt.get("remaining") or 0),
                "blocker": verdict.get("blocker"),
                "requires": requires,
                "switch_flags": flags,
            }
        )
    return rows


def feedable(ledger: dict[str, Any] | None = None, *, now: int | None = None) -> list[dict]:
    """Capabilities `unblock()` says are worth feeding, richest debt first.

    The ordering is by REMAINING evidence debt ascending: a capability three reuses from its gate is
    cheaper to finish than one ten away, and finishing gates is the point. Ties break on capability
    id so the same input always produces the same plan (a replayable lane, not a lottery).
    """
    # The loader returns the capability MAPPING directly; tests inject a {"capabilities": {...}}
    # wrapper. Accept both rather than making callers know which. `load_declared`, not the writing
    # `load()`: `plan()` promises "reads the ledger, writes nothing", and a bare `load()` seeds,
    # reconciles and expires rows and writes them into the shared ledger. `capabilities.REG` is
    # named so the path is read when this runs, not when `load` was defined.
    source = ledger if ledger is not None else capabilities.load_declared(capabilities.REG)
    caps = source.get("capabilities", source) if isinstance(source, dict) else {}
    rows = []
    for cap_id, cap in caps.items():
        verdict = capabilities.unblock(cap, now=now)
        if not verdict.get("feed"):
            continue
        debt = capabilities.evidence_debt(cap)
        rows.append(
            {
                "capability_id": cap_id,
                "remaining": int(debt.get("remaining") or 0),
                "blocker": verdict.get("blocker"),
                "action": verdict.get("action"),
                "matcher": cap.get("matcher") or {},
            }
        )
    return sorted(rows, key=lambda row: (row["remaining"], row["capability_id"]))


def plan(
    candidates: list[dict] | None = None,
    *,
    ledger: dict | None = None,
    now: int | None = None,
    env: dict | None = None,
    candidates_source: str = "caller",
) -> dict:
    """What this cycle WOULD route, bounded. Pure: reads the ledger, writes nothing.

    `candidates` are work items the caller already has (the same dicts the tick passes around, with
    at least `target` and `task_type`). The lane never invents an item; if the caller has nothing,
    the plan is empty even when a capability is starving -- "no work exists" and "the capability is
    unfeedable" are different states and both are reported.
    """
    candidates_read = candidates is not None
    candidates = list(candidates or [])
    rows = feedable(ledger, now=now)
    short = short_of_threshold(ledger, now=now)
    assignments: list[dict] = []
    for row in rows[:MAX_FEEDS_PER_CYCLE]:
        consumer = CONSUMERS.get(row["capability_id"])
        matched = [
            item
            for item in candidates
            if capabilities._matches_trigger(
                {"matcher": row["matcher"]},
                {
                    "repository": str(item.get("target") or "").rsplit("#", 1)[0],
                    "task_type": item.get("task_type"),
                    "lane": item.get("lane"),
                },
            )[0]
        ]
        if consumer is not None and matched:
            # Only what the consumer can execute is nominated: a target it would refuse would be
            # routed every cycle and never acted on.
            matched = consumer["accepts"](matched)
        take = min(row["remaining"] or MAX_ITEMS_PER_CAPABILITY, MAX_ITEMS_PER_CAPABILITY)
        assignments.append(
            {
                "capability_id": row["capability_id"],
                "remaining": row["remaining"],
                "items": [item.get("target") for item in matched[:take]],
                "matching_candidates": len(matched),
                "reason": row["blocker"],
                "consumer": consumer["consumer"] if consumer else None,
            }
        )
    fed = sum(1 for a in assignments if a["items"])
    buckets: dict[str, list[str]] = {}
    for row in short:
        buckets.setdefault(row["bucket"], []).append(row["capability_id"])
    held = len(short) - len(buckets.get("feedable", []))
    if not rows:
        state = "nothing_to_feed"
    elif not candidates_read:
        state = "candidates_unread"
    elif not candidates:
        state = "no_candidates"
    elif not fed:
        state = "no_matching_work"
    else:
        state = "planned"
    return {
        "schema": "orchestrator.evidence-acquisition-plan",
        "version": 1,
        "generated_at": int(time.time()) if now is None else int(now),
        "live": live_enabled(env),
        "state": state,
        # Both quantities in one place: how many capabilities are starving, and how many this cycle
        # can actually help. `feedable 0` is the answer to "why did nothing happen".
        # Blocking and drainable in one line: `short` capabilities are below their threshold, `held`
        # of them cannot be fed this cycle, `feedable` can. `candidates unread` is not `candidates 0`.
        "summary": (
            f"short {len(short)} / held {held} / feedable {len(rows)} / capped "
            f"{MAX_FEEDS_PER_CYCLE} / candidates "
            f"{len(candidates) if candidates_read else 'unread'} / fed {fed}"
        ),
        "feedable_count": len(rows),
        "short_count": len(short),
        "held_count": held,
        "candidates_count": len(candidates) if candidates_read else None,
        "candidates_source": (
            candidates_source if candidates_read or candidates_source != "caller" else "unread"
        ),
        "short_of_threshold": short,
        "buckets": buckets,
        "unacquirable": buckets.get("unacquirable", []),
        "routed_max_age_s": ROUTED_MAX_AGE_S,
        "cap_per_cycle": MAX_FEEDS_PER_CYCLE,
        "max_items_per_capability": MAX_ITEMS_PER_CAPABILITY,
        "assignments": assignments,
        "deferred": [row["capability_id"] for row in rows[MAX_FEEDS_PER_CYCLE:]],
    }


def run(
    candidates: list[dict] | None = None,
    *,
    ledger: dict | None = None,
    now: int | None = None,
    env: dict | None = None,
    write: Path | None = None,
    candidates_source: str = "caller",
) -> dict:
    """Compute the plan, record a heartbeat, and route only when the switch is on."""
    result = plan(candidates, ledger=ledger, now=now, env=env, candidates_source=candidates_source)
    try:
        # Every `run()` is a completed lane execution; the firing monitor reads `last_invocation`,
        # not `last_match`. Crediting `match` when `assignments` is empty (`nothing_to_feed`) left
        # the cadence step running daily while the ledger looked silent (#1923).
        capabilities.production_heartbeat(
            "evidence-acquisition",
            "invocation",
            ref=result["state"],
            metadata={
                "feedable": result["feedable_count"],
                "short": result["short_count"],
                "live": result["live"],
            },
        )
    except Exception:
        # A heartbeat must never prevent the lane from reporting; the plan is the product.
        pass
    result["routed"] = []
    # Planned with items but no consumer: named, never routed (nothing would read it).
    result["unconsumed"] = [
        a["capability_id"] for a in result["assignments"] if a["items"] and not a.get("consumer")
    ]
    if result["live"] and result["state"] == "planned":
        # Live routing is the ONLY branch that acts, and the kill switch (=0) closes it. Routing
        # itself is delegated: this lane nominates, the capability's consumer (CONSUMERS) dispatches
        # under its own guards, so there is exactly one dispatch path in the system.
        result["routed"] = [a for a in result["assignments"] if a["items"] and a.get("consumer")]
    result["summary"] += f" / routed {sum(len(a['items']) for a in result['routed'])}"
    if write:
        write.parent.mkdir(parents=True, exist_ok=True)
        write.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return result


def render_tick_line(plan_path: Path) -> str:
    """The tick's one-line EVIDENCE-ACQ summary of a plan that `run(write=...)` wrote.

    orchestrate.sh used to print this line from a here-document fed to `python3 -`. Homebrew bash
    5.3 writes a small here-document into a pipe before the reading command starts, so the writer
    is the reader's own process. If the kernel gives that pipe less room than the document, the
    write blocks forever, and that is how the 2026-09-26 tick hung for 141 hours. The text here is
    identical to what the here-document printed. One addition: a plan that is valid JSON but not an
    object used to end in a traceback, and now gets the same "unreadable" line as any other bad plan.
    """
    try:
        with open(plan_path, encoding="utf-8") as fh:
            plan_obj = json.load(fh)
    except Exception as exc:  # noqa: BLE001 - the line names every failure and must never raise
        return f"  EVIDENCE-ACQ: plan unreadable ({exc})"
    if not isinstance(plan_obj, dict):
        return f"  EVIDENCE-ACQ: plan unreadable (not a JSON object: {type(plan_obj).__name__})"
    live = " [LIVE]" if plan_obj.get("live") else " [shadow]"
    line = f"  EVIDENCE-ACQ: {plan_obj.get('state')} — {plan_obj.get('summary')}{live}"
    # Name every held capability with what would clear it, so `feedable 0` is never a bare number.
    named = []
    for row in plan_obj.get("short_of_threshold") or []:
        if not isinstance(row, dict) or row.get("bucket") == "feedable":
            continue
        why = row.get("bucket")
        if why == "held_by_switch":
            why = "switch " + (", ".join(row.get("switch_flags") or []) or "with no mapped flag")
        named.append(f"{row.get('capability_id')} ({why})")
    if named:
        line += " | held: " + "; ".join(named)
    return line


def routed_for(
    plan_path: Path | None, capability_id: str, *, now: int | None = None
) -> dict[str, Any]:
    """What a consumer should act on: the targets this lane routed to `capability_id`.

    Read by the consumer, never by this lane. Returns the targets plus WHY there are none, so the
    consumer's report can tell "no plan", "stale plan", "shadow" and "routed nothing here" apart.
    A plan older than ROUTED_MAX_AGE_S is refused: it was not today's population.
    """
    out: dict[str, Any] = {"plan": str(plan_path) if plan_path else None, "targets": []}
    if plan_path is None:
        out["status"] = "no_plan_path"
        return out
    try:
        plan_obj = json.loads(Path(plan_path).read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - the consumer reports it, never raises
        out["status"] = f"plan_unreadable: {type(exc).__name__}"
        return out
    if not isinstance(plan_obj, dict):
        out["status"] = "plan_unreadable: not a JSON object"
        return out
    current = int(time.time()) if now is None else int(now)
    age = current - int(plan_obj.get("generated_at") or 0)
    out["plan_state"] = plan_obj.get("state")
    out["plan_age_s"] = age
    if age > ROUTED_MAX_AGE_S or age < 0:
        out["status"] = "plan_stale"
        return out
    if not plan_obj.get("live"):
        out["status"] = "plan_shadow"
        return out
    targets = [
        str(t)
        for a in plan_obj.get("routed") or []
        if isinstance(a, dict) and a.get("capability_id") == capability_id
        for t in a.get("items") or []
    ]
    out["targets"] = targets
    out["status"] = "routed" if targets else "nothing_routed_here"
    return out


def load_tick_candidates(*, gh_defer_reason: str | None = None) -> tuple[list[dict] | None, str]:
    """The tick's work items: the range lane's own population, read through ITS readers.

    Two sources, as `range_lane_rollout.build_rollout` draws them (#1595): the backlog
    (`_load_backlog_payload`, cached when fresh, live when stale) and opener-core's startable range
    records (`load_opener_payload` + `_opener_population`). The consumer still applies its own
    double-dispatch and open-issue checks before it dispatches anything. Returns (None, reason) when
    NEITHER source could be read, never an empty list for it: unread and empty differ.
    """
    import range_lane_rollout  # local: range_lane_rollout imports this module's constants

    items: list[dict] = []
    notes: list[str] = []
    readable = False
    payload = range_lane_rollout._load_backlog_payload(cached=True, gh_defer_reason=gh_defer_reason)
    if not isinstance(payload, dict):
        notes.append("backlog unread: payload is not an object")
    elif payload.get("stale"):
        notes.append("backlog unread: " + range_lane_rollout._stale_backlog_reason(payload))
    elif str(payload.get("source") or "").startswith("cached-"):
        notes.append(f"backlog unread: {payload.get('source')}")
    else:
        readable = True
        items.extend(range_lane_rollout._backlog_items(payload))
        notes.append(f"backlog {payload.get('source') or 'cached'}")
    opener = range_lane_rollout.load_opener_payload()
    if opener.get("readable"):
        readable = True
        found, _owned, _population = range_lane_rollout._opener_population(
            opener, set(range_lane_rollout.RANGE_TASK_TYPES), time.time()
        )
        seen = {item.get("target") for item in items}
        fresh = [row for row in found if row["target"] not in seen]
        items.extend(fresh)
        notes.append(f"opener-core {len(fresh)}")
    else:
        notes.append(f"opener-core unread: {opener.get('reason')}")
    source = "; ".join(notes)
    return (items, source) if readable else (None, "unread: " + source)


def _selftest() -> None:
    now = 1_700_000_000

    def cap(**over):
        base = {
            "status": "shadow",
            "liveness": None,
            "evidence_threshold": {"min_independent_durable_reuse": 3},
            "gate_blocks_execution": True,
            "gate_reason": "needs independent durable reuses",
            "gate_criteria": {"min_independent_durable_reuse": 3},
            "causal_evidence": {
                "readiness": {
                    "durable_subjects": ["subject-a"],
                    "terminal_outcomes": 1,
                    "failures": 0,
                    "rework": 0,
                    "latest_evidence_ts": now - 3600,
                    "ready": False,
                }
            },
            "matcher": {"field": "task_type", "operator": "in", "value": ["implement"]},
            "kill_switch": "disable via config",
            "rollback": "revert",
            "outcome_links": [],
            "event_history": [],
        }
        base.update(over)
        return {**capabilities._blank_capability("c"), **base}

    items = [
        {"target": "o/r#1", "task_type": "implement"},
        {"target": "o/r#2", "task_type": "implement"},
        {"target": "o/r#3", "task_type": "review"},
    ]

    # A FAILURE-BLOCKED GATE IS NEVER FED — the completion gate this lane was specified against.
    blocked = cap(
        causal_evidence={
            "readiness": {
                "durable_subjects": ["subject-a"],
                "terminal_outcomes": 1,
                "failures": 1,
                "rework": 0,
                "latest_evidence_ts": now - 3600,
                "ready": False,
            }
        }
    )
    led = {"capabilities": {"blocked": blocked}}
    assert not feedable(led, now=now), "a failure-blocked gate must never be fed"
    assert plan(items, ledger=led, now=now)["state"] == "nothing_to_feed"

    # A DEFAULT-OFF SWITCH IS NEVER FED either (guard added the same day in capabilities.unblock).
    off = cap(kill_switch="restore documented default-off gate")
    assert not feedable(
        {"capabilities": {"off": off}}, now=now
    ), "default-off switch must not be fed"

    # THE CAP HOLDS. Three feedable capabilities, one fed, two deferred — never all at once.
    many = {"capabilities": {f"c{i}": cap() for i in range(3)}}
    rows = feedable(many, now=now)
    assert rows, "feedable fixture must exercise the cap assertions"
    p = plan(items, ledger=many, now=now)
    assert len(p["assignments"]) <= MAX_FEEDS_PER_CYCLE, (
        "MAX_FEEDS_PER_CYCLE must limit assignments",
        p,
    )
    assert len(p["deferred"]) == max(0, len(rows) - MAX_FEEDS_PER_CYCLE), p
    for assignment in p["assignments"]:
        assert len(assignment["items"]) <= MAX_ITEMS_PER_CAPABILITY, assignment
        # Only matching work is nominated: the `review` item must never appear.
        assert "o/r#3" not in assignment["items"], assignment

    # NO WORK AND NO FEEDABLE CAPABILITY ARE DIFFERENT STATES, and both are reported.
    assert plan([], ledger=many, now=now)["state"] in {"no_candidates", "nothing_to_feed"}

    # THE KILL SWITCH: =0 routes nothing, even with a full plan. Unset is ON (2026-12-06).
    shadow = run(items, ledger=many, now=now, env={LIVE_FLAG: "0"})
    assert shadow["live"] is False and shadow["routed"] == [], shadow
    assert live_enabled({}) and live_enabled({LIVE_FLAG: "1"})
    assert not live_enabled({LIVE_FLAG: "0"}) and not live_enabled({LIVE_FLAG: " 0 "})

    # A FEEDABLE CAPABILITY WITH NO CONSUMER IS NAMED, NEVER ROUTED: nothing would read it.
    live_no_consumer = run(items, ledger=many, now=now, env={})
    assert live_no_consumer["routed"] == [], live_no_consumer
    assert live_no_consumer["unconsumed"], live_no_consumer

    # THE DEFAULT LEDGER PATH MUST WORK. Every assertion above injects a ledger, so none of them
    # exercise the real loader -- the first version of this selftest passed while
    # `capabilities.load_ledger()` did not even exist. Exercise it explicitly.
    live_rows = feedable(now=now)
    assert isinstance(live_rows, list), live_rows
    live_plan = plan([], now=now)
    assert live_plan["state"] in {"nothing_to_feed", "no_candidates"}, live_plan
    assert "feedable" in live_plan["summary"], live_plan

    # The summary must carry BOTH quantities, so "nothing happened" is never a bare silence.
    text = plan(items, ledger={"capabilities": {}}, now=now)["summary"]
    assert "feedable 0" in text and "candidates" in text, text

    # THE TICK LINE, rendered from the written plan by this module, never by a here-document.
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        written = Path(td) / "plan.json"
        shadow_plan = run(
            items, ledger={"capabilities": {}}, now=now, env={LIVE_FLAG: "0"}, write=written
        )
        line = render_tick_line(written)
        assert line == (
            f"  EVIDENCE-ACQ: {shadow_plan['state']} — {shadow_plan['summary']} [shadow]"
        ), line
        assert render_tick_line(Path(td) / "absent.json").startswith(
            "  EVIDENCE-ACQ: plan unreadable ([Errno 2]"
        )

    print(
        "evidence_acquisition.py selftest: OK (feed obeys unblock, failure-blocked and "
        "default-off never fed, per-cycle cap + per-capability cap, =0 routes nothing, "
        "no consumer never routed, "
        "distinct empty states, tick line rendered from the written plan)"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    # `tick-line` prints the tick's summary of an existing plan and computes nothing. With no
    # command, the module runs the lane, exactly as it always has.
    ap.add_argument("command", nargs="?", choices=("tick-line",))
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--write", type=Path)
    ap.add_argument("--plan", type=Path, help="tick-line: the plan file the run wrote")
    ap.add_argument(
        "--candidates-from-backlog",
        action="store_true",
        help="read the tick's backlog as candidates (only when a capability is feedable)",
    )
    ap.add_argument("--gh-defer-reason", default=None, help="preflight gh deferral, if any")
    args = ap.parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    if args.command == "tick-line":
        if args.plan is None:
            ap.error("tick-line needs --plan, the file the run wrote with --write")
        print(render_tick_line(args.plan))
        return 0
    candidates: list[dict] | None = None
    source = "unread: --candidates-from-backlog not passed"
    if args.candidates_from_backlog:
        if feedable():
            try:
                candidates, source = load_tick_candidates(gh_defer_reason=args.gh_defer_reason)
            except Exception as exc:  # noqa: BLE001 - an unread backlog is reported, not raised
                candidates, source = None, f"unread: {type(exc).__name__}: {exc}"[:300]
        else:
            source = "unread: nothing feedable, so the backlog cannot change the plan"
    result = run(candidates, write=args.write, candidates_source=source)
    print(
        json.dumps(result, indent=2, sort_keys=True)
        if args.json
        else f"evidence-acquisition: {result['state']} — {result['summary']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
