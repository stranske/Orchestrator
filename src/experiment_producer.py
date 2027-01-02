#!/usr/bin/env python3
"""Bounded comparative intake for the existing research/ABCD lifecycle.

Dedup: research_scheduler owns admission, exp_abcd owns member identity and judging,
synthesis_promotion owns delivery. This rail adds cadence and coverage selection only.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from backlog import LIST_ITEM

COVERAGE_DAYS = 21
DAILY_CAP = 4
WINNER_MERGE_GRACE_DAYS = 7
# A pending verdict whose unknowns never resolve (a 404 winner PR, GitHub unreachable) must not keep
# the producer ON forever: past grace + this bound it resolves to a persisted fail, toward OFF.
UNRESOLVED_UNKNOWN_DAYS = 14
TRIAL_PASS_MERGED = 6
PRODUCER_FOLLOWUP_DAYS = 30
PRODUCER_LOCK_MAX_HOURS = 72
TERMINAL_STATUSES = {"merged", "no_winner", "discarded", "expired", "member_pushed"}
TRIAL_GENERATION = 2
# Opener intake reservation (owner decision 2026-11-11). New issues were started within ~1 h of filing, before
# the hourly feed saw them, so trial 2 launched 0 with 20 no_subject ticks. The opener now offers each issue it
# is about to start; the producer takes one at the design rate (a token bucket at ORCH_EXPERIMENT_RATE_PER_DAY,
# at most DAILY_CAP banked) and the opener holds it for RESERVE_HOLD_SECONDS. A reserved subject skips the
# Bernoulli draw (its token was the draw); pacing and the daily cap still apply. A reservation the tick does not
# launch in time is released by the opener, which then starts the issue normally: the hold always drains.
RESERVED = "experiment:reserved"
RESERVE_HOLD_SECONDS = 3 * 3600


def state_path():
    return (
        Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex/orchestrator"))
        / "experiment-producer.json"
    )


def read_state():
    try:
        return json.loads(state_path().read_text())
    except FileNotFoundError:
        return {}


def save_state(state):
    from fleet_shapes import write_json_atomic

    write_json_atomic(state_path(), state)


@contextmanager
def locked_state():
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def draw(
    now, last_draw_ts, rate_per_day, launched_today, rng, *, pools=None, cells=(), force=False
):
    """Bernoulli approximation to Poisson arrivals, bounded per UTC day.

    Pure when called alone. cadence_draw persists every draw, including pacing skips:
    skipped capacity never accumulates a deferred burst.
    """
    elapsed = max(0, min(86400, now - last_draw_ts))
    p = -math.expm1(-max(0, rate_per_day) * elapsed / 86400)
    debt = sum(c.get("age_days", math.inf) > COVERAGE_DAYS for c in cells)
    drainable = sum(
        c.get("age_days", math.inf) > COVERAGE_DAYS
        and c.get("arm", c.get("pacing", "unknown")) == "ok"
        for c in cells
    )
    blocked = {k: v for k, v in (pools or {}).items() if v != "ok"}
    if blocked:
        reason = "pacing " + ", ".join(f"{k}={v}" for k, v in sorted(blocked.items()))
        print(
            f"skipped: {reason}; coverage debt {debt} cells > 21d, drainable {drainable}",
            file=sys.stderr,
        )
        return {"fire": False, "p": p, "reason": reason}
    if launched_today >= DAILY_CAP:
        return {"fire": False, "p": p, "reason": "daily_cap"}
    if force:  # an opener reservation already spent this launch's token
        return {"fire": True, "p": 1.0, "reason": "reserved"}
    fire = rng.random() < p
    return {"fire": fire, "p": p, "reason": "draw" if fire else "no_draw"}


def cadence_draw(
    now, rate, rng, *, pools=None, cells=(), skip_reason=None, count_skip=True, force=False
):
    with locked_state():
        state = read_state()
        day = time.strftime("%Y%m%d", time.gmtime(now))
        count = state.get("launched_today", 0) if state.get("day") == day else 0
        result = (
            {"fire": False, "p": 0, "reason": skip_reason}
            if skip_reason
            else draw(
                now,
                state.get("last_draw_ts", now - 3600),
                rate,
                count,
                rng,
                pools=pools,
                cells=cells,
                force=force,
            )
        )
        state.update(
            day=day,
            last_draw_ts=now,
            launched_today=count,
            cells_fresh=sum(c.get("age_days", math.inf) <= COVERAGE_DAYS for c in cells),
            cells_total=len(cells),
        )
        if not result["fire"] and count_skip:
            reasons = state.setdefault("skips", {})
            reasons[result["reason"]] = reasons.get(result["reason"], 0) + 1
        save_state(state)
        return result


# ONE definition of a sizable feature, read by the producer's subject choice, its reservation intake and the
# experiments/G1 measure (feature_goals.multi_source_feedback), so the population fed and the population
# counted cannot drift apart.
FORUM_MIN_TASKS = 9
FORUM_LABEL = "experiment:forum"
_TASK_BOX = re.compile(rf"(?m)^\s*{LIST_ITEM} \[[ xX]\]")


def sizable(body, labels=()):
    """A sizable feature: at least FORUM_MIN_TASKS task boxes, or the experiment:forum label."""
    return FORUM_LABEL in (labels or ()) or len(_TASK_BOX.findall(body or "")) >= FORUM_MIN_TASKS


def _small_offer_declined(target):
    """A stable coin for an offer that is not sizable: half are declined so a token is kept for a sizable one.

    2026-11-24 (Orchestrator#720): the opener reservation (#1347) took whatever issue was offered first, so the
    17 reserved subjects since 11-11 were the opener's ordinary 3-8 task issues, while 196 of 583 fleet issues
    filed since 10-20 had >= 9 task boxes. experiments/G1 counts sizable features only and read zero for 36
    days. Same preference choose_subject gives forum subjects (0.5); stable per issue, so a re-offer agrees.
    """
    return hashlib.sha256(str(target).encode()).digest()[0] < 128


def offer_starved_agents(labels, ok_agents, *, conn=None):
    """{agent: n_obs} of the routed starved cells an offered issue's class could fill, or {}.

    The issue's class is backlog.classify's (the feed's own), its candidate arms the route table's
    agents for that class that are ok to field; at least two must be, or no experiment can pair them.
    """
    import backlog
    import range_lane_rollout
    import router

    if labels is None:
        return {}
    task = backlog.classify(list(labels))
    # The opener offers only its own issues, and the tick reserves an opener issue of a range class
    # for the range lane (tick.remote_tick), so research can never launch it: a priority take would
    # only hold the issue for RESERVE_HOLD_SECONDS and spend a token.
    if task in range_lane_rollout.RANGE_TASK_TYPES:
        return {}
    table = {e["agent"] for e in router.ROUTE_TABLE.get(task, {}).get("agents", [])}
    arms = sorted(table & set(ok_agents) - (router.BACKUP_AGENTS - EXPERIMENT_BACKUP_ARMS))
    if len(arms) < 2:
        return {}
    cells = mark_starved([{"task_type": task, "agent": a} for a in arms], conn=conn)
    return {c["agent"]: c["n_obs"] for c in cells if c.get("starved")}


def reservation_offer(
    target, body, *, now=None, rate_per_day=None, cap=None, labels=None, conn=None
):
    """The opener asks before starting an issue: should the producer take it instead?

    Returns {"take": bool, "reason": str, "tokens": float}. A take spends one token and records the
    reservation. Every refusal names why, so the opener's report shows the binding limit.

    DATA HUNGER (2026-12-13): when the opener passes the issue's `labels` and its class has a routed
    cell the learner is starved on that an ok arm can fill, the offer is taken even if small, and may
    borrow one token (the bucket may go to -1). The borrowed token is repaid by the same refill at the
    design rate, so the long-run rate and the daily cap are unchanged: only the order changes.
    """
    import capacity

    now = time.time() if now is None else now
    rate = float(
        os.environ.get("ORCH_EXPERIMENT_RATE_PER_DAY", "2")
        if rate_per_day is None
        else rate_per_day
    )
    hold = trial_launch_hold(now)
    if hold:
        return {"take": False, "reason": "trial_hold", "tokens": 0.0}
    if not (acceptance_criteria(body or "") or named_test_paths(body or "")):
        return {"take": False, "reason": "no_named_test", "tokens": 0.0}
    if cap is None:
        try:
            cap = json.loads(Path(capacity.OUT).read_text())
        except (OSError, ValueError):
            return {"take": False, "reason": "capacity_unreadable", "tokens": 0.0}
    ok = sorted(a for a, s in arm_pacing(cap).items() if s == "ok")
    if len(ok) < 2:
        return {"take": False, "reason": f"pacing ok={len(ok)}", "tokens": 0.0}
    starved = offer_starved_agents(labels, ok, conn=conn)  # a Brain read, kept outside the lock
    with locked_state():
        state = read_state()
        day = time.strftime("%Y%m%d", time.gmtime(now))
        if (state.get("launched_today", 0) if state.get("day") == day else 0) >= DAILY_CAP:
            return {"take": False, "reason": "daily_cap", "tokens": 0.0}
        last = float(state.get("reserve_ts") or now)
        tokens = min(
            float(DAILY_CAP),
            float(state.get("reserve_tokens", 1.0)) + rate * max(0.0, now - last) / 86400,
        )
        reservations = {
            k: v
            for k, v in (state.get("reservations") or {}).items()
            if now - float(v) < RESERVE_HOLD_SECONDS
        }
        if target in reservations:
            return {"take": True, "reason": "already_reserved", "tokens": tokens}
        hungry = starved if tokens >= 0.0 else {}
        take = tokens >= 1.0 or bool(hungry)
        small_declined = take and not hungry and not sizable(body) and _small_offer_declined(target)
        take = take and not small_declined
        if take:
            tokens -= 1.0
            reservations[target] = now
        state.update(reserve_tokens=tokens, reserve_ts=now, reservations=reservations)
        offers = state.setdefault("reserve_offers", {})
        key = "taken" if take else "small_declined" if small_declined else "no_token"
        offers[key] = offers.get(key, 0) + 1
        if take and sizable(body):  # beside reserve_offers, whose keys are the offer outcomes
            state["reserve_sizable_taken"] = state.get("reserve_sizable_taken", 0) + 1
        if take and hungry:
            state["reserve_hunger_taken"] = state.get("reserve_hunger_taken", 0) + 1
        save_state(state)
        return {
            "take": take,
            "reason": "reserved" if take else key,
            "tokens": round(tokens, 3),
            **({"starved_cells": hungry} if take and hungry else {}),
        }


def record_launch(now=None, *, test_source=None, trigger=None, starved_cells=None):
    now = time.time() if now is None else now
    with locked_state():
        state = read_state()
        day = time.strftime("%Y%m%d", time.gmtime(now))
        count = state.get("launched_today", 0) if state.get("day") == day else 0
        state.update(day=day, launched_today=count + 1)
        if trigger:
            triggers = state.setdefault("launch_triggers", {})
            triggers[trigger] = triggers.get(trigger, 0) + 1
        if starved_cells:  # launches that seated an arm on a routed starved cell
            state["starved_launches"] = state.get("starved_launches", 0) + 1
        if test_source == "derived":
            state["derived_tests"] = state.get("derived_tests", 0) + 1
        save_state(state)


def record_skip(reason, *, target=None, now=None, test_class=None):
    """Return whether a skip was recorded; unnamed tests count once per issue/UTC day."""
    now = time.time() if now is None else now
    with locked_state():
        state = read_state()
        if reason == "derive_failed":
            day = time.strftime("%Y%m%d", time.gmtime(now))
            if state.get("derive_failed_day") != day:
                state.update(derive_failed_day=day, derive_failed_issues=[])
            if target and target in state["derive_failed_issues"]:
                return False
            if target:
                state["derive_failed_issues"].append(target)
            state["derive_failed"] = state.get("derive_failed", 0) + 1
            save_state(state)
            return True
        if reason == "no_named_test" and target:
            day = time.strftime("%Y%m%d", time.gmtime(now))
            if state.get("skip_day") != day:
                state.update(skip_day=day, skip_issues=[])
            if target in state["skip_issues"]:
                return False
            state["skip_issues"].append(target)
        skips = state.setdefault("skips", {})
        skips[reason] = skips.get(reason, 0) + 1
        if reason == "no_named_test":
            classes = state.setdefault("no_named_test_classes", {})
            key = test_class or "none"
            classes[key] = classes.get(key, 0) + 1
        save_state(state)
        return True


def hungry_classes(cells):
    """Task classes with a candidate cell the learner is starved on and the router routes."""
    return {c["task_type"] for c in cells if c.get("starved")}


def choose_subject(feed, forum, cells, rng):
    if not feed:
        return None
    hungry = hungry_classes(cells)
    reserved = [i for i in feed if RESERVED in (i.get("labels") or [])]
    if reserved:
        pick = min(
            reserved,
            key=lambda i: (i.get("task_type", "implement") not in hungry, str(i.get("target"))),
        )
        return {"subject": pick, "reason": "reserved"}
    # DATA HUNGER (2026-12-13). Every scored producer cell had 137-466 observations at launch, so its
    # evidence landed where relearn_quality already knew the answer. A subject whose class has a
    # starved, routed cell an ok arm can fill comes first: that is the evidence the learner lacks.
    starving = [i for i in feed if i.get("task_type", "implement") in hungry]
    if starving:
        return {
            "subject": min(starving, key=lambda i: (i.get("created_at", ""), str(i.get("target")))),
            "reason": "data_hunger",
        }
    forum = [i for i in forum if i in feed]
    if forum and rng.random() < 0.5:
        return {"subject": min(forum, key=lambda i: i.get("created_at", "")), "reason": "forum"}
    classes = {i.get("task_type", "implement") for i in feed}
    relevant = [c for c in cells if c["task_type"] in classes]
    stale = [c for c in relevant if c.get("age_days", math.inf) > COVERAGE_DAYS]
    if stale:
        task_type = max(stale, key=lambda c: c.get("age_days", math.inf))["task_type"]
        reason = "coverage"
    else:
        choices = sorted(classes)
        weights = [
            max([c.get("age_days", 1) for c in relevant if c["task_type"] == t] or [1])
            for t in choices
        ]
        task_type = rng.choices(choices, weights=[max(1, min(w, 365)) for w in weights])[0]
        reason = "stratified"
    return {
        "subject": rng.choice([i for i in feed if i.get("task_type", "implement") == task_type]),
        "reason": reason,
    }


def choose_arms(task_type, ranking, cells, rng):
    rows = [c for c in cells if c["task_type"] == task_type]
    agents = {c["agent"] for c in rows}
    order = [a for a in ranking if a in agents]
    if len(agents) < 2:
        return []
    incumbent = (order or sorted(agents))[0]
    # A starved cell's agent is seated as the challenger (fewest observations first), so the
    # experiment's scored evidence lands on that cell; otherwise the stalest head-to-head cell.
    starved = [c for c in rows if c.get("starved") and c["agent"] != incumbent]
    challenger = (
        min(starved, key=lambda c: (c.get("n_obs", 0), c["agent"]))
        if starved
        else max(
            (c for c in rows if c["agent"] != incumbent),
            key=lambda c: c.get("age_days", math.inf),
        )
    )["agent"]
    arms = [
        {"arm_id": f"agent-{a}", "agents": [a], "strategy": "single"}
        for a in (incumbent, challenger)
    ]
    if rng.random() < 0.25:
        arms.append(
            {
                "arm_id": f"brief-{incumbent}",
                "agents": [incumbent],
                "strategy": "single",
                "brief": "Start with a minimal failing named test, then implement the smallest complete fix.",
            }
        )
    return arms


# STRATEGY ARM (owner decision 2026-12-06: "wire the experiment producer to run a paired-agent arm and turn
# ORCH_STRATEGY_EXPERIMENT on"). strategy-experiments had one supervised run (strategy434-20261006: pair 5.33 vs
# single 4.00 over 3+3 arms) and no automatic caller: while ORCH_EXPERIMENT_PRODUCER=1 the tick plans HERE, and
# only research_scheduler's plan read the guard. So the producer itself fields the existing `pair` strategy
# (strategy_experiment.normalize_arm: an implementer, then a reviewer seeded with its delta, whose artifact is
# the pair's one candidate -- exp_abcd.collect/evaluate already score it so) beside its two single arms, on a
# share of implement subjects (all of them since 2026-12-23). The pair reuses the incumbent as implementer and the challenger as
# reviewer, so it compares against single(incumbent) with the implementer held fixed, and adds no third agent
# that would take a neutral judge seat. ORCH_STRATEGY_EXPERIMENT=0 turns it off; unset is ON.
STRATEGY_FLAG = "ORCH_STRATEGY_EXPERIMENT"
STRATEGY_TASK_TYPES = frozenset({"implement"})
# Every suitable subject since 2026-12-23 (owner decision): the undrawn half was never the control, because
# each pair is compared with the single arms of its OWN experiment.
STRATEGY_PAIR_SHARE = 1.0


def strategy_enabled(env=None):
    """The tick's view of the strategy switch: ON unless explicitly "0" (orchestrate.sh exports it =1)."""
    return str((os.environ if env is None else env).get(STRATEGY_FLAG, "1")).strip() != "0"


def _pair_test_lost():
    """True once the pair test has failed (strategy_experiment.pair_test, the rule that retires the row).

    Unreadable is not lost: the failure is printed and the pairs keep running.
    """
    try:
        import strategy_experiment

        return strategy_experiment.pair_test()["verdict"] == "fail"
    except Exception as exc:  # noqa: BLE001 - planning never depends on this read
        print(
            f"experiment_producer: pair test unread ({type(exc).__name__}: {exc}); pairs continue",
            file=sys.stderr,
        )
        return False


def _strategy_share_drawn(target, share=None):
    """A stable coin per subject, so a re-plan of the same issue makes the same choice; no rng is consumed."""
    share = STRATEGY_PAIR_SHARE if share is None else share
    return hashlib.sha256(f"strategy:{target}".encode()).digest()[0] < round(256 * share)


def strategy_pair_arm(task_type, arms, target, *, env=None, share=None):
    """The pair arm to add for this subject, or None. Pure apart from env; never raises.

    Fielded only for an implement subject whose plan already holds two single arms with distinct agents:
    implementer = the first (incumbent), reviewer = the second (challenger)."""
    if not strategy_enabled(env) or task_type not in STRATEGY_TASK_TYPES:
        return None
    singles = [a for a in arms if a.get("strategy") == "single" and len(a.get("agents") or []) == 1]
    if len(singles) < 2 or singles[0]["agents"][0] == singles[1]["agents"][0]:
        return None
    if not _strategy_share_drawn(target, share) or _pair_test_lost():
        return None
    import exp_abcd

    implementer, reviewer = singles[0]["agents"][0], singles[1]["agents"][0]
    arm_id = f"pair-{implementer}-{reviewer}"
    # Owner decision 2026-12-11: the pair REUSES the incumbent single's run. The challenger reviews
    # that artifact, so the pair costs one extra seat (it had needed a second implementer AND a second
    # reviewer seat, and 2 of 2 drawn pairs were dropped as `no_spare`), and the comparison is paired:
    # the same implementation with and without review. The pair's members are the reviewer alone.
    single_members = singles[0].get("members") or [{}]
    impl_member = single_members[0].get("member_id") or exp_abcd.member_identity(
        singles[0]["arm_id"], implementer, 0
    )
    return {
        "arm_id": arm_id,
        "agents": [reviewer],
        "label": f"pair({implementer}+{reviewer})",
        "strategy": "pair",
        "implementer": implementer,
        "reuses_member_id": impl_member,
        "members": [
            {
                "member_id": exp_abcd.member_identity(arm_id, reviewer, 0),
                "role": "review",
                "review_of_member_id": impl_member,
            }
        ],
    }


def strategy_pair_state(task_type, arms, target, *, env=None, share=None):
    """Why this subject did or did not get a pair arm, before the spare-seat check.

    `strategy_pair_arm` returns None for five different reasons, and the producer used to keep only
    `no_spare`, in a job dict nothing persisted: on 2026-12-09 Workflows#5852 drew the pair coin and
    launched with two single arms, and no record said why (found 2026-12-10). One word per subject,
    counted by `record_strategy_pair`, so the funnel drawn -> fielded is a reading, not a guess."""
    if not strategy_enabled(env):
        return "off"
    if task_type not in STRATEGY_TASK_TYPES:
        return "not_implement"
    singles = [a for a in arms if a.get("strategy") == "single" and len(a.get("agents") or []) == 1]
    if len(singles) < 2 or singles[0]["agents"][0] == singles[1]["agents"][0]:
        return "no_distinct_singles"
    if not _strategy_share_drawn(target, share):
        return "not_drawn"
    return "test_lost" if _pair_test_lost() else "drawn"


def seat_need(arms):
    """Concurrent seats per agent that these arms take: one stage at a time, never summed.

    A pair's member is a REVIEW, a second stage: exp_abcd.launch_pending_reviews starts it only after
    the incumbent's run exits, and only once the reviewer's own single arm in the same experiment
    has exited too. So a challenger that implements in its single and later reviews in the pair
    holds one seat at a time. Until 2026-12-13 the producer summed the two stages, so every drawn
    pair needed two challenger seats while a metered agent has one spare (research_scheduler.
    TIER_SPARE): 2 of 2 drawn pairs were dropped as `no_spare` and strategy-experiments read
    `unusable`. The spare check and the pools row both read this one function."""
    launch = Counter(a for arm in arms if arm.get("strategy") != "pair" for a in arm["agents"])
    review = Counter(a for arm in arms if arm.get("strategy") == "pair" for a in arm["agents"])
    return {a: max(launch.get(a, 0), review.get(a, 0)) for a in {*launch, *review}}


STRATEGY_PAIR_STATES = (
    "fielded",
    "no_spare",
    "not_drawn",
    "no_distinct_singles",
    "not_implement",
    "off",
    "test_lost",
)


def record_strategy_pair(state_word):
    """Count one launched subject's pair outcome (one of STRATEGY_PAIR_STATES); never raises."""
    if state_word not in STRATEGY_PAIR_STATES:
        return False
    try:
        with locked_state():
            state = read_state()
            counts = state.setdefault("strategy_pair", {})
            counts[state_word] = counts.get(state_word, 0) + 1
            save_state(state)
        return True
    except Exception:  # noqa: BLE001 - a counter must never undo a launch
        return False


def strategy_arm_ids(meta):
    """The pair arms of a launched experiment and each one's candidate (its reviewer member)."""
    out = {}
    for arm in (meta or {}).get("arms") or []:
        if not isinstance(arm, dict) or arm.get("strategy") != "pair":
            continue
        reviewers = [m for m in arm.get("members") or [] if m.get("role") == "review"]
        if reviewers and reviewers[-1].get("member_id"):
            out[str(arm.get("arm_id"))] = str(reviewers[-1]["member_id"])
    return out


def route_cells(task_types, agents, *, conn=None, now=None):
    """Only head-to-head evaluations refresh coverage; ordinary outcomes do not."""
    import feedback

    close = conn is None
    db = conn or feedback._conn()
    try:
        rows = db.execute(
            "SELECT r.task_type, e.implementation_agent, MAX(e.ts) FROM evaluations_v2 e JOIN runs r ON r.experiment_id=e.experiment_id AND r.agent=e.implementation_agent WHERE e.experiment_id IN (SELECT experiment_id FROM evaluations_v2 GROUP BY experiment_id HAVING COUNT(DISTINCT implementer_arm_id)>=2 AND COUNT(DISTINCT evaluator_id)>=2) GROUP BY r.task_type, e.implementation_agent"
        ).fetchall()
        stamps = {(t, a): ts for t, a, ts in rows}
    finally:
        if close:
            db.close()
    now = time.time() if now is None else now
    return [
        {
            "task_type": t,
            "agent": a,
            "age_days": (now - stamps[(t, a)]) / 86400 if (t, a) in stamps else math.inf,
        }
        for t in task_types
        for a in agents
    ]


def _brain_ro():
    """A read-only connection to the Brain, or None. Read-only so a plan never migrates or creates it."""
    import sqlite3

    import feedback

    try:
        return sqlite3.connect(f"file:{feedback.DB_PATH}?mode=ro", uri=True, timeout=2)
    except Exception:
        return None


def mark_starved(cells, *, conn=None):
    """Set `starved`/`n_obs` on each cell research_scheduler.routed_starved_agents names (in place).

    Unreadable marks nothing, and the producer then chooses exactly as it did before.
    """
    import research_scheduler

    if not cells:
        return cells
    db = conn if conn is not None else _brain_ro()
    if db is None:
        return cells
    try:
        for task in sorted({c["task_type"] for c in cells}):
            starved = research_scheduler.routed_starved_agents(
                task, [c["agent"] for c in cells if c["task_type"] == task], conn=db
            )
            for c in cells:
                if c["task_type"] == task and c["agent"] in starved:
                    c["starved"], c["n_obs"] = True, starved[c["agent"]]
    finally:
        if conn is None:
            db.close()
    return cells


def trial_window_end(state):
    """One deadline for launch admission, trial cohort, and verdict grace periods.

    The persisted start pins the full 21-day window to the second. The shell's date
    is a fallback before that start exists, never an override of an existing trial.
    """
    if state.get("trial_start"):
        return state["trial_start"] + COVERAGE_DAYS * 86400
    end = os.environ.get("ORCH_EXPERIMENT_TRIAL_END", "0")
    if end == "0":
        return math.inf
    return datetime.strptime(end, "%Y%m%d").replace(tzinfo=timezone.utc).timestamp()


def trial_launch_hold(now=None):
    state = read_state()
    end = trial_window_end(state)
    now = time.time() if now is None else now
    verdict = state.get("trial_verdict", "pending")
    if verdict == "fail":
        reason = state.get("trial_reason", "insufficient_merged_winners")
        return f"producer: trial verdict fail ({reason}); launches stopped — owner decision"
    if now >= end and verdict != "pass":
        ended = time.strftime("%Y%m%d", time.gmtime(end))
        resolves = time.strftime(
            "%Y%m%d",
            time.gmtime(end + (WINNER_MERGE_GRACE_DAYS + UNRESOLVED_UNKNOWN_DAYS) * 86400),
        )
        return (
            f"producer: trial window ended {ended}; verdict pending "
            f"(resolves by {resolves}); launches held"
        )
    return None


# Owner decision 2026-11-11 (experiments chip): an experiment arm may run on a seat that is held
# back only by a PROJECTION -- the #668 pacing model's warn/shed, or gemini's local weekly soft
# budget. Both leave real provider headroom (that day: claude 53% of its week used with 41% of the
# week gone, projected "shed" from a 6h burn; gemini 592/280 estimated units with no 429). A REAL
# cutoff still keeps the seat out: an active/manual/unreadable 429 or cooldown marker, failed auth,
# an unresolvable model, or any non-ok state with no projection behind it (fail closed).
PROJECTION_POLICIES = frozenset({"weekly-soft-cap"})
CUTOFF_POLICIES = frozenset({"auth-failed", "model-unresolvable"})
# Backup seats the producer may field as ARMS though routing never auto-selects them (owner
# 2026-11-11). Since the same day muse is no longer a backup (router.BACKUP_AGENTS is empty), so
# this exception is currently a no-op; it stays for any future backup seat that needs arms.
EXPERIMENT_BACKUP_ARMS = frozenset({"muse"})


def _projection_only(row: dict) -> bool:
    if row.get("policy") in CUTOFF_POLICIES:
        return False
    state = row.get("state")
    pacing = row.get("pacing")
    if isinstance(pacing, dict) and pacing.get("state") in {"warn", "shed"}:
        if state == pacing["state"]:
            return True
    return state == "warn" and row.get("policy") in PROJECTION_POLICIES


def arm_pacing(cap: dict) -> dict[str, str]:
    """Per-seat arm eligibility: "ok", or the capacity.experiment_pacing state that keeps it out."""
    import capacity

    raw = capacity.experiment_pacing(cap)
    rows = cap.get("agents") or {}
    out = {}
    for agent, state in raw.items():
        if state == "ok":
            out[agent] = "ok"
            continue
        marker = capacity.shed_marker(agent)
        cut = marker is not None and marker["state"] != "expired" and not marker.get("tier_scope")
        out[agent] = "ok" if not cut and _projection_only(rows.get(agent) or {}) else state
    return out


def build_plan(
    items, cap, *, learned, claimed_targets, excluded_targets, production_reserve, rng, conn=None
):
    import backlog
    import capacity
    import research_scheduler
    import router

    hold = trial_launch_hold()
    if hold:
        print(hold, file=sys.stderr)
        return {
            "planned": [],
            "skipped": [{"reason": hold}],
            "candidates": [],
            "producer_cells": [],
        }

    arm = arm_pacing(cap)
    cap_state = research_scheduler.capacity_state_from_snapshot(cap)
    for agent, row in cap_state.items():
        if arm.get(agent) == "ok":
            row["status"] = "ok"
    spare = research_scheduler.spare_capacity(cap_state)
    skipped = []
    state = read_state()
    failed = (
        set(state.get("derive_failed_issues", []))
        if state.get("derive_failed_day") == time.strftime("%Y%m%d", time.gmtime(time.time()))
        else set()
    )
    eligible = [
        i
        for i in items
        if i.get("target")
        and not i["target"].lower().startswith("stranske/collab-admin#")
        and i["target"] not in claimed_targets | (excluded_targets or set()) | failed
        and i.get("lane", "research") in {"research", "opener"}
        and not backlog.research_ownership_skip_reason(i.get("labels") or [])
    ]
    admitted = []
    for item in eligible:
        body = item.get("body", "")
        if named_test(body) or acceptance_criteria(body):
            admitted.append(item)
        else:
            skipped.append(
                {
                    "target": item["target"],
                    "reason": "no_named_test",
                    "test_class": test_class(body),
                }
            )
    eligible = admitted
    classes = set(router.ROUTE_TABLE)
    cells = route_cells(classes, cap.get("agents", {}), conn=conn)
    cells = [
        c
        for c in cells
        if c["agent"]
        in {
            entry["agent"] for entry in router.ROUTE_TABLE.get(c["task_type"], {}).get("agents", [])
        }
        and c["agent"] not in router.BACKUP_AGENTS - EXPERIMENT_BACKUP_ARMS
    ]
    pacing = capacity.experiment_pacing(cap)
    for c in cells:
        c["pacing"] = pacing.get(c["agent"], "unknown")
        c["arm"] = arm.get(c["agent"], "unknown")
    feed_classes = {i.get("task_type", "implement") for i in eligible}
    reserve = production_reserve or {}

    def spare_after_reserve(agent: str) -> int:
        return spare.get(agent, 0) - reserve.get(agent, 0)

    candidate_cells = [
        c
        for c in cells
        if c["arm"] == "ok"
        and c["task_type"] in feed_classes
        and spare_after_reserve(c["agent"]) >= 1
    ]
    mark_starved(candidate_cells, conn=conn)
    debt = sum(c.get("age_days", math.inf) > COVERAGE_DAYS for c in cells)
    drainable = sum(c.get("age_days", math.inf) > COVERAGE_DAYS for c in candidate_cells)
    blocked = {a: p for a, p in arm.items() if p != "ok"}
    if blocked:
        reason = "pacing " + ", ".join(f"{a}={p}" for a, p in sorted(blocked.items()))
        print(f"{reason}; coverage debt {debt} cells > 21d, drainable {drainable}", file=sys.stderr)
        if not candidate_cells:
            # Name the first break. With no cell in any feed class (no eligible subject, or no
            # route cell for its class) pacing emptied nothing: the skip is no_subject. Reported
            # as pacing it read as a capacity block while the feed was empty (2026-11-11, 6 ticks).
            paced_out = any(c["task_type"] in feed_classes for c in cells)
            return {
                "planned": [],
                "skipped": skipped + [{"reason": reason if paced_out else "no_subject"}],
                "candidates": [],
                "producer_cells": cells,
            }
    viable = {
        c["task_type"]
        for c in candidate_cells
        if len({r["agent"] for r in candidate_cells if r["task_type"] == c["task_type"]}) >= 2
    }
    eligible = [i for i in eligible if i.get("task_type", "implement") in viable]
    forum = [i for i in eligible if sizable(i.get("body", ""), i.get("labels", []))]
    choice = choose_subject(eligible, forum, candidate_cells, rng)
    if not choice:
        return {
            "planned": [],
            "skipped": skipped + [{"reason": "no_subject"}],
            "candidates": [],
            "producer_cells": cells,
        }
    item = choice["subject"]
    task = item.get("task_type", "implement")
    ranks = research_scheduler.learned_posteriors(task, list(cap.get("agents", {})), learned)
    order = sorted(
        ranks,
        key=lambda a: ((learned or {}).get(task, {}).get(a, {}).get("rank", math.inf), -ranks[a]),
    )
    arms = choose_arms(task, order, candidate_cells, rng)
    # Before the pools/reserve check, so the pair's review needs a spare seat too (one stage at a time,
    # seat_need). A pair that does not fit the spare seats is dropped, never allowed to block the singles.
    pair = strategy_pair_arm(task, arms, item["target"])
    pair_state = "fielded" if pair else strategy_pair_state(task, arms, item["target"])
    pair_dropped = None
    if pair:
        if all(
            spare.get(a, 0) - (production_reserve or {}).get(a, 0) >= n
            for a, n in seat_need([*arms, pair]).items()
        ):
            arms.append(pair)
        else:
            # Not a `skipped` row: those are recorded as the SUBJECT's rejection, and it still launches.
            pair_dropped, pair, pair_state = "no_spare", None, "no_spare"
    selected = [a for arm in arms for a in arm["agents"]]
    pools = {}
    for agent in selected:
        state = pacing.get(agent, "unknown")
        pool, pool_state = state.split("=", 1) if "=" in state else (agent, state)
        pools[pool] = "ok" if arm.get(agent) == "ok" else pool_state
    for agent, n in seat_need(arms).items():
        if spare.get(agent, 0) - (production_reserve or {}).get(agent, 0) < n:
            pools[agent] = "production_reserve"
    job = {
        "item": item,
        "target": item["target"],
        "task_type": task,
        "arms": list(dict.fromkeys(selected)),
        "producer_arms": arms,
        "trigger": choice["reason"],
        "starved_cells": {
            c["agent"]: c["n_obs"]
            for c in candidate_cells
            if c["task_type"] == task and c.get("starved") and c["agent"] in selected
        },
        "strategy_arm": pair["arm_id"] if pair else None,
        "strategy_arm_dropped": pair_dropped,
        "strategy_pair": pair_state,
        "pools": pools,
        "projected": {a: pacing[a] for a in dict.fromkeys(selected) if pacing.get(a, "ok") != "ok"},
    }
    return {
        "planned": [job] if len(arms) >= 2 else [],
        "candidates": [],
        "skipped": skipped,
        "producer_cells": cells,
    }


def gh_call(argv):
    """Best-effort GitHub mutation/read. Callers may inject this boundary offline."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)
        if proc.returncode:
            if argv[2:4] == ["-X", "DELETE"] and "HTTP 404" in (proc.stderr or ""):
                return {"stdout": ""}
            return {"error": (proc.stderr or proc.stdout)[-500:]}
        return {"stdout": proc.stdout}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": str(exc)}


def issue_status(target, running, *, gh_fn=None):
    if not target or "#" not in target:
        return {"error": "no subject"}
    repo, number = target.rsplit("#", 1)
    endpoint = f"repos/{repo}/issues/{number}/labels"
    argv = (
        ["gh", "api", "-X", "POST", endpoint, "-f", "labels[]=status:in-progress"]
        if running
        else ["gh", "api", "-X", "DELETE", endpoint + "/status%3Ain-progress"]
    )
    return (gh_fn or gh_call)(argv)


def release_lock(root, target, delivery, *, gh_fn=None, now=None):
    """Release once, retrying only failures. Persist before returning to the caller."""
    if delivery.get("lock_released_ts") is not None:
        return delivery
    delivery["issue_status"] = issue_status(target, False, gh_fn=gh_fn)
    if "error" not in delivery["issue_status"]:
        delivery["lock_released_ts"] = time.time() if now is None else now
    from fleet_shapes import write_json_atomic

    write_json_atomic(Path(root) / "producer-delivery.json", delivery)
    return delivery


class FrozenTestError(ValueError):
    """No comparison may start because its named test could not be frozen."""


class TestEnvironmentError(RuntimeError):
    """No comparison may start because the clone's test environment is not usable."""


UV_PREPARE_TIMEOUT_S = 300


# Paths are repository-relative and shell-token safe. A JS file must name a test.
TEST_PATH = r"(?:tests/[\w./-]+\.py(?:::[\w\[\]-]+)*|(?:\.?[\w-]+/)*[\w-]+\.test\.[cm]?[jt]sx?)"


def named_test_paths(command):
    paths = list(dict.fromkeys(re.findall(TEST_PATH, command or "")))
    try:
        tokens = shlex.split(command or "")
        if len(tokens) > 3 and tokens[0] in {"npm", "pnpm"} and tokens[1] == "--prefix":
            return [(Path(tokens[2]) / path).as_posix() for path in paths]
    except ValueError:
        pass
    return paths


def acceptance_criteria(spec):
    """Require a nonempty, explicitly headed acceptance section, not vague prose."""
    match = re.search(
        r"(?im)^#{1,6} +Acceptance Criteria[^\n]*\n(.*?)(?=^#{1,6} +|\Z)",
        spec,
        re.S | re.M,
    )
    return match.group(1).strip() if match and match.group(1).strip() else None


def test_class(spec):
    if named_test_paths(spec):
        return "file-only"
    if re.search(r"(?is)(?:tests?.{0,60}\bCI\b|\bCI\b.{0,60}tests?)", spec):
        return "ci-only"
    return "none"


def named_test(spec, repo_dir=None):
    """Freeze one explicit command, or derive a command from one concrete test path."""
    from synthesis_promotion import _safe_command

    commands = re.findall(r"`([^`\n]+)`", spec)
    # Also accept shell commands in fenced blocks.
    commands += re.findall(
        r"(?m)^((?:python3? -m pytest|pytest|npm test|pnpm test|node --test) [^\n`]+)$", spec
    )
    for command in commands:
        try:
            tokens = shlex.split(command)
            runner = tokens
            if len(runner) > 3 and runner[0] in {"npm", "pnpm"} and runner[1] == "--prefix":
                runner = [runner[0], *runner[3:]]
            is_test = bool(runner) and (
                runner[0] == "pytest"
                or runner[:3]
                in (
                    ["python3", "-m", "pytest"],
                    ["python", "-m", "pytest"],
                    ["uv", "run", "pytest"],
                )
                or runner[:2] in (["npm", "test"], ["pnpm", "test"], ["node", "--test"])
                or (
                    len(runner) > 2
                    and runner[:2] in (["npm", "run"], ["pnpm", "run"])
                    and runner[2].startswith("test")
                )
            )
            if is_test and _safe_command(tokens) and named_test_paths(command):
                return command.strip()
        except ValueError:
            pass
    paths = named_test_paths(spec)
    if not paths:
        return None
    path = paths[0]
    if path.split("::")[0].endswith(".py"):
        return "pytest " + path
    if repo_dir is None:
        # Planning is read-only; preparation resolves the actual repository runner.
        return f"npm test -- {path}"
    root = Path(repo_dir).resolve()
    test_path = root / path
    if not test_path.resolve().is_relative_to(root):
        return None
    for directory in [test_path.parent, *test_path.parent.parents]:
        if not directory.is_relative_to(root):
            break
        try:
            package = json.loads((directory / "package.json").read_text())
        except (OSError, ValueError):
            continue
        if package.get("scripts", {}).get("test"):
            runner = "pnpm" if package.get("packageManager", "").startswith("pnpm@") else "npm"
            prefix = directory.relative_to(root).as_posix()
            relative_test = test_path.relative_to(directory).as_posix()
            return (
                f"{runner} test -- {path}"
                if prefix == "."
                else f"{runner} --prefix {prefix} test -- {relative_test}"
            )
    try:
        if "node:test" in test_path.read_text():
            return f"node --test {path}"
    except OSError:
        pass
    return None


FALLBACK_PYTHON = "/opt/anaconda3/bin/python3"
_MISSING_MODULE_RE = re.compile(
    r"(?m)^\s*(?:E\s+)?ModuleNotFoundError:\s*No module named ['\"]([^'\"]+)['\"]"
)


def _pytest_runner(canon):
    """Use the consumer's selected local environment, then its uv project, then app Python."""
    for name in (".venv", "venv"):
        python = Path(canon) / name / "bin/python"
        if python.exists():
            return [str(python), "-m", "pytest"]
        if (Path(canon) / name).exists():
            raise ValueError(f"selected consumer interpreter is unavailable: {python}")
    if (Path(canon) / "uv.lock").exists():
        return ["uv", "run", "--project", str(canon), "pytest"]
    return [FALLBACK_PYTHON, "-m", "pytest"]


def _fallback_src_path(runner: list[str], wt: Path) -> Path | None:
    """Return the frozen worktree's src/ when the fallback interpreter is used and it exists."""
    if runner != [FALLBACK_PYTHON, "-m", "pytest"]:
        return None
    wt_real = Path(wt).resolve()
    src_dir = wt_real / "src"
    if not src_dir.is_dir() or src_dir.is_symlink():
        return None
    src_real = src_dir.resolve()
    if not src_real.is_relative_to(wt_real):
        return None
    return src_real


def _is_assertion_failure(elem) -> bool:
    """Return whether a JUnit <failure> element represents an AssertionError."""
    message = elem.get("message") or ""
    text = (elem.text or "").rstrip()
    return message.startswith(("assert ", "AssertionError")) or text.endswith(": AssertionError")


def _is_missing_worktree_submodule(module_name: str, wt: Path | None) -> bool:
    """Return whether module_name is an absent submodule of a package present in wt.

    A missing submodule of an in-worktree package (e.g. 'demo_pkg.exporter' when
    wt/src/demo_pkg exists on the frozen base) means the derived test imported a
    not-yet-implemented module rather than hitting a broken test environment.
    """
    if wt is None:
        return False
    parts = module_name.split(".")
    if len(parts) < 2 or any(not p or p in {".", ".."} or "/" in p or "\\" in p for p in parts):
        return False
    wt_real = Path(wt).resolve()
    roots: list[tuple[Path, bool]] = []
    src_dir = wt_real / "src"
    if src_dir.is_dir() and not src_dir.is_symlink():
        src_real = src_dir.resolve()
        if src_real.is_relative_to(wt_real):
            roots.append((src_real, True))
    roots.append((wt_real, False))
    top = parts[0]
    for base, is_src_root in roots:
        top_dir = base / top
        top_file = base / f"{top}.py"
        has_top_file = (
            top_file.is_file()
            and not top_file.is_symlink()
            and top_file.resolve().is_relative_to(wt_real)
        )
        has_top_dir = (
            top_dir.is_dir()
            and not top_dir.is_symlink()
            and top_dir.resolve().is_relative_to(wt_real)
            and (is_src_root or (top_dir / "__init__.py").is_file())
        )
        if not (has_top_file or has_top_dir):
            continue
        target_dir = base.joinpath(*parts)
        target_file = target_dir.with_suffix(".py")
        if not target_dir.is_dir() and not target_file.is_file():
            return True
    return False


def _missing_module_name(
    cases, output: str, *, returncode: int, wt: Path | None = None
) -> str | None:
    """Return the missing environment module name from a failed RED proof, or None."""
    if returncode == 0:
        return None
    texts: list[str] = []
    for case in cases:
        for tag in ("error", "failure"):
            for elem in case.findall(tag):
                if tag == "failure" and _is_assertion_failure(elem):
                    continue
                message = elem.get("message")
                if message:
                    texts.append(message)
                if elem.text:
                    texts.append(elem.text)
    if not texts and not cases:
        texts.append(output)
    for text in texts:
        for match in _MISSING_MODULE_RE.finditer(text):
            name = match.group(1)
            if _is_missing_worktree_submodule(name, wt):
                continue
            return name
    return None


def _red_environment(agent, root, *, pythonpath: Path | None = None):
    import exp_abcd

    # Never run test code with provider credentials, host HOME, or inherited Git config.
    allowed = {k: v for k, v in os.environ.items() if k in {"PATH", "LANG", "LC_ALL", "TMPDIR"}}
    allowed.update(HOME=str(root), PYTHONDONTWRITEBYTECODE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    if pythonpath is not None:
        allowed["PYTHONPATH"] = str(pythonpath)
    allowed.update(
        GIT_CONFIG_COUNT="1",
        GIT_CONFIG_KEY_0="remote.origin.pushurl",
        GIT_CONFIG_VALUE_0="file:///dev/null/orch-no-push",
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
    )
    return exp_abcd.adapters.agent_subprocess_env(agent, allowed)


def _decode_output(data: str | bytes | None) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return data


def _last_nonempty_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _pytest_extra_args(canon: Path) -> list[str]:
    """Return uv sync flags selecting the pyproject.toml extra or group that provides pytest."""
    pyproject_path = Path(canon) / "pyproject.toml"
    if not pyproject_path.is_file():
        return []
    try:
        data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []

    def _has_pytest(deps: object) -> bool:
        if not isinstance(deps, list):
            return False
        for entry in deps:
            if not isinstance(entry, str):
                continue
            match = re.match(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)", entry)
            if match and re.sub(r"[-_.]+", "-", match.group(1)).lower() == "pytest":
                return True
        return False

    extras = data.get("project", {}).get("optional-dependencies", {})
    if isinstance(extras, dict):
        matched = [name for name, deps in extras.items() if _has_pytest(deps)]
        if matched:
            for preferred in ("test", "tests", "dev"):
                if preferred in matched:
                    return ["--extra", preferred]
            return ["--extra", matched[0]]

    groups = data.get("dependency-groups", {})
    if isinstance(groups, dict):
        matched_groups = [name for name, deps in groups.items() if _has_pytest(deps)]
        if matched_groups:
            for preferred in ("test", "tests", "dev"):
                if preferred in matched_groups:
                    return ["--group", preferred]
            return ["--group", matched_groups[0]]

    return []


def _venv_has_pytest(canon: Path) -> bool:
    python = Path(canon) / ".venv" / "bin" / "python"
    if not python.exists():
        return False
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"PYTHONPATH", "PYTHONUSERBASE", "VIRTUAL_ENV"}
    }
    try:
        proc = subprocess.run(
            [str(python), "-c", "import pytest"],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


def _find_uv() -> str:
    search_dirs = (
        "/opt/homebrew/bin",
        str(Path.home() / ".local/bin"),
        str(Path.home() / ".cargo/bin"),
        "/opt/anaconda3/bin",
    )
    return shutil.which("uv") or shutil.which("uv", path=os.pathsep.join(search_dirs)) or "uv"


def _prepare_uv_test_env(repo: str, canon: Path) -> bool:
    """Prepare a uv-locked clone outside the sandbox when .venv is missing or cannot import pytest."""
    canon_path = Path(canon)
    if not (canon_path / "uv.lock").is_file():
        return False
    if _venv_has_pytest(canon_path):
        return False
    if not _pytest_extra_args(canon_path):
        return False
    cmd = [
        _find_uv(),
        "sync",
        "--frozen",
        "--project",
        str(canon_path),
        *_pytest_extra_args(canon_path),
    ]
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            timeout=UV_PREPARE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        output = "\n".join(
            part for part in (_decode_output(exc.stdout), _decode_output(exc.stderr)) if part
        )
        last_line = _last_nonempty_line(output) or f"timed out after {UV_PREPARE_TIMEOUT_S}s"
        raise TestEnvironmentError(
            f"test environment preparation failed for {repo}: {last_line}"
        ) from exc
    except OSError as exc:
        raise TestEnvironmentError(
            f"test environment preparation failed for {repo}: {exc}"
        ) from exc
    if proc.returncode != 0:
        output = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
        last_line = _last_nonempty_line(output) or f"exit {proc.returncode}"
        raise TestEnvironmentError(f"test environment preparation failed for {repo}: {last_line}")
    if not _venv_has_pytest(canon_path):
        raise TestEnvironmentError(
            f"test environment preparation failed for {repo}: pytest still not importable after uv sync"
        )
    return True


def _red_sandbox(argv, wt, canon, root):
    import exp_abcd

    # _wrapped is an agent/auth launcher, not a sandbox for arbitrary Python. Tests
    # need their own boundary even when the worker CLI supplies its own sandbox.
    sandbox = exp_abcd.adapters.SANDBOX_EXEC
    if not Path(sandbox).is_file():
        raise ValueError("derived RED proof requires sandbox-exec")
    quote = exp_abcd.adapters._seatbelt_quote
    home = Path.home().resolve()
    wt_real = Path(wt).resolve()
    canon_real = Path(canon).resolve()
    profile = "(version 1)(allow default)(deny network*)(deny file-write*)"
    profile += f"(deny file-read* (subpath {quote(str(home))}))"

    # Homebrew interpreters call realpath() on their venv path at startup, which stats each parent
    # directory under HOME. Allow metadata only (no file contents, no directory listings) for exact
    # literal ancestor paths of the worktree and clone under HOME.
    def _under_home(path: Path) -> bool:
        try:
            path.resolve().relative_to(home)
        except ValueError:
            return False
        return True

    metadata_paths: list[str] = []
    seen_metadata: set[str] = set()
    for target in (wt_real, canon_real):
        for parent in target.parents:
            resolved = parent.resolve()
            if resolved in {wt_real, canon_real} or not _under_home(parent):
                continue
            key = str(resolved)
            if key in seen_metadata:
                continue
            seen_metadata.add(key)
            metadata_paths.append(key)
    for path in sorted(metadata_paths):
        profile += f"(allow file-read-metadata (literal {quote(path)}))"
    for path in {str(wt_real), str(canon_real), sys.prefix}:
        profile += f"(allow file-read* (subpath {quote(path)}))"
    # A consumer's .venv often links to a uv interpreter under HOME (denied above). Allow each link on the
    # way, the interpreter and Python's own files in the lib folder beside it (python3*, libpython3*), read-only,
    # or sandbox-exec cannot start the runner. Never a whole folder around them: for a program in ~/.local/bin
    # that would open all of ~/.local or ~/.local/lib.
    program = Path(argv[0])
    if program.is_absolute():
        hop = program
        for _ in range(8):
            for link in (hop, *hop.parents):
                if link.is_symlink():
                    profile += f"(allow file-read* (literal {quote(str(link))}))"
            if not hop.is_symlink():
                break
            hop = hop.parent / os.readlink(hop)
        real = program.resolve()
        if real.parent.name == "bin":
            prefix = real.parent.parent
            for path in (real, real.parent, prefix):
                profile += f"(allow file-read* (literal {quote(str(path))}))"
            for path in sorted((prefix / "lib").glob("*python3*")):
                if path.name.startswith(("python3", "libpython3")) and not path.is_symlink():
                    profile += f"(allow file-read* (subpath {quote(str(path))}))"
    for path in {str(wt_real), str(Path(root).resolve()), "/private/tmp"}:
        profile += f"(allow file-read* file-write* (subpath {quote(path)}))"
    profile += f"(allow file-read* file-write* (literal {quote('/dev/null')}))"
    return [sandbox, "-p", profile, *argv]


def freeze_test(repo, spec, exp_id, agent, base_sha, *, root, derive_fn=None):
    """A test-spec worker is a prerequisite, never a comparison arm.

    Only a clean, test-only commit with an observed pytest assertion failure may
    seed comparisons. Dependency/collection errors are not a failing named test.
    """
    import exp_abcd
    import provision

    canon = provision.ensure_canonical(repo)
    command = named_test(spec, canon)
    if command:
        source = (
            "explicit"
            if re.search(r"(?:pytest|npm test|pnpm test|node --test)\s", spec)
            else "file-only"
        )
        return {"named_test": command, "test_source": source}
    if not acceptance_criteria(spec):
        raise ValueError("no_named_test: no acceptance criteria for derivation")
    _prepare_uv_test_env(repo, canon)
    wt = exp_abcd.exp_worktree(repo, exp_id, agent, "test-spec")
    branch = exp_abcd.exp_branch(exp_id, agent, "test-spec")
    provision._run(["git", "-C", str(canon), "worktree", "add", "-b", branch, str(wt), base_sha])
    try:
        prompt = (
            "Write and commit ONLY a failing regression test from the Acceptance Criteria below. "
            "Do not implement the fix, push, open a PR, or request computer-wide approvals. "
            "Use a concrete tests/test_*.py path. It must collect and fail by assertion on this base. "
            "Write exactly pytest <test-file> to test-command.txt (leave that file untracked). "
            "Commit only the test file.\n\n" + spec
        )
        if derive_fn:
            derive_fn(agent, prompt, wt)
        else:
            # Use the same commit-enabled sandbox and no-push environment as experiment members.
            exp_abcd.adapters.refuse_broad_workspace(agent, wt)
            argv = exp_abcd.adapters.build_command(
                agent,
                prompt,
                exp_abcd.AGENT_MODE.get(agent, "full"),
                cwd=wt,
                commits_in_worktree=True,
            )
            with (Path(root) / "test-spec.log").open("w") as log:
                proc = subprocess.Popen(
                    ["bash", "-lc", exp_abcd._wrapped(agent, argv)],
                    cwd=wt,
                    env=exp_abcd.adapters.agent_subprocess_env(
                        agent, exp_abcd.member_environment()
                    ),
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    start_new_session=True,
                )
                try:
                    rc = proc.wait(timeout=600)
                except subprocess.TimeoutExpired as exc:
                    os.killpg(proc.pid, signal.SIGTERM)
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        os.killpg(proc.pid, signal.SIGKILL)
                        proc.wait()
                    raise ValueError(
                        "test derivation agent timed out; process group stopped"
                    ) from exc
                finally:
                    exp_abcd.adapters.record_ledger(agent, count=1, cost_usd=0.0)
                if rc:
                    raise ValueError("test derivation agent failed")

        def git(*args):
            import worktree_git

            result = worktree_git.run(wt, list(args))
            if result.returncode:
                raise ValueError("cannot inspect test-spec worktree: " + result.stderr[-500:])
            return result.stdout.strip()

        raw_command = (wt / "test-command.txt").read_text().strip()
        command = named_test(f"`{raw_command}`", wt)
        if command != raw_command:
            raise ValueError("derivation did not supply one named test command")
        paths = named_test_paths(command)
        if len(paths) != 1 or not paths[0].startswith("tests/") or not paths[0].endswith(".py"):
            raise ValueError("derivation requires one Python test file")
        path = paths[0]
        if command != f"pytest {path}":
            raise ValueError("derived command must be pytest followed by the one test file")
        if ".." in Path(path).parts or (wt / path).is_symlink():
            raise ValueError("derived test path escapes worktree")
        commit = git("rev-parse", "HEAD")
        changed = git("diff", "--name-only", base_sha, commit).splitlines()
        if changed != [path] or git("rev-parse", "HEAD^") != base_sha:
            raise ValueError("derivation must commit only the named test on the frozen base")
        (wt / "test-command.txt").unlink()
        if git("status", "--porcelain"):
            raise ValueError("test derivation left uncommitted changes")
        report = Path(root) / "test-spec-red.xml"
        report.unlink(missing_ok=True)
        runner = _pytest_runner(canon)
        fallback_src = _fallback_src_path(runner, wt)
        red = subprocess.run(
            _red_sandbox(
                [*runner, path, "-q", "-p", "no:cacheprovider", f"--junitxml={report}"],
                wt,
                canon,
                root,
            ),
            cwd=wt,
            env=_red_environment(agent, root, pythonpath=fallback_src),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        output = red.stdout + red.stderr
        (Path(root) / "test-spec-red.log").write_text(output)
        if not report.is_file():
            if "ImportError while loading conftest" in output:
                missing = _missing_module_name((), output, returncode=red.returncode, wt=wt)
                if missing and missing != "pytest":
                    raise TestEnvironmentError(
                        f"test environment failure for {repo}: missing module {missing!r}"
                    )
            tail = "\n".join(output.splitlines()[-20:]) or "(no output)"
            raise ValueError(f"test runner crashed (exit {red.returncode}): {tail}")
        import xml.etree.ElementTree as ET

        cases = list(ET.parse(report).getroot().iter("testcase"))
        missing = _missing_module_name(cases, output, returncode=red.returncode, wt=wt)
        if missing:
            raise TestEnvironmentError(
                f"test environment failure for {repo}: missing module {missing!r}"
            )
        if (
            red.returncode != 1
            or not cases
            or not any(
                "AssertionError" in (f.text or "") or f.get("message", "").startswith("assert ")
                for c in cases
                for f in c.findall("failure")
            )
            or any(c.find("error") is not None for c in cases)
        ):
            raise ValueError("derived named test did not collect and fail by assertion")
        if git("status", "--porcelain") or git("rev-parse", "HEAD") != commit:
            raise ValueError("derived test run mutated the seed")
        receipt = {
            "named_test": command,
            "test_source": "derived",
            "test_commit": commit,
            "test_runner": runner,
            "test_sha256": {path: hashlib.sha256((wt / path).read_bytes()).hexdigest()},
        }
        if fallback_src is not None:
            receipt["test_pythonpath"] = ["src"]
        (Path(root) / "test-spec.json").write_text(json.dumps(receipt, indent=2))
        # The disposable branch can go; comparison arms need this commit to remain reachable.
        git("update-ref", f"refs/experiment-tests/{exp_id}/{agent}", commit)
        return receipt
    finally:
        # Both commands are attempted even when derivation, validation, or RED times out.
        removed = provision._run(
            ["git", "-C", str(canon), "worktree", "remove", "--force", str(wt)], check=False
        )
        deleted = provision._run(["git", "-C", str(canon), "branch", "-D", branch], check=False)
        if removed.returncode or deleted.returncode:
            raise ValueError("test-spec cleanup failed: " + removed.stderr + deleted.stderr)


def producer_summary(exp_dir=None, *, gh_fn=None):
    import exp_abcd

    metrics = dict(
        launched=0,
        post_window_launches=0,
        evaluated=0,
        winner_prs=0,
        winner_merged=0,
        cells_fresh=0,
        cells_total=0,
    )
    errors = []
    try:
        trial_state = read_state()
    except (ValueError, OSError):
        trial_state = {}
    start = trial_state.get("trial_start", 0)
    end = trial_window_end(trial_state)
    unreadable_meta = 0
    for path in Path(exp_dir or exp_abcd.EXP_DIR).glob("*/meta.json"):
        # Only a meta that READS as a producer experiment can make the verdict unknown; a corrupt
        # legacy meta.json is counted for the report and never holds the trial pending.
        try:
            meta = json.loads(path.read_text())
        except (ValueError, OSError):
            unreadable_meta += 1
            continue
        if not isinstance(meta, dict) or meta.get("producer") != "experiment_producer":
            continue
        try:
            if meta.get("launched_ts", 0) > end:
                metrics["post_window_launches"] += 1
            if not start <= meta.get("launched_ts", 0) <= end:
                continue
            metrics["launched"] += 1
            root = path.parent
            decision = root / "producer-delivery.json"
            if not decision.exists():
                continue
            delivery = json.loads(decision.read_text())
            metrics["evaluated"] += int(delivery.get("scored_arms", 0) >= 2)
            if delivery.get("pr_url"):
                metrics["winner_prs"] += 1
                answer = (gh_fn or gh_call)(
                    ["gh", "api", f"repos/{meta['repo']}/pulls/{delivery['pr_number']}"]
                )
                if "error" in answer:
                    errors.append("merge_state_unknown")
                else:
                    merge_state = json.loads(answer["stdout"])
                    if "merged_at" not in merge_state or merge_state.get("merge_state_unknown"):
                        errors.append("merge_state_unknown")
                        continue
                    merged = merge_state["merged_at"]
                    if merged:
                        metrics["winner_merged"] += int(
                            datetime.fromisoformat(merged.replace("Z", "+00:00")).timestamp()
                            <= end + WINNER_MERGE_GRACE_DAYS * 86400
                        )
        except (ValueError, OSError, KeyError):
            errors.append("unreadable_experiment")
    try:
        state = read_state()
        metrics.update(
            cells_fresh=state.get("cells_fresh", 0),
            cells_total=state.get("cells_total", 0),
            skips=state.get("skips", {}),
            no_named_test_classes=state.get("no_named_test_classes", {}),
            derived_tests=state.get("derived_tests", 0),
            derive_failed=state.get("derive_failed", 0),
        )
    except (ValueError, OSError):
        metrics["skips"] = {"unreadable_state": 1}
    metrics["unknowns"] = sorted(errors)
    metrics["unreadable_meta"] = unreadable_meta
    return metrics


def trial_defaults(now=None, *, active=False):
    """Start only on an active producer tick; shadow/default queries are read-only."""
    now = time.time() if now is None else now
    with locked_state():
        state = read_state()
        current_generation = state.get("trial_generation", 1)

        # Check if we need to bump the generation
        if current_generation < TRIAL_GENERATION and active:
            # Archive old trial fields
            previous_trials = state.setdefault("previous_trials", [])
            old_trial = {
                "trial_generation": current_generation,
                "trial_start": state.get("trial_start"),
                "trial_end": state.get("trial_end"),
                "trial_verdict": state.get("trial_verdict"),
                "trial_metrics": state.get("trial_metrics"),
                "trial_unknown": state.get("trial_unknown"),
                "trial_reason": state.get("trial_reason"),
                "pending_since": state.get("pending_since"),
                "resolves_on": state.get("resolves_on"),
                "last_verdict_check": state.get("last_verdict_check"),
                "launched_today": state.get("launched_today"),
                "day": state.get("day"),
                "last_draw_ts": state.get("last_draw_ts"),
                "cells_fresh": state.get("cells_fresh"),
                "cells_total": state.get("cells_total"),
                "skips": state.get("skips"),
            }
            # Remove None values to avoid cluttering the archive
            old_trial = {k: v for k, v in old_trial.items() if v is not None}
            # Archive only a trial that existed: the generation tag alone is not a prior trial.
            if set(old_trial) - {"trial_generation"}:
                previous_trials.append(old_trial)
            elif not previous_trials:
                state.pop("previous_trials", None)

            # Start fresh trial with same parameters
            state.update(
                trial_generation=TRIAL_GENERATION,
                trial_start=now,
                trial_end=time.strftime("%Y%m%d", time.gmtime(now + COVERAGE_DAYS * 86400)),
            )
            # Clear verdict to default ON by removing it
            state.pop("trial_verdict", None)
            # Clear state fields that should reset
            state.pop("trial_metrics", None)
            state.pop("trial_unknown", None)
            state.pop("trial_reason", None)
            state.pop("pending_since", None)
            state.pop("resolves_on", None)
            state.pop("last_verdict_check", None)
            state.pop("launched_today", None)
            state.pop("day", None)
            state.pop("last_draw_ts", None)
            state.pop("cells_fresh", None)
            state.pop("cells_total", None)
            state.pop("skips", None)

            save_state(state)
            print(
                f"[experiment producer] generation bump from {current_generation} to {TRIAL_GENERATION}; "
                f"trial end {state['trial_end']}",
                file=sys.stderr,
            )
        elif not state.get("trial_end") and active:
            state.update(
                trial_start=now,
                trial_end=time.strftime("%Y%m%d", time.gmtime(now + COVERAGE_DAYS * 86400)),
            )
            save_state(state)
            print(
                f"[experiment producer] deployed; trial end {state['trial_end']}", file=sys.stderr
            )
        return state.get(
            "trial_end", time.strftime("%Y%m%d", time.gmtime(now + COVERAGE_DAYS * 86400))
        ), state.get("trial_verdict", "pending")


def _cached_verdict(state, now):
    # A terminal verdict is immutable, including when later GitHub reads would flake.
    # If trial_verdict is None (e.g., after generation bump), treat as pending
    verdict = state.get("trial_verdict")
    if verdict in {"pass", "fail"}:
        return verdict
    # Polling starts when the window ends, not when the merge grace does: a pass can be counted as
    # soon as six merged winners exist (merges only add), and launches stay held until it is. Only a
    # FAIL waits for the grace (`trial_verdict`). Until 2026-12-06 the first poll waited for the
    # grace too, so trial 2 held launches from 12-01 to 12-08 with 7 winners already merged.
    if not state.get("trial_start") or now < trial_window_end(state):
        return "pending"
    if state.get("last_verdict_check") == time.strftime("%Y%m%d", time.gmtime(now)):
        return "pending"
    return None


def trial_verdict(now=None, *, summary_fn=None):
    now = time.time() if now is None else now
    cached = _cached_verdict(read_state(), now)
    if cached is not None:
        return cached
    with locked_state():
        state = read_state()
        # Another tick may have checked while we waited for the lock.
        cached = _cached_verdict(state, now)
        if cached is not None:
            return cached
        day = time.strftime("%Y%m%d", time.gmtime(now))
        # Stamp before polling so even an interrupted/failed check is bounded daily.
        state["last_verdict_check"] = day
        save_state(state)
        metrics = (summary_fn or producer_summary)()
        unknown = len(metrics.get("unknowns") or [])
        merged = int(metrics.get("winner_merged") or 0)
        resolve_ts = (
            trial_window_end(state) + (WINNER_MERGE_GRACE_DAYS + UNRESOLVED_UNKNOWN_DAYS) * 86400
        )
        reason = None
        if merged >= TRIAL_PASS_MERGED:
            verdict = "pass"  # unknowns can only ADD merges, never remove counted ones
        elif now < trial_window_end(state) + WINNER_MERGE_GRACE_DAYS * 86400:
            verdict = "pending"  # a winner may still merge inside the grace: never fail early
        elif unknown and now < resolve_ts:
            verdict = "pending"
        elif unknown:
            verdict, reason = "fail", "unresolved_unknown"
        else:
            verdict = "fail"
        state.update(trial_verdict=verdict, trial_metrics=metrics, trial_unknown=unknown)
        if verdict == "pending":
            state.setdefault("pending_since", day)
            state["resolves_on"] = time.strftime("%Y%m%d", time.gmtime(resolve_ts))
        if reason:
            state["trial_reason"] = reason
        save_state(state)
        if verdict == "pending":
            print(
                f"[experiment producer] verdict pending since {state['pending_since']}, "
                f"unknown {unknown}, resolves fail on {state['resolves_on']}",
                file=sys.stderr,
            )
        return verdict


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--trial-defaults", action="store_true")
    parser.add_argument("--trial-verdict", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    if args.selftest:
        assert draw(3600, 0, 2, DAILY_CAP, random.Random(1))["reason"] == "daily_cap"
        assert named_test("`tests/test_a.py::test_x`") == "pytest tests/test_a.py::test_x"
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            canon = Path(tmp)
            assert _pytest_runner(canon) == ["/opt/anaconda3/bin/python3", "-m", "pytest"]
            (canon / "uv.lock").touch()
            assert _pytest_runner(canon)[:3] == ["uv", "run", "--project"]
            (canon / "pyproject.toml").write_text(
                '[project.optional-dependencies]\ndev = ["pytest>=8.0"]\n', encoding="utf-8"
            )
            assert _pytest_extra_args(canon) == ["--extra", "dev"]
            assert not issubclass(TestEnvironmentError, FrozenTestError)
            assert _fallback_src_path([FALLBACK_PYTHON, "-m", "pytest"], canon) is None
            (canon / "src").mkdir()
            assert (
                _fallback_src_path([FALLBACK_PYTHON, "-m", "pytest"], canon)
                == (canon / "src").resolve()
            )
            assert (
                _fallback_src_path(["uv", "run", "--project", str(canon), "pytest"], canon) is None
            )
            env = _red_environment("codex", canon)
            assert env["HOME"] == str(canon)
            assert env["GIT_CONFIG_VALUE_0"] == "file:///dev/null/orch-no-push"
            assert "GH_TOKEN" not in env and "META_API_KEY" not in env
            assert "PYTHONPATH" not in env
            env_with_src = _red_environment("codex", canon, pythonpath=(canon / "src").resolve())
            assert env_with_src["PYTHONPATH"] == str((canon / "src").resolve())
            import xml.etree.ElementTree as ET

            err_case = ET.fromstring(
                "<testcase><error>ModuleNotFoundError: No module named 'demo_pkg'</error></testcase>"
            )
            assert _missing_module_name([err_case], "", returncode=2) == "demo_pkg"
            assert _missing_module_name([err_case], "", returncode=0) is None
            assert_case = ET.fromstring(
                "<testcase><failure message=\"assert &quot;ModuleNotFoundError: No module named 'demo_pkg'&quot; in err\">"
                "test.py:2: AssertionError</failure></testcase>"
            )
            assert _missing_module_name([assert_case], "", returncode=1) is None
            mixed_missing = ET.fromstring(
                "<testcase><failure message=\"ModuleNotFoundError: No module named 'mixed_dep'\">"
                "E   ModuleNotFoundError: No module named 'mixed_dep'\ntest.py:5: ModuleNotFoundError"
                "</failure></testcase>"
            )
            assert _missing_module_name([assert_case, mixed_missing], "", returncode=1) == (
                "mixed_dep"
            )
            (canon / "src" / "demo_pkg").mkdir()
            (canon / "src" / "demo_pkg" / "__init__.py").write_text("", encoding="utf-8")
            submod_case = ET.fromstring(
                "<testcase><error>ModuleNotFoundError: No module named 'demo_pkg.exporter'</error></testcase>"
            )
            assert _missing_module_name([submod_case], "", returncode=2, wt=canon) is None
            assert _missing_module_name([err_case], "", returncode=2, wt=canon) == "demo_pkg"
            import exp_abcd

            sandbox = canon / "sandbox-exec"
            sandbox.touch()
            prior_sandbox = exp_abcd.adapters.SANDBOX_EXEC
            try:
                exp_abcd.adapters.SANDBOX_EXEC = str(sandbox)
                profile = _red_sandbox(["pytest", "tests/x.py"], canon, canon, canon)[2]
                assert '(literal "/dev/null")' in profile
            finally:
                exp_abcd.adapters.SANDBOX_EXEC = prior_sandbox
        print(
            "experiment_producer.py selftest: OK (cap, frozen named test, runner, RED environment)"
        )
    elif args.trial_defaults:
        print(*trial_defaults())
    elif args.trial_verdict:
        print(trial_verdict())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
