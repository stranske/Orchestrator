#!/usr/bin/env python3
"""switch_review.py — held switches must be re-raised, not quietly forgotten.

THE FAILURE THIS PREVENTS. `ORCH_RANGE_LANE_ROLLOUT` was turned on as a bounded trial on
2026-07-08, reviewed 07-15, extended to 07-22 — and then nothing. It produced 2 dispatches (both
`transient_infra` rc=137) and 5 days were dispatch-skipped by a stale worktree, so the evidence was
too thin to either keep or revert. The decision was deferred and the deferral was never revisited.
A month later the flag was simply off, with no record of a decision having been made.

That is the same latched shape as every other bug in this system: a state whose exit depends on
somebody remembering. So this module does two things on a weekly cadence:

  1. **A held switch with a satisfied precondition gets raised.** If the machine-checkable criterion
     in `capability_recurrence_check.SWITCH_ON_CRITERIA` is met and the flag is still off, that is a
     decision waiting to be made, and it is surfaced as a non-blocking owner question.
  2. **A switch that is ON but NOT TRIGGERING gets raised.** This is the range-lane case exactly:
     enabling a lane that then dispatches nothing is indistinguishable from leaving it off, unless
     something notices. If a switch has been on for >= REVIEW_DAYS and its capability recorded no
     invocation in that window, the question comes back. A consult trial is not an invocation of
     the switch's capability for this purpose: a trial from any session moved the field this read,
     so the row counts non-trial invocation events and names every trial it left out. Where the
     switch's owner can say what would drain its gate (`SWITCH_DRAIN`), the row carries that count
     beside the idleness, because "ON, idle" reads as patience while "ON, deficits 5/3, drainable
     0" is a deadlock.

NON-BLOCKING BY CONSTRUCTION. Everything goes through `feedback.owner_questions`: deduped per scope,
auto-ratifying at expiry to a stated default, so an unanswered question can never accumulate into a
backlog. The default is always the conservative one — keep the current switch position — because
flipping a safety switch on silence is precisely what must not happen.

SWITCH VALUES ARE READ AS THE TICK SEES THEM, and each row says where its value came from. Outside
the tick a switch orchestrate.sh exports ON by default is unset, so reading this process's
environment alone listed ORCH_REDIRECT_APPLY_BOOTSTRAP as "held off, a decision waiting to be made"
while every tick had it armed. So the CLI reads each switch from orchestrate.sh's prologue, executed
with this process's environment inherited (`env_as_the_tick_sees_it`), and the tick, whose
environment already IS the tick's, says so with `--env process` rather than executing its own
prologue a second time.

    python3 switch_review.py                # what is due for review
    python3 switch_review.py --json
    python3 switch_review.py --env process  # this process's environment alone (what the tick runs)
    python3 switch_review.py --raise        # record owner questions (needs ORCH_SWITCH_REVIEW=1)
    python3 switch_review.py --selftest
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import math
import os
import re
import sqlite3
import statistics
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import capabilities
import paths
import python_standard_audit

# How long a switch may sit unreviewed before the question comes back.
REVIEW_DAYS = 7
QUESTION_EXPIRY_DAYS = 7.0
APPLY_ENABLED = os.environ.get("ORCH_SWITCH_REVIEW", "").strip() == "1"

# How far either side of today the expiry notice looks (see `gate_expiry`). DERIVED from the review
# cadence rather than written as a second literal: the step runs at most every REVIEW_DAYS, so two of
# them put every expiry in at least one review before it lands, and one after, even with a run missed.
GATE_EXPIRY_NOTICE_DAYS = 2 * REVIEW_DAYS

# A capacity-shed marker placed by hand states no horizon, so it is named once it has held its seat
# for the latched-gate default of 14 days, which is also two reviews: it has been seen before.
SHED_MANUAL_HORIZON_DAYS = 2 * REVIEW_DAYS
# An expired marker leaves at the first capacity read after its expiry, and the tick reads capacity
# on every run, before this step (orchestrate.sh). One still on disk a day later is not leaving.
SHED_EXPIRED_GRACE_S = 86400

STUCK_MIN_ROUNDS = 6
STUCK_MIN_SPAN_S = 3600
STUCK_JOURNAL_LINES = 200
# Repetition a lane does on purpose. "already-pr_linked" is the opener leaving an issue to the closer, whose own row
# for that PR still counts; a "probe" in phase "park-triage" is a parked item's periodic re-check, the drain of its
# park. Until 2026-12-05 these filled the list (Orchestrator#1451: 149 rounds) and were the five rows printed.
STUCK_HOLD_ACTIONS = frozenset({"already-parked", "complete", "already-pr_linked"})
STUCK_HOLD_PHASES = frozenset({"park-triage"})
# What a lane does that changes something. A target judged round after round with none of these is a loop even when
# its decision alternates, which the identical-decision streak cannot see (2026-12-05: Fine-Art-Archive#927 and three
# more alternated between two judge questions for ~400 rounds each). An action missing from this set counts as no
# effect, so a new one shows up in the report rather than hiding a loop.
STUCK_EFFECT_ACTIONS = frozenset(
    {
        "merge",
        "repair-dispatch",
        "repair-merge",
        "repair-pr-close",
        "close-met",
        "close-pass",
        "request-verify",
        "pr-nudge",
        "followup",
        "pr-final",
        "orphan-close",
        "revive",
        "start",
        "starting",
        "retry-start",
        "labelled",
        "pr-linked",
        "invite-pr-opened",
        "park",
        "retired-closed-park",
    }
)

# An open PR that no lane journal has named for UNOWNED_WINDOW_S and that has had no push for
# UNOWNED_IDLE_S has no owner the system can see (2026-11-18: four such PRs sat idle 4-23 days).
UNOWNED_WINDOW_S = 72 * 3600
UNOWNED_IDLE_S = 24 * 3600
# The scan uses its own bounded GraphQL pagination rather than `gh pr list`: asking gh to expand
# 100 PRs with nested commit-author data exceeded GitHub's GraphQL node limit in production.
UNOWNED_PR_PAGE_SIZE = 25
UNOWNED_PR_MAX_PAGES = 40  # explicit incomplete coverage after 1,000 open PRs in one repo
UNOWNED_DEPENDABOT_GRACE_S = 3 * 86400  # dependabot keeps its own automerge for three days
# The closer's hold labels (Workflows docs/ops/LOCAL_LANES.md). A held PR is listed, not counted.
UNOWNED_HOLD_LABELS = frozenset(
    {
        "agents:paused",
        "agent:paused",
        "needs-human",
        "do-not-merge",
        "hold",
        "agents:auto-pilot-pause",
        "goal-drift",
        "tracker:durable",
    }
)
# Labels that name another route; the row says so, because an idle day there is still a stall.
UNOWNED_ROUTE_LABELS = ("automerge", "agents:local-loop", "agents:keepalive")

_UNOWNED_OPEN_PRS_QUERY = (
    "query($owner:String!,$name:String!,$pageSize:Int!,$after:String){"
    "repository(owner:$owner,name:$name){pullRequests(first:$pageSize,after:$after,states:OPEN,"
    "orderBy:{field:CREATED_AT,direction:ASC}){nodes{number headRefName headRefOid isDraft createdAt "
    "labels(first:100){nodes{name}pageInfo{hasNextPage}} "
    "closingIssuesReferences(first:100){nodes{number repository{nameWithOwner}}pageInfo{hasNextPage}} "
    "commits(last:1){nodes{commit{oid committedDate}}}}pageInfo{hasNextPage endCursor}}}}"
)

# Fleet template-delivery gates (Maint 68 promote + sync-branch canaries). Same horizon as switch
# review: a chain latched for a week with open canaries is the failure mode observed 2026-09-02.
FLEET_GATE_DAYS = REVIEW_DAYS
WORKFLOWS_REPO = "stranske/Workflows"
MAINT_68_WORKFLOW = "maint-68-sync-consumer-repos.yml"
MAINT_82_WORKFLOW = "maint-82-sync-dependency-campaign.yml"
CANARY_BRANCHES = frozenset({"sync/workflows-candidate", "sync/workflows-delivery"})
CONTINUATION_LOG_MARKER = "Dispatched due Maint 71"
GH_TIMEOUT_S = 30
MAINT_68_PROMOTE_LOOKBACK = 40
MAINT_82_LOG_RUN_BUDGET = 2
# Mirror of env.REGISTERED_CONSUMER_REPOS in Workflows maint-68-sync-consumer-repos.yml.
MAINT_68_REGISTRY_FALLBACK = [
    "stranske/Travel-Plan-Permission",
    "stranske/Template",
    "stranske/Counter_Risk",
    "stranske/Pension-Data",
    "stranske/Inv-Man-Intake",
    "stranske/Ready",
    "stranske/trip-planner",
    "stranske/Manager-Database",
    "stranske/Portable-Alpha-Extension-Model",
    "stranske/Trend_Model_Project",
    "stranske/learning-management-system",
    "stranske/Fine-Art-Archive",
    "stranske/Orchestrator",
    "stranske/Doc-Lineage",
    "stranske/Deliverable-Render",
    "stranske/Manager-Mosaic",
    "stranske/Manager-Diagnostics",
]

# Test-only injection for every `gh` call in this module.
_GH_CALL_RUNNER: Callable[..., tuple[bool, str, str]] | None = None

# flag -> the capability whose invocations prove the switch is doing anything.
SWITCH_CAPABILITY = {
    "ORCH_RANGE_LANE_ROLLOUT": "range-lane-rollout",
    # REMAPPED 2026-08-22. This pointed at `deliberate-break-verifier` on the belief that the flag
    # gated the deliberate-break command. It does not (ORCH-ANCHOR:
    # runtime-ac-command-exec-gate — COMMAND_EXEC_GATED_TYPES excludes deliberate_break, verified by
    # executing a real spec both ways). Pointing the "ON but silent" arm at a capability the switch
    # cannot influence made this review unable to say anything true about either one. The capability
    # whose invocations DO prove this switch is doing something is the runtime-AC gate that runs the
    # command checks it authorises.
    "ORCH_RUNTIME_AC_ALLOW_COMMANDS": "runtime-ac-checks",
    "ORCH_FRONTEND_VERIFY_START_BROWSER": "frontend-verifier",
    "ORCH_STRATEGY_EXPERIMENT": "strategy-experiments",
    "ORCH_EXPLORATION_MODE": "thompson-hybrid-routing",
    # ADDED 2026-10-02. orchestrate.sh has exported this =1 by default since 2026-08-21 and its
    # switch-on criterion sat in `capability_recurrence_check.SWITCH_ON_CRITERIA`, but it was never
    # mapped HERE, so this review never examined it while it authorised nothing for 42 days: 759
    # metered judgements, every one `wait`. Its `invocation` heartbeat fires only on an authorised
    # apply (`redirect_apply.apply_one`), and the idle rule leaves consult trials out, so
    # ON-but-idle means exactly that. Its row carries the gate's drain (`SWITCH_DRAIN`). The two
    # tables must name the same switches; tests/test_switch_review_bootstrap_drain.py fails on a
    # flag that is in one and not the other.
    "ORCH_REDIRECT_APPLY_BOOTSTRAP": "redirect-apply-bootstrap",
}


# The evidence the ON-but-idle rule counts, declared in `review()`'s finding population. A rule that
# counts different evidence names different switches idle, and that EDIT must re-baseline the tick's
# grader rather than be scored as the sweep finding something (`capabilities.FINDING_POPULATION_KEY`).
IDLE_EVIDENCE = "non-trial invocation events"

# DECISION-READY QUESTIONS (2026-12-06 full test). `--raise` asked "turn it on, or restate the
# criterion?" of EVERY held switch every week, met criterion or not. Measured on the live ledger and
# Brain: 0 switch questions were ever recorded (ORCH_SWITCH_REVIEW unset since the step landed);
# the five held switches all carried criteria that read unmet or decided (range-rollout preview
# eligible=false; exploration review keep epsilon-greedy; strategy "no demand yet"; frontend
# "operator policy"; runtime-AC "should stay OFF"); and the one ON-but-idle switch,
# ORCH_REDIRECT_APPLY_BOOTSTRAP, sat 57 days (2026-10-02 to 11-28) in the weekly report before the
# owner decided it by another route. Raised as written, the five held rows would have cost about
# 5 questions a week to ask for nothing. A question now goes to the owner only when it can change
# something:
#   * an ON switch whose capability is idle (always: something is wrong now);
#   * a held switch whose machine-checkable criterion reads MET or POSSIBLY MET;
#   * a held switch whose criterion is a decision or a policy (UNEVALUATED), once per
#     CRITERION_REVISIT_DAYS since the last question on it, so a decision is revisited, never nagged;
# and never a held switch whose criterion the machine reads UNMET.
CRITERION_REVISIT_DAYS = 90


def revisit_window_start(now: int) -> str:
    """The UTC date the current CRITERION_REVISIT_DAYS window began; it names a revisit question.

    `feedback.record_owner_question` keeps one row per question text and scope while it is open or
    ANSWERED, and the revisit question's wording is otherwise fixed per switch and criterion. So an
    answered decision returned `deduped` on every later revisit and was never asked again: the
    revisit was latched shut by the very answer it exists to revisit. A revisit only happens
    CRITERION_REVISIT_DAYS or more after the last question, which always lands in a later window,
    so naming the window gives each revisit its own question id. One constant, both sides.
    """
    period = CRITERION_REVISIT_DAYS * 86400
    return datetime.fromtimestamp((int(now) // period) * period, tz=timezone.utc).date().isoformat()


CRITERION_STATES = ("met", "possibly_met", "unmet", "unevaluated")
CRITERION_ANNOTATIONS = ("criterion_state", "criterion_evidence")
DECISION_READY_STATES = frozenset({"met", "possibly_met"})


def _range_rollout_path() -> Path:
    state_dir = Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))
    return state_dir / "range-rollout.json"


def _utc_day(stamp: float) -> str:
    return datetime.fromtimestamp(stamp, tz=timezone.utc).date().isoformat()


def _range_rollout_criterion(row: dict, rep: Mapping[str, object], now: int) -> dict:
    """>=1 eligible candidate on 3 consecutive daily previews; only today's preview is stored.

    So only a preview generated on the review's own UTC day says anything: the step runs every tick
    (cadence_days 0), and a file from an earlier day was left by a step that is off, retired or
    deferred. Such a file reads unevaluated, never unmet.
    """
    try:
        preview = json.loads(_range_rollout_path().read_text())
        eligible = preview["eligible"]
        generated = float(preview["generated_at"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"state": "unevaluated", "evidence": f"range-rollout.json unreadable ({exc})"}
    if _utc_day(generated) != _utc_day(now):
        return {
            "state": "unevaluated",
            "evidence": (
                f"range-rollout.json is from {_utc_day(generated)} UTC, not today "
                f"({_utc_day(now)}): the preview step has not run today"
            ),
        }
    if eligible is True:
        # One eligible day is the necessary half; the streak is not recorded anywhere.
        return {
            "state": "possibly_met",
            "evidence": "today's range-rollout preview is eligible; the 3-day streak is unrecorded",
        }
    return {"state": "unmet", "evidence": "today's range-rollout preview is not eligible"}


def _exploration_criterion(row: dict, rep: Mapping[str, object], now: int) -> dict:
    gate = rep.get("exploration_gate") or {}
    status = gate.get("status") if isinstance(gate, Mapping) else None
    if not status or (isinstance(gate, Mapping) and gate.get("suspect")):
        return {"state": "unevaluated", "evidence": f"exploration review unreadable ({status})"}
    if status == "eligible_for_thompson_default_review":
        return {"state": "met", "evidence": f"exploration review: {status}"}
    return {"state": "unmet", "evidence": f"exploration review: {status}"}


# flag -> reader of its SWITCH_ON_CRITERIA, for the criteria a machine can check. A flag absent here
# carries a decision or a policy, which only a person can revisit.
CRITERION_EVALUATORS: dict[str, Callable[[dict, Mapping[str, object], int], dict]] = {
    "ORCH_RANGE_LANE_ROLLOUT": _range_rollout_criterion,
    "ORCH_EXPLORATION_MODE": _exploration_criterion,
}


# Evaluators that read a machine file rather than the report: skipped (unevaluated) unless the
# review is the live weekly run, so an injected-clock test never judges this machine's state.
MACHINE_STATE_EVALUATORS = frozenset({"ORCH_RANGE_LANE_ROLLOUT"})


def annotate_criteria(rep: dict, *, read_machine: bool = True, now: int | None = None) -> None:
    """Give every held row `criterion_state` and `criterion_evidence`; never raises.

    `now` is the time the review runs for (the real clock when omitted).
    """
    now = int(now if now is not None else time.time())
    for row in rep.get("held_off") or []:
        flag = str(row.get("flag"))
        reader = CRITERION_EVALUATORS.get(flag)
        if reader is not None and flag in MACHINE_STATE_EVALUATORS and not read_machine:
            verdict = {
                "state": "unevaluated",
                "evidence": "machine state not read (injected clock or ledger)",
            }
        elif reader is None:
            verdict = {
                "state": "unevaluated",
                "evidence": "the criterion is a decision or a policy; a person revisits it",
            }
        else:
            try:
                verdict = reader(row, rep, now)
            except Exception as exc:  # noqa: BLE001 — unmeasured is a word, never a verdict
                verdict = {"state": "unevaluated", "evidence": f"{type(exc).__name__}: {exc}"}
        row["criterion_state"] = verdict["state"]
        row["criterion_evidence"] = verdict["evidence"]


def last_switch_question_ts(flag: str) -> int | None:
    """When the Brain last recorded a question on this switch; None when it never did."""
    import feedback

    with closing(
        sqlite3.connect(f"{Path(feedback.DB_PATH).resolve().as_uri()}?mode=ro", uri=True)
    ) as conn:
        row = conn.execute(
            "SELECT MAX(ts) FROM owner_questions WHERE target = ?", (f"switch:{flag}",)
        ).fetchone()
    return int(row[0]) if row and row[0] else None


def _age_days(stamp: int, now: int) -> float | None:
    return round((now - stamp) / 86400, 1) if stamp else None


def _invocation_evidence(cap_id: str, *, now: int, path=None) -> dict:
    """When this capability last did something, consult trials left out, and what was left out.

    A consult trial (`capability_propensity.record_trigger`) writes an `invocation` through the
    ungated `capabilities.heartbeat`, from any session. Read through the `last_invocation` field,
    one rail-exercise round on a switch-mapped capability made an idle ON switch read active for
    REVIEW_DAYS and hid its drain. A trial triggers an advised candidate; it is not the switch's own
    path running. So only the row's non-trial invocation EVENTS count
    (`capabilities.split_invocations`, the split the firing monitor reads), and the field counts for
    nothing on its own: a causal reconciliation sets it with no event, from influence edges the
    outcome bridge draws from lane consult trials' verdicts, which is a trial through a second door.

    `last` is the newest counted invocation, 0 when none ever counted. What was left out and is newer
    than it is reported, so "idle, one trial ignored" never reads like plain idleness:
    `trials_excluded`, those trials (every trial, when nothing counted), with the newest one's age in
    `newest_trial_days`; and `no_event_days`, the age of a `last_invocation` no trial explains, which
    moved with no invocation event. Each age is None when there is nothing to report.

    NO LEDGER ROW IS NOT "NEVER INVOKED". With no row for the capability on this machine (a fresh
    clone, CI's bootstrapped ledger) nothing it did can be read, so `trials_excluded` is None,
    unmeasured, never a zero, and the switch is still raised as idle, toward the alarm, saying why.
    """
    # `load_declared`, not `load`: this is a REPORT, and its cadence row promises "writes require
    # ORCH_SWITCH_REVIEW=1; report-only otherwise". The writing loader creates a missing ledger,
    # seeds declared gate rows, reconciles declarations and expires rows, and writes the result into
    # the shared ledger on every review, flag or no flag. `load_declared` writes nothing; what is
    # read here is measured state, which reconciliation never touches.
    cap = capabilities.load_declared(path or capabilities.REG).get(cap_id)
    if cap is None:
        return {
            "last": 0,
            "trials_excluded": None,
            "newest_trial_days": None,
            "no_event_days": None,
        }
    split = capabilities.split_invocations(cap)
    last = max(split["other"], default=0)
    excluded = [stamp for stamp in split["trial"] if stamp > last]
    field = int(cap.get("last_invocation") or 0)
    eventless = field > last and field not in split["trial"]
    return {
        "last": last,
        "trials_excluded": len(excluded),
        "newest_trial_days": _age_days(max(excluded, default=0), now),
        "no_event_days": _age_days(field, now) if eventless else None,
    }


def _capability_heartbeat(event_type: str = "invocation") -> None:
    """Credit this capability at its declared entrypoint.

    Added immediately after the activation audit flagged `switch-review` with `no_heartbeat` — the
    same omission `issue-readiness` had. A module that reviews other capabilities' observability
    while recording nothing about itself is not a defensible position.
    """
    try:
        import capabilities as _caps

        _caps.production_heartbeat("switch-review", event_type, ref="switch_review.review")
    except Exception as exc:
        # Continue -- the review is the product and a telemetry failure must not block it. But say
        # so: a swallowed heartbeat leaves later audits classifying switch-review as unobserved,
        # and an unexplained silence is indistinguishable from a pass.
        print(f"switch_review: capability heartbeat failed: {exc}", file=sys.stderr)


MIRROR_DIR = Path(os.environ.get("ORCH_MIRROR", Path.home() / ".codex" / "orchestrator-mirror"))


def stale_runners(*, now: float | None = None, mirror: Path | None = None) -> list[dict]:
    """Long-lived processes running mirror code OLDER than the mirror on disk.

    WHY THIS IS THE SAME DEFECT CLASS AS A HELD SWITCH. `orch-sync-mirror.sh` is treated as the
    deploy step, but Python caches modules at import: a process started before the sync keeps
    running the previous code for as long as it lives. Observed 2026-08-22 -- a cursor offload one
    minute AFTER a sync still used the pre-sync dispatcher, because four `mcp_server.py` processes
    (oldest 7h19m) each held their own copy. The fix looked broken and the code was fine.

    Silence is the symptom, exactly as with a switch nobody revisits: nothing errors, the run simply
    behaves like last week. FYI-only -- this NEVER kills anything, because a live process may be
    serving a session and a sweep that can restart the fleet is a worse hazard than stale code.
    """
    mirror = Path(mirror or MIRROR_DIR)
    try:
        newest = max((f.stat().st_mtime for f in mirror.glob("*.py")), default=0.0)
    except OSError:
        return []
    if not newest:
        return []
    try:
        out = subprocess.run(
            ["ps", "-eo", "pid=,etime=,command="],
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    resolved_now = float(now if now is not None else time.time())
    stale: list[dict] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3 or str(mirror) not in parts[2]:
            continue
        pid, etime, command = parts
        age = _etime_seconds(etime)
        if age is None:
            continue
        started = resolved_now - age
        if started >= newest:
            continue
        stale.append(
            {
                "pid": pid,
                "age_hours": round(age / 3600, 1),
                "stale_by_hours": round((newest - started) / 3600, 1),
                "command": command[:120],
                "reason": (
                    "started before the current mirror was written, so it is still running the "
                    "previous code; a sync does not reach a process that has already imported"
                ),
            }
        )
    return stale


def mirror_drift(*, mirror: Path | None = None, checkout: Path | None = None) -> dict:
    """Whether the deployed mirror actually carries the code that is on main.

    THE SYNC CAN SUCCEED AND LEAVE THE MIRROR WRONG, and that is not hypothetical: on 2026-08-30
    `orch-sync-mirror.sh` was run twice, reported nothing wrong both times, and copied faithfully
    from a checkout sitting EIGHT COMMITS behind `origin/main`. The mirror gained nothing and said
    so nowhere. Four merged changes stayed inert — including the module of the capability whose
    ledger row had just been registered — while every visible signal read "synced".

    So the question has TWO halves and only asking one is how that happened:

      1. Does the mirror match the checkout? Catches a sync that never ran.
      2. Is the checkout behind its upstream? Catches a sync that ran from stale code, which the
         first question CANNOT see, because after such a sync the two trees agree perfectly.

    Read from local refs (`rev-list @{u}..HEAD`), never a fetch: this runs inside a weekly sweep on
    a Dropbox volume where a network git call can hang for minutes, and a sweep that hangs is a
    sweep that gets disabled. An un-fetched checkout therefore UNDERCOUNTS, which is stated in the
    reason rather than presented as a clean bill.

    FYI-only, like everything else in this sweep. It never syncs anything: an automatic deploy is
    exactly the circuit breaker the manual sync exists to be.
    """
    mirror_dir = Path(mirror or MIRROR_DIR)
    checkout_dir = Path(checkout) if checkout else paths.MODULE_DIR
    out: dict = {
        "mirror": str(mirror_dir),
        "checkout": str(checkout_dir),
        "absent_from_mirror": [],
        "differing": [],
        "checkout_behind": None,
        "status": "unknown",
        "reason": "",
    }

    if not mirror_dir.is_dir():
        out["reason"] = (
            f"no mirror at {mirror_dir} — cannot compare, which is not the same as clean"
        )
        return out
    if not checkout_dir.is_dir():
        out["reason"] = f"no checkout modules at {checkout_dir} — nothing to compare against"
        return out

    for source in sorted(checkout_dir.glob("*.py")):
        deployed = mirror_dir / source.name
        if not deployed.exists():
            out["absent_from_mirror"].append(source.name)
            continue
        try:
            if source.read_bytes() != deployed.read_bytes():
                out["differing"].append(source.name)
        except OSError:
            out["differing"].append(source.name)

    behind_reason = ""
    try:
        proc = subprocess.run(
            ["git", "rev-list", "--count", "@{u}..HEAD", "--"],
            cwd=paths.REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        ahead = subprocess.run(
            ["git", "rev-list", "--count", "HEAD..@{u}", "--"],
            cwd=paths.REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if ahead.returncode == 0 and ahead.stdout.strip().isdigit():
            out["checkout_behind"] = int(ahead.stdout.strip())
        else:
            behind_reason = " (no upstream ref locally, so 'behind' is UNMEASURED, not zero)"
        del proc
    except (OSError, subprocess.SubprocessError):
        behind_reason = " (git unavailable, so 'behind' is UNMEASURED, not zero)"

    drifted = bool(out["absent_from_mirror"] or out["differing"]) or bool(out["checkout_behind"])
    if drifted:
        out["status"] = "drifted"
    elif behind_reason:
        out["status"] = "unmeasured"
    else:
        out["status"] = "ok"
    if drifted:
        bits = []
        if out["absent_from_mirror"]:
            bits.append(f"{len(out['absent_from_mirror'])} module(s) absent from the mirror")
        if out["differing"]:
            bits.append(f"{len(out['differing'])} differing")
        if out["checkout_behind"]:
            bits.append(
                f"the checkout is {out['checkout_behind']} commit(s) behind upstream, so syncing "
                "again would deploy stale code and report success"
            )
        out["reason"] = "; ".join(bits) + behind_reason
    else:
        out["reason"] = (
            f"mirror matches the checkout{behind_reason}"
            if behind_reason
            else "mirror matches the checkout and the checkout is level with its upstream"
        )
    return out


def _etime_seconds(etime: str) -> int | None:
    """`ps` etime (`[[dd-]hh:]mm:ss`) as seconds."""
    text = etime.strip()
    days = 0
    if "-" in text:
        head, _, text = text.partition("-")
        try:
            days = int(head)
        except ValueError:
            return None
    bits = text.split(":")
    try:
        nums = [int(b) for b in bits]
    except ValueError:
        return None
    while len(nums) < 3:
        nums.insert(0, 0)
    return days * 86400 + nums[0] * 3600 + nums[1] * 60 + nums[2]


def _parse_iso_ts(value: str | None) -> int | None:
    if not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _gh_call(args: list[str], *, timeout_s: int = GH_TIMEOUT_S) -> tuple[bool, str, str]:
    """Run one `gh` invocation. Returns (ok, stdout, error_reason_for_unmeasured)."""
    if _GH_CALL_RUNNER is not None:
        return _GH_CALL_RUNNER(args, timeout_s=timeout_s)
    import sys

    import github_api_observer

    caller = sys._getframe(1)
    try:
        proc = github_api_observer.run_gh(
            args,
            timeout_s=timeout_s,
            callsite={
                "file": Path(caller.f_code.co_filename).name,
                "function": caller.f_code.co_name,
                "line": caller.f_lineno,
            },
        )
    except subprocess.TimeoutExpired:
        return (
            False,
            "",
            f"unmeasured: gh timed out after {timeout_s}s ({github_api_observer.operation_name(args)})",
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, "", f"unmeasured: gh unavailable ({exc})"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "gh failed").strip().replace("\n", " ")[:160]
        return False, "", f"unmeasured: {err}"
    return True, proc.stdout or "", ""


class _FleetReadError(Exception):
    """A missing population is not a measured zero."""


FLEET_DELIVERY_NAMES = {
    "gate_cancellations": "Gate cancellation share (48 h, labeled versus synchronize)",
    "merge_to_close": "Merge to issue closure (48 h)",
    "oldest_canary": "Oldest open canary sync PR",
    "opener_cap": "Opener-owned PR count against cap",
    "released_flow": "Released-issue agent PRs per day (48 h)",
}
FLEET_RECENT_PR_PAGE_MARGIN_S = 20 * 60


def _fleet_json(gh, args: list[str]):
    ok, out, reason = gh(args)
    if not ok:
        detail = (reason or "read failed").removeprefix("unmeasured: ").removeprefix("gh ")
        raise _FleetReadError(f"gh {detail}")
    try:
        payload = json.loads(out)
    except ValueError as exc:
        raise _FleetReadError("gh invalid JSON response") from exc
    if isinstance(payload, dict) and payload.get("errors"):
        raise _FleetReadError("gh API returned errors")
    return payload


def _fleet_stamp(value) -> int:
    if not isinstance(value, str) or not value.endswith(("Z", "+00:00")):
        raise _FleetReadError("would need a UTC GitHub timestamp")
    stamp = _parse_iso_ts(value)
    if stamp is None:
        raise _FleetReadError("would need a valid GitHub timestamp")
    return stamp


def _fleet_measured(value: str, evidence: str) -> dict:
    return {"value": value, "evidence_class": evidence, "reason": ""}


def _fleet_gate_cancellations(gh, now: int) -> dict:
    since = datetime.fromtimestamp(now - 48 * 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    pages = _fleet_json(
        gh,
        [
            "api",
            f"repos/{WORKFLOWS_REPO}/actions/workflows/pr-00-gate.yml/runs"
            f"?per_page=100&created=>={since}",
            "--paginate",
            "--slurp",
        ],
    )
    runs = []
    for page in pages:
        runs.extend(page["workflow_runs"])
    # The REST run schema gives `event=pull_request`, not github.event.action. A label
    # timeline near a run is correlation, not its trigger; neither actor nor title proves it.
    cancelled = sum(1 for run in runs if run.get("conclusion") == "cancelled")
    total = len(runs)
    share = 0 if total == 0 else cancelled * 100 / total
    return _fleet_measured(
        f"{share:g}% cancelled ({total} runs; labeled versus synchronize split not available)",
        "GitHub Actions workflow runs (conclusion only; no labeled/synchronize join)",
    )


def _fleet_recent_prs(gh, repo: str, now: int) -> list[dict]:
    """Complete updated population; no search ceiling or fixed `pr list --limit`."""
    window_start = now - 48 * 3600
    stop_before = window_start - FLEET_RECENT_PR_PAGE_MARGIN_S
    rows: list[dict] = []
    seen: set[int] = set()
    for page in range(1, 11):
        batch = _fleet_json(
            gh,
            [
                "api",
                f"repos/{repo}/pulls?state=all&sort=updated&direction=desc"
                f"&per_page=100&page={page}",
            ],
        )
        if not isinstance(batch, list):
            raise _FleetReadError("gh PR list is not an array")
        page_newest: int | None = None
        for pr in batch:
            updated = _fleet_stamp(pr["updated_at"])
            page_newest = updated if page_newest is None else max(page_newest, updated)
            number = pr.get("number")
            if type(number) is not int or number <= 0:
                raise _FleetReadError("would need complete GitHub PR numbers")
            # PRs can move between pages while GitHub handles separate requests.
            # Deduplicating hides that the same shift may also have omitted a PR.
            if number in seen:
                raise _FleetReadError("would need consistent non-overlapping PR pages")
            seen.add(number)
            if updated >= window_start:
                rows.append(pr)
        # Small inversions can leave recent PRs after old ones. Apply the margin
        # to the whole page while keeping the reporting window at 48 hours.
        if page_newest is not None and page_newest < stop_before:
            return rows
        if len(batch) < 100:
            return rows
    raise _FleetReadError("would need complete updated PR pagination beyond 1000 rows per repo")


def _fleet_labels(record: Mapping[str, object], subject: str) -> list[str]:
    """Distinguish an explicitly empty label list from missing classification evidence."""
    labels = record.get("labels")
    if not isinstance(labels, list):
        raise _FleetReadError(f"would need complete GitHub {subject} labels")

    names: list[str] = []
    for label in labels:
        name = label.get("name") if isinstance(label, Mapping) else label
        if not isinstance(name, str) or not name.strip():
            raise _FleetReadError(f"would need complete GitHub {subject} labels")
        names.append(name)
    return names


def _fleet_head_ref(record: Mapping[str, object], subject: str) -> str:
    head = record.get("head")
    branch = head.get("ref") if isinstance(head, Mapping) else None
    if not isinstance(branch, str) or not branch.strip():
        raise _FleetReadError(f"would need complete GitHub {subject} head branch")
    return branch


def _fleet_closing_issue_refs(gh, repo: str, number: int) -> set[str]:
    """Read complete structured links, retaining only this repository's issues."""
    owner, name = repo.split("/", 1)
    query = (
        "query($owner:String!,$name:String!,$number:Int!){"
        "repository(owner:$owner,name:$name){pullRequest(number:$number){"
        "closingIssuesReferences(first:100){nodes{number repository{nameWithOwner}}"
        "pageInfo{hasNextPage}}}}}"
    )
    payload = _fleet_json(
        gh,
        [
            "api",
            "graphql",
            "-f",
            "query=" + query,
            "-f",
            "owner=" + owner,
            "-f",
            "name=" + name,
            "-F",
            f"number={number}",
        ],
    )
    reason = f"would need complete GitHub closingIssuesReferences for {repo}#{number}"
    try:
        connection = payload["data"]["repository"]["pullRequest"]["closingIssuesReferences"]
        nodes = connection["nodes"]
        has_next = connection["pageInfo"]["hasNextPage"]
    except (KeyError, TypeError) as exc:
        raise _FleetReadError(reason) from exc
    if not isinstance(nodes, list) or has_next is not False:
        raise _FleetReadError(reason)
    refs = set()
    for node in nodes:
        try:
            issue_number = node["number"]
            issue_repo = node["repository"]["nameWithOwner"]
        except (KeyError, TypeError) as exc:
            raise _FleetReadError(reason) from exc
        if (
            type(issue_number) is not int
            or issue_number <= 0
            or not isinstance(issue_repo, str)
            or not re.fullmatch(r"[^/\s]+/[^/\s]+", issue_repo)
        ):
            raise _FleetReadError(reason)
        if issue_repo.lower() == repo.lower():
            refs.add(str(issue_number))
    return refs


def _fleet_pr_measures(gh, now: int, repos: list[str], *, flow: bool) -> dict:
    from backlog import _has_agent_label, _pr_issue_refs

    intervals = []
    opened = merged = pending = preclosed = left_out = usable_refs = 0
    issues = {}
    for repo in repos:
        for pr in _fleet_recent_prs(gh, repo, now):
            if not _has_agent_label(_fleet_labels(pr, "PR")):
                continue
            # Only REST's explicit null establishes an unmerged PR. A malformed
            # false value must not silently undercount flow or change the median.
            merged_at = _fleet_stamp(pr["merged_at"]) if pr["merged_at"] is not None else None
            created_at = _fleet_stamp(pr["created_at"])
            recent_merge = merged_at is not None and now - 48 * 3600 <= merged_at <= now
            recent_open = now - 48 * 3600 <= created_at <= now
            if not (recent_merge or (flow and recent_open)):
                continue
            # The latency arm below subtracts the merge time. The preceding predicate makes a
            # missing value unreachable when `flow` is false, but retain that fact explicitly for
            # both readers and the type checker rather than relying on a boolean expression above.
            if not flow and merged_at is None:
                continue
            # A null body is GitHub's explicit empty value. Missing or malformed
            # bodies cannot establish that a PR has no source-issue references.
            body = pr.get("body")
            if "body" not in pr or (body is not None and not isinstance(body, str)):
                raise _FleetReadError("would need complete GitHub PR body")
            # REST list rows omit structured links. Fetch through the shared report
            # cache, validate repository identity, and union with existing text rules.
            closing_refs = _fleet_closing_issue_refs(gh, repo, pr["number"])
            # Flow also retains backlog's body/branch source rule; supply only the
            # validated same-repo links because backlog accepts bare issue numbers.
            refs = (
                {
                    str(n)
                    for n in _pr_issue_refs(
                        repo,
                        {
                            **pr,
                            "headRefName": _fleet_head_ref(pr, "PR"),
                            "closingIssuesReferences": [{"number": int(n)} for n in closing_refs],
                        },
                    )
                }
                if flow
                else closing_refs | set(re.findall(r"\bCloses\s+#([1-9]\d*)\b", body or "", re.I))
            )
            released = False
            for number in sorted(refs, key=int):
                key = (repo, number)
                if key not in issues:
                    issues[key] = _fleet_json(gh, ["api", f"repos/{repo}/issues/{number}"])
                issue = issues[key]
                if not isinstance(issue, Mapping):
                    raise _FleetReadError("would need a GitHub issue object")
                if "pull_request" in issue:
                    left_out += 1
                    continue
                usable_refs += 1
                if flow:
                    released |= "repo-review-approved" in _fleet_labels(issue, "issue")
                    continue
                if merged_at is None:
                    continue
                if issue.get("state") == "open":
                    pending += 1
                elif issue.get("state") == "closed":
                    closed = _fleet_stamp(issue.get("closed_at"))
                    if closed < merged_at:
                        preclosed += 1
                    elif closed <= now:
                        intervals.append((closed - merged_at) / 60)
                    else:
                        raise _FleetReadError(
                            "would need issue closure timestamps at or before now"
                        )
                else:
                    raise _FleetReadError("would need issue state and closed_at")
            if flow and released:
                opened += recent_open
                merged += recent_merge
    join = "backlog source-issue references" if flow else "Closes issue joins"
    evidence = (
        f"GitHub REST/GraphQL; backlog agent-label rule; "
        f"same-repo closingIssuesReferences and {join}"
    )
    if flow:
        if left_out and not usable_refs:
            raise _FleetReadError(
                f"would need issue references resolving to issues "
                f"(0 usable references; {left_out} left out)"
            )
        return _fleet_measured(
            f"opened {opened / 2:g}/day, merged {merged / 2:g}/day "
            f"({opened} opened, {merged} merged; current issue approval labels; "
            f"{left_out} left out)",
            evidence,
        )
    if not intervals:
        raise _FleetReadError(
            f"would need closed issues after agent PR merges in 48 h "
            f"(0 observed pairs; {pending} still open; {preclosed} closed before merge; "
            f"{left_out} left out)"
        )
    return _fleet_measured(
        f"median {statistics.median(intervals):g} min ({len(intervals)} PR/issue pairs; "
        f"{pending} still open; {preclosed} closed before merge; {left_out} left out)",
        evidence,
    )


def _fleet_oldest_canary(gh, now: int) -> dict:
    config = _fleet_json(
        gh,
        [
            "api",
            f"repos/{WORKFLOWS_REPO}/contents/config/consumer_sync_canaries.json",
            "-H",
            "Accept: application/vnd.github.raw+json",
        ],
    )
    repos = list(dict.fromkeys(row["repo"] for row in config["canaries"]))
    # Never substitute the fleet registry for the explicitly configured canary cohort.
    repos = [repo for repo in repos if repo != "stranske/Collab-Admin"]
    if len(repos) != 3:
        raise _FleetReadError("would need the configured three non-excluded canary repositories")
    candidates = []
    for repo in repos:
        pages = _fleet_json(
            gh,
            ["api", f"repos/{repo}/pulls?state=open&per_page=100", "--paginate", "--slurp"],
        )
        # A complete empty REST population is `[[]]`. Missing or malformed pages
        # cannot establish absence, or an oldest PR from the remaining canaries.
        if (
            not isinstance(pages, list)
            or not pages
            or any(not isinstance(page, list) for page in pages)
        ):
            raise _FleetReadError(f"would need complete paginated canary PR arrays for {repo}")
        seen: set[int] = set()
        for page in pages:
            for pr in page:
                number = pr.get("number")
                if type(number) is not int or number <= 0:
                    raise _FleetReadError("would need complete GitHub canary PR numbers")
                # A repeated PR can accompany an omitted PR when the open
                # population shifts during pagination, including non-sync PRs.
                if number in seen:
                    raise _FleetReadError("would need consistent non-overlapping canary PR pages")
                seen.add(number)
                if _fleet_head_ref(pr, "canary PR").startswith("sync/workflows-"):
                    # Draft PRs still have age and still represent undelivered work.
                    created = _fleet_stamp(pr["created_at"])
                    if created > now:
                        raise _FleetReadError("would need canary creation timestamps before now")
                    candidates.append((created, repo, number))
    evidence = "GitHub REST; Workflows configured three-canary cohort"
    if not candidates:
        return _fleet_measured("none open (0 sync PRs across 3 canaries)", evidence)
    created, repo, number = min(candidates)
    return _fleet_measured(f"{(now - created) / 86400:.1f} days ({repo}#{number})", evidence)


def _fleet_opener_cap(runner) -> dict:
    helper = Path.home() / ".codex" / "bin" / "opener-cap-health.py"
    try:
        proc = runner(
            [sys.executable, str(helper), "--json"],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _FleetReadError(f"would need {helper} --json ({type(exc).__name__})") from exc
    if proc.returncode:
        raise _FleetReadError(f"would need successful {helper} --json (exit {proc.returncode})")
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        raise _FleetReadError(f"would need valid JSON from {helper} --json")
    if not isinstance(data, dict):
        raise _FleetReadError(f"would need a JSON object from {helper} --json")
    fields = ("total_opener_owned", "human_held_exempt_count", "coverage_exempt_count")
    if any(type(data.get(key)) is not int or data[key] < 0 for key in fields):
        raise _FleetReadError("would need opener health ownership and both exempt counts")
    # The cap is machine-local policy. No checked-in source establishes its key/value;
    # preserve the observed counts, explicitly naming the missing half of the measure.
    return _fleet_measured(
        f"{data['total_opener_owned']} owned; human-held exempt {data['human_held_exempt_count']}; "
        f"coverage exempt {data['coverage_exempt_count']}; "
        "cap unmeasured — would need opener's configured cap",
        "opener-cap-health.py --json (counts only)",
    )


CI_WALLTIME_LIMIT_S = 600  # the owner's ten-minute rule (2026-11-08)
CI_WALLTIME_WORKFLOWS = ("Gate", "CI")
CI_WALLTIME_DETAIL_RUNS = 5


def _ci_stamp(value) -> int | None:
    """A job or step timestamp, or None while it has not happened (queued, skipped)."""
    try:
        return _fleet_stamp(value)
    except _FleetReadError:
        return None


def ci_job_phases(jobs: list[dict]) -> dict | None:
    """Where the slowest job's time went: queue (created to started), tests, upload, other.

    A step counts as upload when its name says upload, as tests when it names a test, shard or
    verify step; the rest of the job's running time is other."""
    best: tuple[int, dict] | None = None
    for job in jobs:
        created = _ci_stamp(job.get("created_at"))
        started = _ci_stamp(job.get("started_at"))
        done = _ci_stamp(job.get("completed_at"))
        if created is None or started is None or done is None:
            continue
        upload = tests = 0
        for step in job.get("steps") or []:
            a, b = _ci_stamp(step.get("started_at")), _ci_stamp(step.get("completed_at"))
            if a is None or b is None:
                continue
            name = str(step.get("name") or "").lower()
            if "upload" in name:
                upload += b - a
            elif any(word in name for word in ("pytest", "test", "shard", "verify")):
                tests += b - a
        phases = {
            "queue": max(0, started - created),
            "tests": tests,
            "upload": upload,
            "other": max(0, (done - started) - tests - upload),
        }
        total = done - created
        if best is None or total > best[0]:
            dominant = max(phases, key=lambda key: phases[key])
            best = (total, {"job": job.get("name"), "total": total, "dominant": dominant, **phases})
    return best[1] if best else None


def ci_walltime(*, now: int | None = None, gh_fn=None, repos: list[str] | None = None) -> dict:
    """FYI only: completed Gate/CI runs in the last 24 h that ran past ten minutes, per repo,
    with the slowest job's time split into queue, tests, upload and other.

    Added 2026-11-11 after the owner asked why Orchestrator PR CI took half an hour: the tests
    ran ~1 minute while shard artifact uploads stalled 9-10.5 minutes and aggregate jobs queued
    12+ minutes, and nothing measured CI wall time, only local verify time. A repo whose runs
    cannot be read prints unmeasured, never zero."""
    from backlog import SUPPORTED_REPOS

    now = int(time.time()) if now is None else int(now)
    gh = gh_fn or _gh_call
    repos = list(repos or dict.fromkeys(r for r in SUPPORTED_REPOS if r != "stranske/Collab-Admin"))
    since = datetime.fromtimestamp(now - 24 * 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    import github_api_observer

    def read_repo(
        repo: str,
    ) -> tuple[int, list[tuple[int, str, dict]], str | None, int, int]:
        """One repo's timed runs, over-limit runs, read error, GitHub total, and fetched runs."""
        count = 0
        fetched = 0
        over: list[tuple[int, str, dict]] = []
        reported = 0
        try:
            listing = _fleet_json(gh, ["api", f"repos/{repo}/actions/workflows?per_page=100"])
            ids = [
                w["id"]
                for w in (listing or {}).get("workflows", [])
                if w.get("name") in CI_WALLTIME_WORKFLOWS
            ]
            for workflow_id in ids:
                page = 1
                while True:
                    runs = _fleet_json(
                        gh,
                        [
                            "api",
                            f"repos/{repo}/actions/workflows/{workflow_id}/runs"
                            f"?per_page=100&status=completed&created=>={since}&page={page}",
                        ],
                    )
                    batch = (runs or {}).get("workflow_runs", [])
                    fetched += len(batch)
                    if page == 1:
                        reported += int((runs or {}).get("total_count", len(batch)))
                    for run in batch:
                        start = _ci_stamp(run.get("run_started_at")) or _ci_stamp(
                            run.get("created_at")
                        )
                        end = _ci_stamp(run.get("updated_at"))
                        if start is None or end is None:
                            continue
                        count += 1
                        if end - start > CI_WALLTIME_LIMIT_S:
                            over.append((end - start, repo, run))
                    if len(batch) < 100:
                        break
                    page += 1
        except _FleetReadError as exc:
            return count, over, str(exc), reported, fetched
        return count, over, None, reported, fetched

    total = 0
    fetched_total = 0
    runs_total = 0
    slow: list[tuple[int, str, dict]] = []
    unreadable: dict[str, str] = {}
    # Merged in repo order, so the stable sort below breaks ties exactly as the serial loop did.
    for repo, (count, over, error, repo_total, repo_fetched) in zip(
        repos, github_api_observer.map_in_order(read_repo, repos), strict=True
    ):
        total += count
        fetched_total += repo_fetched
        runs_total += repo_total
        slow.extend(over)
        if error is not None:
            unreadable[repo] = error

    def detail(item: tuple[int, str, dict]) -> dict:
        wall, repo, run = item
        try:
            jobs = _fleet_json(
                gh,
                [
                    "api",
                    f"repos/{repo}/actions/runs/{run['id']}/attempts/"
                    f"{run.get('run_attempt') or 1}/jobs?per_page=100",
                ],
            )
            phases = ci_job_phases((jobs or {}).get("jobs", []))
        except _FleetReadError:
            phases = None
        return {
            "repo": repo,
            "workflow": run.get("name"),
            "run_id": run.get("id"),
            "minutes": round(wall / 60, 1),
            "phases": phases,
        }

    details = github_api_observer.map_in_order(
        detail, sorted(slow, key=lambda item: -item[0])[:CI_WALLTIME_DETAIL_RUNS]
    )
    return {
        "as_of": now,
        "window_hours": 24,
        "limit_minutes": CI_WALLTIME_LIMIT_S // 60,
        "runs": total,
        "runs_fetched": fetched_total,
        "runs_total": runs_total,
        "over_limit": len(slow),
        "slowest": details,
        "unreadable": unreadable,
    }


def render_ci_walltime(data: dict) -> list[str]:
    if not data:
        return []
    lines = ["## CI wall time (24 h, Gate and CI, FYI only)", ""]
    total_note = ""
    if data.get("runs_total") is not None:
        read_count = data.get("runs_fetched", data["runs"])
        total_note = f"; read {read_count} of {data['runs_total']} reported by GitHub"
    lines.append(
        f"  {data['over_limit']} of {data['runs']} completed runs over {data['limit_minutes']} min"
        + total_note
        + (
            f"; unmeasured repos: {', '.join(sorted(data['unreadable']))}"
            if data["unreadable"]
            else ""
        )
    )
    for row in data["slowest"]:
        ph = row["phases"]
        if ph:
            split = ", ".join(
                f"{k} {round(ph[k] / 60, 1)}" for k in ("queue", "tests", "upload", "other")
            )
            where = f"slowest job '{ph['job']}' {round(ph['total'] / 60, 1)} min, mostly {ph['dominant']} ({split})"
        else:
            where = "job phases unmeasured"
        lines.append(
            f"  {row['repo']} {row['workflow']} run {row['run_id']}: {row['minutes']} min -- {where}"
        )
    lines.append("")
    return lines


def fleet_delivery_measures(
    *,
    now: int | None = None,
    gh_fn=None,
    opener_runner=None,
    include_ci_walltime: bool | None = None,
    prefetch: bool | None = None,
) -> dict:
    """Five independent report-only rows. Missing facts never become invented numbers.

    Agent ownership follows backlog's explicit agent-label rule. GitHub run action and
    the machine-local opener cap have no authoritative reader in this tree; those gaps
    are printed until their required evidence exists, even when the other reads succeed.
    """
    from backlog import SUPPORTED_REPOS

    now = int(time.time()) if now is None else int(now)
    source_gh = gh_fn or _gh_call
    responses = {}

    guard = threading.Lock()
    key_locks: dict[tuple, threading.Lock] = {}

    def gh(args):
        # The two PR measures share one snapshot, including failed reads. This cache
        # lasts only this report; no persisted result can masquerade as a live read.
        # Each key is read once even when the warm-up below asks for it from two threads.
        key = tuple(args)
        with guard:
            lock = key_locks.setdefault(key, threading.Lock())
        with lock:
            if key not in responses:
                responses[key] = source_gh(args)
            return responses[key]

    repos = list(dict.fromkeys(r for r in SUPPORTED_REPOS if r != "stranske/Collab-Admin"))
    # Warm that snapshot with every repo's PR reads in flight together (2026-12-11): the readers
    # below then run exactly as before, one after another, answering from it. Flow reads a
    # superset of what merge-to-close reads (it also keeps recently opened PRs), so one warm-up
    # serves both. A repo whose read fails here fails the same way, from the cache, below.
    import github_api_observer

    def warm(repo: str) -> None:
        try:
            _fleet_pr_measures(gh, now, [repo], flow=True)
        except Exception:  # noqa: BLE001 - the reader below reports it, from the same snapshot
            pass

    # Like the CI read below: a caller that injects its own gh_fn (a replay, a test) is not read
    # from several threads unless it asks to be.
    if prefetch if prefetch is not None else gh_fn is None:
        github_api_observer.map_in_order(warm, repos)
    readers = {
        "gate_cancellations": lambda: _fleet_gate_cancellations(gh, now),
        "merge_to_close": lambda: _fleet_pr_measures(gh, now, repos, flow=False),
        "oldest_canary": lambda: _fleet_oldest_canary(gh, now),
        "opener_cap": lambda: _fleet_opener_cap(opener_runner or subprocess.run),
        "released_flow": lambda: _fleet_pr_measures(gh, now, repos, flow=True),
    }
    rows = {}
    for key, reader in readers.items():
        try:
            row = reader()
        except _FleetReadError as exc:
            row = {"value": None, "evidence_class": "unmeasured", "reason": str(exc)}
        except Exception as exc:  # noqa: BLE001 — isolate reader failures, retaining every row
            row = {
                "value": None,
                "evidence_class": "unmeasured",
                "reason": f"would need valid {key} response ({type(exc).__name__})",
            }
        rows[key] = {"name": FLEET_DELIVERY_NAMES[key], **row}
    out = {"as_of": now, "window_hours": 48, "rows": rows}
    # The CI wall-time read rides with the fleet reads (one kill switch, one stub point) but is a
    # separate key, so the five-row contract above is unchanged. A caller that injects its own
    # gh_fn (a replay) does not get live CI reads unless it asks for them.
    if include_ci_walltime if include_ci_walltime is not None else gh_fn is None:
        try:
            out["ci_walltime"] = ci_walltime(now=now, gh_fn=gh_fn)
        except Exception as exc:  # noqa: BLE001 -- an FYI section never stops the review
            out["ci_walltime"] = {"error": f"unmeasured ({type(exc).__name__})"}
    return out


def _parse_maint_68_registry_yaml(content: str) -> list[str]:
    repos: list[str] = []
    in_repos = False
    for line in content.splitlines():
        if "REGISTERED_CONSUMER_REPOS:" in line:
            in_repos = True
            continue
        if in_repos:
            if (
                line.strip()
                and not line.startswith(" ")
                and not line.startswith("-")
                and ":" in line
            ):
                break
            cleaned = line.strip().strip("-").strip().strip('"').strip("'").strip()
            if cleaned and "/" in cleaned:
                repos.append(cleaned)
    return repos


def _registered_consumer_repos(
    repos_fn: Callable[[], list[str]] | None = None,
    *,
    gh_fn: Callable[..., tuple[bool, str, str]] | None = None,
) -> tuple[list[str], str]:
    if repos_fn is not None:
        return list(repos_fn()), ""
    try:
        from consumer_sync_artifact_ingest import TEST_REGISTRY

        if TEST_REGISTRY:
            return list(TEST_REGISTRY), ""
    except Exception:  # noqa: BLE001
        pass
    gh = gh_fn or _gh_call
    ok, out, reason = gh(
        [
            "api",
            "repos/stranske/Workflows/contents/.github/workflows/maint-68-sync-consumer-repos.yml",
        ]
    )
    if ok:
        try:
            payload = json.loads(out or "{}")
            content = base64.b64decode(payload["content"]).decode("utf-8")
            repos = _parse_maint_68_registry_yaml(content)
            if repos:
                return repos, ""
        except (KeyError, json.JSONDecodeError, ValueError) as exc:
            reason = f"unmeasured: maint-68 registry parse failed ({exc})"
    if not reason:
        reason = "unmeasured: maint-68 registry fetch failed"
    # Static copy of Workflows' REGISTERED_CONSUMER_REPOS when the live YAML cannot be read.
    return list(MAINT_68_REGISTRY_FALLBACK), reason


PR_LIST_CHECKS_MAX = 100  # `gh pr list` returns at most this many checks of a pull request
_CHECK_PASSED = {"SUCCESS", "SKIPPED", "NEUTRAL"}
_CHECK_NOT_PASSED = {"FAILURE", "ERROR", "PENDING", "EXPECTED"}  # the other totals GitHub gives
_CHECK_UNFINISHED = {"QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"}


def _checks_all_green(status_check_rollup: object) -> bool | None:
    """Are all checks of this `statusCheckRollup` green? None when the reply cannot say.

    `gh pr list` and `gh pr view` return a LIST: check runs with `status` and `conclusion`, commit
    statuses with `state`. As in `gh pr checks` the newest run of a check counts; checks that share a name
    within one run (the legs of a matrix), or that started together, all count. A GraphQL reply is a
    dictionary with the total `state`. Until #2179 only the dictionary was read, so each list read "no".
    """
    if isinstance(status_check_rollup, dict):
        total = str(status_check_rollup.get("state") or "").upper()
        if total == "SUCCESS":
            return True
        green = _checks_all_green(status_check_rollup.get("contexts") or None)
        return False if green is None and total in _CHECK_NOT_PASSED else green
    if not isinstance(status_check_rollup, list) or not status_check_rollup:
        return None
    checks: dict[tuple, dict[str, list[tuple[str, str]]]] = {}
    for row in status_check_rollup:
        if not isinstance(row, dict):
            return None
        result = row.get("state")
        if result is None and "status" in row:
            status = str(row["status"] or "").upper()
            if status == "COMPLETED":
                result = row.get("conclusion")
            elif status in _CHECK_UNFINISHED:
                result = "PENDING"
        if not result:
            return None
        name = row.get("name") or row.get("context") or len(checks)
        # A queued run has no start time yet and is the newest all the same.
        started = "~" if result == "PENDING" else str(row.get("startedAt") or "")
        run = re.search(r"/actions/runs/(\d+)", str(row.get("detailsUrl") or ""))
        runs = checks.setdefault((row.get("workflowName"), name), {})
        runs.setdefault(run[1] if run else started, []).append((started, str(result).upper()))
    for runs in checks.values():
        last = max(max(rows)[0] for rows in runs.values())
        for rows in runs.values():
            if max(rows)[0] == last and any(
                result not in _CHECK_PASSED for _started, result in rows
            ):
                return False
    return True


def _pr_checks_green(repo: str, pr: dict, *, gh_fn) -> bool | None:
    """`_checks_all_green` for a `gh pr list` row. A list at the limit may be cut, so unless it already
    shows a failure the full one is read; None when that read fails."""
    rollup = pr.get("statusCheckRollup")
    green = _checks_all_green(rollup)
    if green is False or not isinstance(rollup, list) or len(rollup) < PR_LIST_CHECKS_MAX:
        return green
    ok, out, _reason = gh_fn(
        ["pr", "view", str(pr.get("number")), "--repo", repo, "--json", "statusCheckRollup"]
    )
    try:
        reply = json.loads(out) if ok else None
    except json.JSONDecodeError:
        return None
    return _checks_all_green(reply.get("statusCheckRollup")) if isinstance(reply, dict) else None


_REVIEW_THREADS_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) {"
    " repository(owner: $owner, name: $name) {"
    " pullRequest(number: $number) {"
    " reviewThreads(first: 100) { nodes { isResolved } }"
    " } } }"
)


def _unresolved_review_threads(repo: str, number: int, *, gh_fn) -> tuple[int | None, str]:
    parts = repo.split("/", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        return None, "unmeasured: invalid repo slug"
    owner, name = parts
    ok, out, reason = gh_fn(
        [
            "api",
            "graphql",
            "-f",
            f"query={_REVIEW_THREADS_QUERY}",
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-F",
            f"number={number}",
        ]
    )
    if not ok:
        return None, reason
    try:
        payload = json.loads(out or "{}")
    except json.JSONDecodeError:
        return None, "unmeasured: reviewThreads GraphQL JSON parse failed"
    data = payload.get("data") if isinstance(payload, dict) else None
    repo_node = data.get("repository") if isinstance(data, dict) else None
    pr_node = repo_node.get("pullRequest") if isinstance(repo_node, dict) else None
    review_threads = pr_node.get("reviewThreads") if isinstance(pr_node, dict) else None
    threads = review_threads.get("nodes") if isinstance(review_threads, dict) else None
    if not isinstance(threads, list):
        return None, "unmeasured: reviewThreads nodes missing"
    unresolved = sum(1 for row in threads if not (row or {}).get("isResolved"))
    return unresolved, ""


def _promote_age_days(*, now: int, gh_fn) -> dict:
    ok, out, reason = gh_fn(
        [
            "run",
            "list",
            "--repo",
            WORKFLOWS_REPO,
            "--workflow",
            MAINT_68_WORKFLOW,
            "--limit",
            str(MAINT_68_PROMOTE_LOOKBACK),
            "--json",
            "databaseId,displayTitle,conclusion,createdAt,status",
        ]
    )
    if not ok:
        return {
            "days_since_success": None,
            "last_success_at": None,
            "display_title": None,
            "measurement": reason,
        }
    try:
        runs = json.loads(out or "[]")
    except json.JSONDecodeError:
        return {
            "days_since_success": None,
            "last_success_at": None,
            "display_title": None,
            "measurement": "unmeasured: maint-68 run list JSON parse failed",
        }
    for row in runs:
        if not isinstance(row, dict):
            continue
        title = str(row.get("displayTitle") or "")
        if "promote" not in title.lower():
            continue
        if str(row.get("conclusion") or "") != "success":
            continue
        created = _parse_iso_ts(str(row.get("createdAt") or ""))
        if created is None:
            continue
        age_days = round((now - created) / 86400, 1)
        return {
            "days_since_success": age_days,
            "last_success_at": row.get("createdAt"),
            "display_title": title,
            "measurement": "measured",
            "run_id": row.get("databaseId"),
        }
    return {
        "days_since_success": None,
        "last_success_at": None,
        "display_title": None,
        "measurement": (
            f"unmeasured: no successful Maint 68 promote in last {MAINT_68_PROMOTE_LOOKBACK} runs"
        ),
    }


def _open_canaries(*, now: int, gh_fn, repos_fn) -> dict:
    repos, registry_reason = _registered_consumer_repos(repos_fn, gh_fn=gh_fn)
    used_registry_fallback = bool(registry_reason)
    if not repos:
        return {
            "open": [],
            "open_count": None,
            "drainable_count": None,
            "repos_checked": 0,
            "registry_fallback": used_registry_fallback,
            "measurement": registry_reason or "unmeasured: no registered consumer repos",
        }
    import github_api_observer

    def read_repo(repo: str) -> tuple[list[dict], list[str]]:
        """One repo's open canary rows and its read errors; repos are independent."""
        rows: list[dict] = []
        ok, out, reason = gh_fn(
            [
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--limit",
                "30",
                "--json",
                "number,headRefName,createdAt,statusCheckRollup,isDraft",
            ]
        )
        if not ok:
            return rows, [f"{repo}: {reason}"]
        try:
            prs = json.loads(out or "[]")
        except json.JSONDecodeError:
            return rows, [f"{repo}: unmeasured: pr list JSON parse failed"]
        for pr in prs:
            if not isinstance(pr, dict):
                continue
            branch = str(pr.get("headRefName") or "")
            if branch not in CANARY_BRANCHES:
                continue
            if pr.get("isDraft"):
                continue
            created = _parse_iso_ts(str(pr.get("createdAt") or ""))
            age_days = None if created is None else round((now - created) / 86400, 1)
            checks_green = _pr_checks_green(repo, pr, gh_fn=gh_fn)
            unresolved, thread_reason = _unresolved_review_threads(
                repo, int(pr["number"]), gh_fn=gh_fn
            )
            drainable = (
                checks_green is True
                and unresolved == 0
                and age_days is not None
                and thread_reason == ""
            )
            rows.append(
                {
                    "repo": repo,
                    "number": pr.get("number"),
                    "branch": branch,
                    "age_days": age_days,
                    "checks_green": checks_green,
                    "unresolved_threads": unresolved,
                    "drainable": drainable,
                    "thread_measurement": thread_reason,
                }
            )
        return rows, []

    open_rows: list[dict] = []
    repo_errors: list[str] = []
    # Merged in repo order, so the rows and errors read exactly as the serial loop's did.
    for rows, errors in github_api_observer.map_in_order(read_repo, repos):
        open_rows.extend(rows)
        repo_errors.extend(errors)
    if repo_errors and not open_rows:
        return {
            "open": [],
            "open_count": None,
            "drainable_count": None,
            "repos_checked": len(repos),
            "registry_fallback": used_registry_fallback,
            "measurement": "; ".join(repo_errors[:3]),
        }
    drainable_count = sum(1 for row in open_rows if row.get("drainable"))
    measurement = "measured"
    if registry_reason:
        measurement = f"measured with registry gap ({registry_reason})"
    if repo_errors:
        measurement = f"{measurement}; {len(repo_errors)} repo(s) unreadable"
    return {
        "open": open_rows,
        "open_count": len(open_rows),
        "drainable_count": drainable_count,
        "checks_unknown_count": sum(1 for row in open_rows if row["checks_green"] is None),
        "repos_checked": len(repos),
        "registry_fallback": used_registry_fallback,
        "measurement": measurement,
        "repo_errors": repo_errors,
    }


def _maint_82_continuation_hours(*, now: int, gh_fn) -> dict:
    ok, out, reason = gh_fn(
        [
            "run",
            "list",
            "--repo",
            WORKFLOWS_REPO,
            "--workflow",
            MAINT_82_WORKFLOW,
            "--limit",
            "15",
            "--json",
            "databaseId,conclusion,createdAt,status",
        ]
    )
    if not ok:
        return {"hours_since_dispatch": None, "measurement": reason}
    try:
        runs = json.loads(out or "[]")
    except json.JSONDecodeError:
        return {
            "hours_since_dispatch": None,
            "measurement": "unmeasured: maint-82 run list JSON parse failed",
        }
    completed = [
        row for row in runs if isinstance(row, dict) and str(row.get("status") or "") == "completed"
    ]
    if not completed:
        return {
            "hours_since_dispatch": None,
            "measurement": "unmeasured: no completed maint-82 runs in lookback",
        }
    # Log download is one call per run; budget to the newest few so the sweep stays bounded.
    for row in completed[:MAINT_82_LOG_RUN_BUDGET]:
        run_id = row.get("databaseId")
        if run_id is None:
            continue
        log_ok, log_out, log_reason = gh_fn(
            ["run", "view", str(run_id), "--repo", WORKFLOWS_REPO, "--log"],
            timeout_s=GH_TIMEOUT_S,
        )
        if not log_ok:
            return {
                "hours_since_dispatch": None,
                "measurement": (
                    f"unmeasured: maint-82 log fetch deferred (per-run download; {log_reason})"
                ),
            }
        if CONTINUATION_LOG_MARKER not in log_out:
            continue
        created = _parse_iso_ts(str(row.get("createdAt") or ""))
        if created is None:
            continue
        return {
            "hours_since_dispatch": round((now - created) / 3600, 1),
            "last_dispatch_at": row.get("createdAt"),
            "run_id": run_id,
            "measurement": "measured",
        }
    return {
        "hours_since_dispatch": None,
        "measurement": (
            f"unmeasured: no '{CONTINUATION_LOG_MARKER}' in last "
            f"{MAINT_82_LOG_RUN_BUDGET} completed maint-82 logs"
        ),
    }


def fleet_gates(
    *,
    now: int | None = None,
    gh_fn: Callable[..., tuple[bool, str, str]] | None = None,
    repos_fn: Callable[[], list[str]] | None = None,
) -> dict:
    """Report-only fleet template-delivery gate health (Maint 68 promote + sync canaries)."""
    resolved_now = int(now if now is not None else time.time())
    gh = gh_fn or _gh_call
    promote = _promote_age_days(now=resolved_now, gh_fn=gh)
    canaries = _open_canaries(now=resolved_now, gh_fn=gh, repos_fn=repos_fn)
    continuation = _maint_82_continuation_hours(now=resolved_now, gh_fn=gh)

    promote_days = promote.get("days_since_success")
    open_count = canaries.get("open_count")
    drainable_count = canaries.get("drainable_count")
    stale_canaries = [
        row
        for row in (canaries.get("open") or [])
        if isinstance(row.get("age_days"), (int, float)) and row["age_days"] > FLEET_GATE_DAYS
    ]

    suspect = False
    suspect_reason = ""
    clear_paths = ""
    if promote_days is not None and promote_days > FLEET_GATE_DAYS and stale_canaries:
        suspect = True
        suspect_reason = (
            f"template-delivery chain SUSPECT: promote stale {promote_days}d / "
            f"open canaries {open_count} (drainable {drainable_count})"
        )
        clear_paths = (
            "clears when a successful Maint 68 promote runs OR every open canary >7d merges/closes"
        )
    elif promote.get("measurement", "").startswith("unmeasured"):
        suspect_reason = promote["measurement"]
    elif canaries.get("measurement", "").startswith("unmeasured"):
        suspect_reason = canaries["measurement"]

    status = "suspect" if suspect else "ok"
    if promote.get("measurement", "").startswith("unmeasured") and open_count is None:
        status = "unknown"

    return {
        "status": status,
        "gate_horizon_days": FLEET_GATE_DAYS,
        "promote": promote,
        "canaries": canaries,
        "maint_82_continuation": continuation,
        "suspect": suspect,
        "suspect_reason": suspect_reason,
        "clear_paths": clear_paths,
        "stale_canary_count": len(stale_canaries),
    }


def _exploration_window(*, now: int | None = None) -> dict:
    """Read the hosted rate and policy-switch population, never equating unreadable with zero."""
    import feedback

    window: dict = {
        "start": "unmeasured",
        "end": "unmeasured",
        "extended": "unmeasured",
        "n_by_policy": {},
        "rate": "UNKNOWN",
        "env": os.environ.get("ORCH_EXPLORATION_RATE", "unset"),
        "switches": "UNKNOWN",
        "errors": [],
    }
    timestamp = int(time.time()) if now is None else now
    cutoff = None
    state_dir = Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))
    try:
        state = json.loads((state_dir / "exploration-window.json").read_text(encoding="utf-8"))
        start = datetime.strptime(state["start"], "%Y-%m-%d").replace(tzinfo=timezone.utc)
        end = datetime.strptime(state["end"], "%Y%m%d").strftime("%Y-%m-%d")
        if not isinstance(state["extended"], bool) or not isinstance(state["n_by_policy"], dict):
            raise ValueError("invalid exploration-window state")
        window.update(
            start=start.strftime("%Y-%m-%d"),
            end=end,
            extended="yes" if state["extended"] else "no",
            n_by_policy=state["n_by_policy"],
        )
        window["errors"].extend(state.get("errors", []))
        # New decisions share the exporter's exact snapshot boundary. Legacy state
        # has no retained instant; bound its count to this review's captured clock.
        if "decided_at" in state:
            decided_at = datetime.fromisoformat(state["decided_at"].replace("Z", "+00:00"))
            if decided_at.tzinfo is None or decided_at.utcoffset() != timezone.utc.utcoffset(
                decided_at
            ):
                raise ValueError("exploration decision instant must be UTC")
            cutoff = int(decided_at.timestamp())
        else:
            cutoff = timestamp
        if cutoff < int(start.timestamp()):
            raise ValueError("exploration decision precedes window start")
        window["as_of"] = (
            datetime.fromtimestamp(cutoff, timezone.utc).isoformat().replace("+00:00", "Z")
        )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        cutoff = None
        window["errors"].append(f"exploration window unmeasured: {exc}")
    ok, out, reason = _gh_call(
        [
            "api",
            "repos/stranske/Orchestrator/contents/config/route-weights.json?ref=exports/route-weights",
            "-H",
            "Accept: application/vnd.github.raw+json",
        ]
    )
    try:
        if not ok:
            raise ValueError(reason)
        rate = json.loads(out)["exploration"]["rate"]
        if isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= rate <= 1:
            raise ValueError("invalid exploration.rate")
        window["rate"] = rate
    except (ValueError, KeyError, TypeError) as exc:
        window["errors"].append(f"published rate: {exc}")
    try:
        if window["start"] == "unmeasured" or cutoff is None:
            raise ValueError("window start or decision instant unmeasured")
        with closing(
            sqlite3.connect(f"{feedback.DB_PATH.resolve().as_uri()}?mode=ro", uri=True)
        ) as conn:
            window["switches"] = conn.execute(
                "SELECT count(*) FROM agent_switches WHERE source='policy' "
                "AND delegation_source='route_weights_exploration' AND switched_ts>=? "
                "AND switched_ts<=?",
                (int(start.timestamp()), cutoff),
            ).fetchone()[0]
    except (sqlite3.Error, ValueError) as exc:
        window["errors"].append(f"exploration switches: {exc}")
    return window


def _exploration_gate() -> dict:
    """Keep an unreadable direct-mode evidence gate visible in the recurring review."""
    try:
        import exploration_review

        result = exploration_review.build_report(trials=20)
        status = result["status"]
        error = result.get("evidence_error")
        evidence = result.get("recorded_exploration_evidence") or {}
    except Exception as exc:  # noqa: BLE001
        status = "exploration_report_error"
        error = f"{type(exc).__name__}: {exc}"
        evidence = {}
    suspect = status in {"direct_mode_evidence_unreadable", "exploration_report_error"}
    return {
        "status": status,
        "suspect": suspect,
        "evidence_error": error,
        "arms": evidence.get("mode_counts", []),
        "window_days": evidence.get("window_days"),
        "window": _exploration_window(),
        "drainable": (
            "repair the Brain read"
            if status == "direct_mode_evidence_unreadable"
            else (
                "repair exploration report generation"
                if status == "exploration_report_error"
                else None
            )
        ),
    }


def _expiry_row(cap_id: str, cap: dict, *, now: int, acting: int | None = None) -> dict:
    blocker = capabilities.renewal_blocker(cap, now=now, acting=acting)
    usage = capabilities.usage_rate(cap, now=now)
    last = cap.get("last_invocation")
    return {
        "capability_id": cap_id,
        "status": cap.get("status"),
        "gated": bool(cap.get("gate_reason")),
        "expiry": int(cap["expiry"]),
        "expires_on": capabilities.utc_date(int(cap["expiry"])),
        # The row's own activity, so whoever decides to renew or let it go has the evidence at hand.
        "recent_invocations": usage["invocations"],
        "recent_window_days": usage["window_days"],
        "last_invocation_on": capabilities.utc_date(int(last)) if last else None,
        "renewals": sum(
            1
            for event in cap.get("event_history") or []
            if event.get("type") == capabilities.RENEWAL_EVENT
        ),
        "renewable": blocker is None,
        "blocker": blocker,
        # The renewal currency, read once per report from the monitor's rolling window.
        "acting_trailing_window": acting,
        "renew": capabilities.renew_command(cap_id),
    }


def _acting_index(now: int, ids: list[str], live: bool = True) -> dict[str, int | None] | None:
    """The monitor's rolling `acted_on` per row, read once; None when the Brain is unreadable."""
    try:
        import feedback
        import value_chain_monitor as monitor

        other = {} if live else {"page": False}
        index, _reason = monitor.acted_on_index(feedback.DB_PATH, now, ids, **other)
    except Exception:  # noqa: BLE001 — unmeasured is a word, never a zero
        return None
    if index is None:
        return None
    return {cid: (None if (val := index.get(cid, 0)) is None else int(val)) for cid in ids}


def gate_expiry(*, now: int | None = None, path=None) -> dict:
    """FYI: the ledger rows the expiry timeout retires soon, and the ones it has just retired.

    `capabilities` retires every live row whose `expiry` has passed. That retirement is the intended
    safe default, and the expiry is meant to be the moment someone asks whether the row still earns
    its place. But nothing announced the moment, and until `capabilities.renew` there was no answer
    but retirement, so a row's window closed by timeout: the decision-that-never-happened shape this
    sweep exists for. So this names each live row within GATE_EXPIRY_NOTICE_DAYS of its expiry, and
    each row its expiry retired within as many days, with the command that holds it.

    FYI ONLY. It renews nothing and raises no owner question. Unread, it changes nothing: the row
    retires at its expiry exactly as before. Every row leaves the notice on its own once the window
    passes, so nothing can pile up. `renewable` counts the rows `capabilities.renewal_blocker`
    accepts, the predicate `renew` itself enforces, so the notice never offers a drain that renew
    would refuse.
    """
    now = int(now if now is not None else time.time())
    window = GATE_EXPIRY_NOTICE_DAYS * 86400
    ledger_path = Path(path or capabilities.REG)
    report: dict = {
        "status": "ok",
        "window_days": GATE_EXPIRY_NOTICE_DAYS,
        "ttl_days": capabilities.GATED_TTL_DAYS,
        "rows_with_expiry": 0,
        "expiring": [],
        "lapsed": [],
        "retired_but_invoked": [],
        "retired_but_invoked_count": None,
        "retired_but_invoked_measurement": "unmeasured",
        "renewable": 0,
        "next_expiry": None,
    }
    # UNMEASURED IS NOT ZERO. A ledger that is missing or unreadable must not print the drained
    # line: "nothing expires" is good news, and "could not look" is not.
    if not ledger_path.exists():
        return {
            **report,
            "status": "unknown",
            "measurement": f"unmeasured: no capability ledger at {ledger_path}",
        }
    try:
        later = []
        rows_all = capabilities.load_declared(ledger_path)
        acting_index = _acting_index(now, list(rows_all), ledger_path == Path(capabilities.REG))
        for cap_id, cap in sorted(rows_all.items()):
            if not isinstance(cap, dict):
                continue
            retirement = capabilities.invoked_after_retirement(cap)
            if retirement:
                report["retired_but_invoked"].append({"capability_id": cap_id, **retirement})
            if cap.get("status") not in capabilities.NOT_LIVE_STATES:
                if cap.get("expiry") is None:
                    continue
                report["rows_with_expiry"] += 1
                if int(cap["expiry"]) - now > window:
                    later.append((int(cap["expiry"]), cap_id))
                    continue
                row = _expiry_row(cap_id, cap, now=now, acting=(acting_index or {}).get(cap_id))
                row["days_left"] = round((row["expiry"] - now) / 86400, 1)
                report["expiring"].append(row)
                continue
            retirement = capabilities.expiry_retirement(cap)
            if retirement is None or now - int(retirement.get("timestamp") or 0) > window:
                continue
            row = _expiry_row(cap_id, cap, now=now, acting=(acting_index or {}).get(cap_id))
            row["retired_on"] = capabilities.utc_date(int(retirement.get("timestamp") or 0))
            row["status_before"] = retirement.get("from")
            report["lapsed"].append(row)
    except Exception as exc:  # noqa: BLE001
        return {
            **report,
            "status": "unknown",
            "measurement": f"unmeasured: capability ledger unreadable ({type(exc).__name__}: {exc})",
            "expiring": [],
            "lapsed": [],
            "retired_but_invoked": [],
            "rows_with_expiry": 0,
        }
    report["retired_but_invoked_count"] = len(report["retired_but_invoked"])
    report["retired_but_invoked_measurement"] = "measured"
    report["expiring"].sort(key=lambda row: (row["expiry"], row["capability_id"]))
    report["renewable"] = sum(
        1 for row in report["expiring"] + report["lapsed"] if row["renewable"]
    )
    if later:
        expiry, cap_id = min(later)
        report["next_expiry"] = {
            "capability_id": cap_id,
            "expires_on": capabilities.utc_date(expiry),
            "days_left": round((expiry - now) / 86400, 1),
        }
    return report


def weekly_pacing_check(*, now=None) -> str:
    import capacity
    import pacing_usage

    return pacing_usage.report(capacity.HANDOFF, now=time.time() if now is None else now)


def capacity_shed(*, now: float | None = None, shed_dir: Path | None = None) -> dict:
    """FYI: every capacity-shed marker, what holds its seat and what clears it. Removes nothing.

    The shed gate drains itself: `capacity._shed` removes an expired marker on read, and the tick
    reads capacity on every run. A marker with no expiry has no drain but its removal. That is the
    documented way to stand a seat down by hand (`touch capacity-shed/<agent>`), and nothing ever
    said such a marker was still there: a held switch whose release depends on somebody remembering.

    Each marker is read by `capacity.shed_marker`, the reading the gate itself makes, and described
    by `capacity.shed_reason`, the sentence its seat prints. SUSPECT, by the latched-gate predicate:
    a manual or unreadable marker held past SHED_MANUAL_HORIZON_DAYS, or an expired marker still on
    disk SHED_EXPIRED_GRACE_S after its expiry, so its drain is not running. A marker for a name
    capacity reads as no seat holds nothing, and is named `inert`.

    `now` is the real clock, never the review's: expiries and file ages are real-world times, the
    same reason `stale_runners` takes no review clock.
    """
    import capacity

    now = time.time() if now is None else now
    directory = Path(shed_dir) if shed_dir is not None else capacity.SHED_DIR
    report: dict = {
        "status": "ok",
        "dir": str(directory),
        "horizon_days": SHED_MANUAL_HORIZON_DAYS,
        "markers": [],
        "suspect": 0,
    }
    try:
        entries = sorted(directory.iterdir())
    except FileNotFoundError:
        entries = []  # no marker was ever written here, and capacity reads that as no seat shed
    except OSError as exc:
        return {
            **report,
            "status": "unknown",
            "measurement": f"unmeasured: {directory} could not be listed "
            f"({type(exc).__name__}: {exc})",
        }
    for entry in entries:
        # Not a write in progress (`rate_incidents.ensure_shed` writes `.<agent>.*`, then renames),
        # nor a subdirectory such as `archive/`, unless capacity would read it as a seat's marker.
        if entry.name.startswith(".") or (
            entry.name not in capacity.AGENTS and not entry.is_file()
        ):
            continue
        marker = capacity.shed_marker(entry.name, now=now, shed_dir=directory)
        if marker is not None:  # None: removed between the listing and the read
            report["markers"].append(_shed_row(marker, entry, now=now))
    report["suspect"] = sum(1 for row in report["markers"] if row["suspect"] is not None)
    return report


def stuck_lane_targets(
    *, now: float | None = None, roots: Mapping[str, Path] | None = None
) -> dict:
    """FYI: identical decisions persisting across consecutive lane rounds.

    ``roots`` maps opener-core/closer-core to their journal directories; by default
    both live under ORCH_STATE_DIR. Only the last 200 physical lines are examined.
    A changed decision or a round without the target drains its streak. Count each
    target once per round, using its last item (the round's final decision).
    A second streak counts the rounds since the target's last effect action
    (STUCK_EFFECT_ACTIONS) and how many of them spent a judge call; rounds without a
    judgement do not reset it, because a target judged every other round with nothing
    acted is still spending judge calls for no effect. A target already reported by the
    identical-decision streak is not reported again as `judged-no-action`.
    Missing, unreadable or malformed journals are unknown, never a measured zero.
    """
    now = time.time() if now is None else now
    lanes = ("opener-core", "closer-core")
    if roots is None:
        state = Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))
        roots = {lane: state / lane for lane in lanes}
    report: dict = {
        "status": "ok",
        "rows": [],
        "suspect": 0,
        "rounds_read": dict.fromkeys(lanes),
        "exempt": {},
    }
    errors = []
    for lane in lanes:
        journal = Path(roots[lane]) / "rounds.jsonl" if lane in roots else None
        try:
            if journal is None:
                raise ValueError(f"no journal root configured for {lane}")
            # Select the physical-line window before decoding; corrupt older bytes
            # must not make an otherwise readable recent window unmeasured.
            with journal.open("rb") as stream:
                tail = deque(stream, maxlen=STUCK_JOURNAL_LINES)
            runs: dict[str, dict] = {}
            loops: dict[str, dict] = {}
            rounds_read = 0
            previous_stamp = None
            latest_stamp = 0.0
            for line in tail:
                if not line.strip():
                    continue
                round_ = json.loads(line.decode("utf-8"))
                parsed_stamp = datetime.fromisoformat(round_["ts"].replace("Z", "+00:00"))
                if parsed_stamp.tzinfo is None:
                    raise ValueError("round timestamp has no timezone")
                stamp = parsed_stamp.timestamp()
                if previous_stamp is not None and stamp < previous_stamp:
                    raise ValueError("round timestamps are out of order")
                previous_stamp = stamp
                items = round_["items"]
                if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
                    raise ValueError("round items must be a list of objects")
                if stamp > now:
                    continue
                latest_stamp = stamp
                decisions = {}
                judged: set[str] = set()
                acted: set[str] = set()
                for item in items:
                    target, action = item.get("target"), item.get("action")
                    if target is None:
                        continue  # a round-level summary names no target
                    reason, error = item.get("reason"), item.get("error")
                    if not all(isinstance(v, str) for v in (target, action)) or any(
                        value is not None and not isinstance(value, str)
                        for value in (reason, error)
                    ):
                        raise ValueError("item target, action and reason/error must be text")
                    if not target or not action:
                        raise ValueError("item target and action must not be empty")
                    phase = item.get("phase")
                    decisions[target] = (
                        action,
                        reason or error or "",
                        phase if isinstance(phase, str) else "",
                    )
                    if (
                        "judge" in item or action == "judge-failed"
                    ):  # a judge call was spent on it this round
                        judged.add(target)
                    if action in STUCK_EFFECT_ACTIONS:
                        acted.add(target)
                current, looping = {}, {}
                for target, (action, reason, phase) in decisions.items():
                    loop = loops.get(target)
                    if target not in acted:
                        looping[target] = {
                            "rounds": (loop["rounds"] if loop else 0) + 1,
                            "judged": (loop["judged"] if loop else 0) + (target in judged),
                            "since": loop["since"] if loop else stamp,
                        }
                    prior = runs.get(target)
                    if prior is not None and (prior["action"], prior["reason"]) == (
                        action,
                        reason,
                    ):
                        count, since = prior["rounds"] + 1, prior["since"]
                    else:
                        count, since = 1, stamp
                    current[target] = {
                        "lane": lane,
                        "target": target,
                        "action": action,
                        "reason": reason,
                        "rounds": count,
                        "since": since,
                        "phase": phase,
                    }
                runs, loops = current, looping
                rounds_read += 1
            report["rounds_read"][lane] = rounds_read
            for row in runs.values():
                phase = row.pop("phase")
                deliberate_hold = (
                    row["action"] in STUCK_HOLD_ACTIONS
                    or (row["action"] == "probe" and phase in STUCK_HOLD_PHASES)
                    or (
                        row["action"] in ("skip", "skip-held") and row["reason"].startswith("held:")
                    )
                )
                long_enough = (
                    row["rounds"] >= STUCK_MIN_ROUNDS
                    and latest_stamp - row["since"] >= STUCK_MIN_SPAN_S
                )
                if long_enough and deliberate_hold:
                    key = f"{lane} {row['action']}"
                    report["exempt"][key] = report["exempt"].get(key, 0) + 1
                elif long_enough:
                    report["rows"].append(
                        {
                            **row,
                            "since": datetime.fromtimestamp(row["since"], timezone.utc).isoformat(),
                        }
                    )
            named = {row["target"] for row in report["rows"] if row["lane"] == lane}
            for target, loop in loops.items():
                if (
                    loop["judged"] >= STUCK_MIN_ROUNDS
                    and latest_stamp - loop["since"] >= STUCK_MIN_SPAN_S
                    and target not in named
                ):
                    last = runs[target]
                    report["rows"].append(
                        {
                            "lane": lane,
                            "target": target,
                            "action": "judged-no-action",
                            "reason": f"judged in {loop['judged']} of {loop['rounds']} rounds and nothing acted; "
                            f"last decision: {last['action']} — {last['reason']}",
                            "rounds": loop["rounds"],
                            "since": datetime.fromtimestamp(
                                loop["since"], timezone.utc
                            ).isoformat(),
                            "judged": loop["judged"],
                        }
                    )
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            errors.append(f"{lane}: {journal} unreadable ({type(exc).__name__}: {exc})")
    report["rows"].sort(key=lambda row: (-row["rounds"], row["since"], row["lane"], row["target"]))
    report["suspect"] = len(report["rows"])
    if errors:
        report.update(status="unknown", measurement="unmeasured: " + "; ".join(errors))
    return report


def _lane_targets_in_window(
    roots: Mapping[str, Path], lanes: tuple[str, ...], *, since: float, now: float
) -> tuple[set[str], dict[str, int], list[str]]:
    """Stream complete journals and collect targets stamped in [since, now].

    Any unreadable row makes coverage unknown, including rows outside the window whose
    timestamps or contents cannot be established. No journal lines are retained.
    """
    targets: set[str] = set()
    counts: dict[str, int] = {}
    errors: list[str] = []
    for lane in lanes:
        journal = Path(roots[lane]) / "rounds.jsonl" if lane in roots else None
        try:
            if journal is None:
                raise ValueError(f"no journal root configured for {lane}")
            in_window = 0
            with journal.open("rb") as stream:
                for line in stream:
                    if not line.strip():
                        continue
                    round_ = json.loads(line.decode("utf-8"))
                    parsed = datetime.fromisoformat(round_["ts"].replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        raise ValueError("round timestamp has no timezone")
                    stamp = parsed.timestamp()
                    items = round_["items"]
                    if not isinstance(items, list) or any(not isinstance(i, dict) for i in items):
                        raise ValueError("round items must be a list of objects")
                    if stamp < since or stamp > now:
                        continue
                    in_window += 1
                    for item in items:
                        target = item.get("target")
                        if target is None:
                            continue
                        if not isinstance(target, str) or not target:
                            raise ValueError("item target must be non-empty text")
                        targets.add(target)
            counts[lane] = in_window
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            errors.append(f"{lane}: {journal} unreadable ({type(exc).__name__}: {exc})")
    return targets, counts, errors


def _unowned_open_pr_page(
    repo: str, cursor: str | None, *, gh_fn
) -> tuple[list[dict], bool, str | None]:
    """Read one deliberately small page of open PRs and normalize it for `_unowned_row`.

    `gh pr list` asks GitHub to synthesize nested commit data for every requested PR.  Its hidden
    query crossed the GraphQL node limit on Workflows.  This direct query needs only the PR head's
    one final commit, its labels, and closing-issue identities; nested connections that do not fit
    in their requested pages are retained as explicit per-PR incompleteness.
    """
    try:
        owner, name = repo.split("/", 1)
        if not owner or not name:
            raise ValueError("invalid repo slug")
    except ValueError as exc:
        raise ValueError("invalid repo slug") from exc
    args = [
        "api",
        "graphql",
        "-f",
        "query=" + _UNOWNED_OPEN_PRS_QUERY,
        "-f",
        "owner=" + owner,
        "-f",
        "name=" + name,
        "-F",
        f"pageSize={UNOWNED_PR_PAGE_SIZE}",
    ]
    if cursor is not None:
        args.extend(["-f", "after=" + cursor])
    ok, out, reason = gh_fn(args)
    if not ok:
        raise ValueError(reason or "GitHub GraphQL request failed")
    try:
        payload = json.loads(out or "{}")
        connection = payload["data"]["repository"]["pullRequests"]
        nodes = connection["nodes"]
        page_info = connection["pageInfo"]
        has_next = page_info["hasNextPage"]
    except (KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError("GitHub GraphQL PR page unreadable") from exc
    if not isinstance(nodes, list) or not isinstance(has_next, bool):
        raise ValueError("GitHub GraphQL PR page has invalid pagination")
    next_cursor = page_info.get("endCursor")
    if has_next and (not isinstance(next_cursor, str) or not next_cursor):
        raise ValueError("GitHub GraphQL PR page has no next cursor")
    if has_next and next_cursor == cursor:
        raise ValueError("GitHub GraphQL PR page cursor did not advance")

    rows: list[dict] = []
    for node in nodes:
        if not isinstance(node, dict):
            rows.append({"_unowned_error": "PR node is not an object"})
            continue
        row = dict(node)
        errors: list[str] = []
        for field in ("labels", "closingIssuesReferences"):
            connection = row.get(field)
            if not isinstance(connection, dict) or not isinstance(connection.get("nodes"), list):
                errors.append(f"{field} missing")
                row[field] = []
                continue
            row[field] = connection["nodes"]
            page_info = connection.get("pageInfo")
            if not isinstance(page_info, dict) or page_info.get("hasNextPage") is not False:
                errors.append(f"{field} pagination incomplete")
        refs = row["closingIssuesReferences"]
        normalized_refs = []
        for ref in refs:
            repository = ref.get("repository") if isinstance(ref, dict) else None
            identity = repository.get("nameWithOwner") if isinstance(repository, dict) else None
            if not isinstance(identity, str) or identity.count("/") != 1:
                errors.append("closingIssuesReferences repository identity missing")
                continue
            owner, ref_name = identity.split("/", 1)
            normalized_refs.append(
                {
                    "number": ref.get("number"),
                    "repository": {"name": ref_name, "owner": {"login": owner}},
                }
            )
        row["closingIssuesReferences"] = normalized_refs
        commits = row.get("commits")
        if not isinstance(commits, dict) or not isinstance(commits.get("nodes"), list):
            errors.append("head commit missing")
            row["commits"] = []
        else:
            normalized_commits = []
            for node in commits["nodes"]:
                commit = node.get("commit") if isinstance(node, dict) else None
                if not isinstance(commit, dict):
                    errors.append("head commit payload missing")
                    continue
                normalized_commits.append(commit)
            row["commits"] = normalized_commits
        if errors:
            row["_unowned_error"] = "; ".join(errors)
        rows.append(row)
    return rows, has_next, next_cursor if has_next else None


def unowned_open_prs(
    *,
    now: float | None = None,
    roots: Mapping[str, Path] | None = None,
    gh_fn: Callable[..., tuple[bool, str, str]] | None = None,
    repos: list[str] | None = None,
) -> dict:
    """FYI: open PRs that no lane journal has named lately and that nobody has pushed to.

    `stuck_lane_targets` sees only what a lane already decided about. A PR that no lane ever
    adopts (no issue link the closer reads, a repo outside the fleet list, a keepalive that
    stood down) never enters a journal, so it can sit for weeks with nothing reporting it.
    This section reads the same opener-core/closer-core journals for every target named in the
    last UNOWNED_WINDOW_S, lists open PRs per repo, and flags a non-draft PR when neither its
    own number nor any issue it closes was named and it has had no commit for UNOWNED_IDLE_S.

    Unreadable journals are unknown and stop the scan before any GitHub read: with no journal,
    every PR would look unowned. A repo whose list fails is named as unmeasured.
    """
    now = time.time() if now is None else now
    gh_fn = _gh_call if gh_fn is None else gh_fn
    lanes = ("opener-core", "closer-core")
    if roots is None:
        state = Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))
        roots = {lane: state / lane for lane in lanes}
    if repos is None:
        from backlog import SUPPORTED_REPOS

        repos = list(dict.fromkeys(SUPPORTED_REPOS))
    since = now - UNOWNED_WINDOW_S
    report: dict = {
        "status": "ok",
        "rows": [],
        "held": [],
        "suspect": 0,
        "repos_checked": 0,
        "window_hours": UNOWNED_WINDOW_S // 3600,
        "rounds_in_window": dict.fromkeys(lanes),
    }
    targets, counts, errors = _lane_targets_in_window(roots, lanes, since=since, now=now)
    if errors:
        report.update(
            status="unknown",
            measurement="unmeasured: " + "; ".join(errors) + " (no PR read without journals)",
        )
        return report
    report["rounds_in_window"].update(counts)
    ok, out, _reason = gh_fn(["--version"])
    report["gh_version"] = (out.splitlines() or ["unknown"])[0].strip() if ok else "unknown"
    import github_api_observer

    def read_repo(repo: str) -> tuple[list[dict], list[dict], list[str], bool]:
        """One repo's unowned and held rows, its errors, and whether any page was read."""
        rows: list[dict] = []
        held: list[dict] = []
        errors: list[str] = []
        cursor = None
        seen_numbers: set[int] = set()
        repo_read = False
        for _page in range(UNOWNED_PR_MAX_PAGES):
            try:
                prs, has_next, cursor = _unowned_open_pr_page(repo, cursor, gh_fn=gh_fn)
            except ValueError as exc:
                errors.append(f"{repo}: pr listing unreadable ({exc})")
                break
            repo_read = True
            for pr in prs:
                try:
                    number = int(pr["number"])
                    if number in seen_numbers:
                        raise ValueError("PR appeared on multiple pagination pages")
                    seen_numbers.add(number)
                    row = _unowned_row(repo, pr, targets=targets, now=now)
                except (ValueError, KeyError, TypeError, AttributeError) as exc:
                    label = f"#{pr.get('number')}" if isinstance(pr, dict) else "entry"
                    errors.append(f"{repo}{label}: unreadable ({type(exc).__name__}: {exc})")
                    continue
                if row is not None:
                    (held if row["held_by"] else rows).append(row)
            if not has_next:
                break
        else:
            errors.append(
                f"{repo}: listing exceeded {UNOWNED_PR_MAX_PAGES} pages of "
                f"{UNOWNED_PR_PAGE_SIZE} PRs, so coverage is incomplete"
            )
        return rows, held, errors, repo_read

    repo_errors: list[str] = []
    # Merged in repo order; the rows are sorted below in any case.
    for rows, held, errors, repo_read in github_api_observer.map_in_order(read_repo, repos):
        report["rows"].extend(rows)
        report["held"].extend(held)
        repo_errors.extend(errors)
        if repo_read:
            report["repos_checked"] += 1
    for key in ("rows", "held"):
        report[key].sort(key=lambda row: (-row["idle_days"], row["repo"], row["number"]))
    report["suspect"] = len(report["rows"])
    if repo_errors:
        report.update(status="unknown", measurement="unmeasured: " + "; ".join(repo_errors))
    return report


def _unowned_row(repo: str, pr: dict, *, targets: set[str], now: float) -> dict | None:
    """One open PR as a row, or None when a lane owns it, it is a draft, or it is not idle.

    Raises for a record that lacks the evidence a verdict needs (labels, closing links, a
    complete commit list with a readable newest date), so the caller reports it unmeasured
    instead of reading missing evidence as idle and unheld.
    """
    if not isinstance(pr, dict):
        raise TypeError("pr entry is not an object")
    if error := pr.get("_unowned_error"):
        raise ValueError(str(error))
    number = int(pr["number"])
    branch = str(pr.get("headRefName") or "")
    if pr.get("isDraft") or branch.startswith("sync/workflows"):
        return None  # drafts are not ready; sync branches are Maint 71's (canary section)
    created = _parse_iso_ts(str(pr.get("createdAt") or ""))
    if created is None:
        raise ValueError(f"#{number} has no readable createdAt")
    if branch.startswith("dependabot/") and now - created < UNOWNED_DEPENDABOT_GRACE_S:
        return None
    refs, labels_raw, commits = (
        pr["closingIssuesReferences"],
        pr["labels"],
        pr["commits"],
    )
    if not all(isinstance(value, list) for value in (refs, labels_raw, commits)):
        raise TypeError("closingIssuesReferences, labels and commits must be lists")
    linked = [f"{repo}#{number}"]
    for ref in refs:
        owner_repo = repo
        repository = ref.get("repository") or {}
        name = repository.get("name")
        login = (repository.get("owner") or {}).get("login")
        if name and login:
            owner_repo = f"{login}/{name}"
        linked.append(f"{owner_repo}#{int(ref['number'])}")
    if any(target in targets for target in linked):
        return None
    if not commits:
        raise ValueError("no commits listed")
    head = str(pr.get("headRefOid") or "")
    if not head or str(commits[-1].get("oid") or "") != head:
        raise ValueError("the last listed commit is not the PR head, so the newest push is unknown")
    last_push = _parse_iso_ts(str(commits[-1].get("committedDate") or ""))
    if last_push is None:
        raise ValueError("newest commit has no readable committedDate")
    idle_since = max(created, last_push)
    if now - idle_since < UNOWNED_IDLE_S:
        return None
    labels = {str(label["name"]) for label in labels_raw}
    return {
        "repo": repo,
        "number": number,
        "branch": branch,
        "idle_days": round((now - idle_since) / 86400, 1),
        "closes": linked[1:],
        "route_labels": [label for label in UNOWNED_ROUTE_LABELS if label in labels],
        "held_by": sorted(labels & UNOWNED_HOLD_LABELS),
    }


def _shed_row(marker: dict, entry: Path, *, now: float) -> dict:
    import capacity

    since = marker["created_at"]
    if since is None:
        try:
            since = entry.stat().st_mtime
        except OSError:
            since = None
    row = {
        "agent": marker["agent"],
        "state": marker["state"],
        "read_by_capacity": marker["agent"] in capacity.AGENTS,
        "expires_at": marker["expires_at"],
        "incident_id": marker["incident_id"],
        "category": marker["category"],
        "age_days": None if since is None else round((now - since) / 86400, 1),
        "reason": capacity.shed_reason(marker),
        "suspect": None,
    }
    age = row["age_days"]
    if not row["read_by_capacity"]:
        return row
    if marker.get("hold") == "billing_probe":
        # Drained by the daily probe, not by hand: suspect only when the probe has stopped running.
        due = marker.get("probe_after")
        if due is not None and now - due > 2 * 86400:
            row["suspect"] = (
                f"billing hold whose probe was due {capacity.utc_stamp(due)} and has not run since; "
                "capacity.py's hourly run probes it (ORCH_BILLING_PROBE)"
            )
    elif marker["state"] in ("manual", "unreadable") and age is not None:
        if age > SHED_MANUAL_HORIZON_DAYS:
            row["suspect"] = (
                f"held by hand for {age}d, past the {SHED_MANUAL_HORIZON_DAYS}d horizon; nothing "
                "clears it but removing it"
            )
    elif marker["state"] == "expired" and now - marker["expires_at"] > SHED_EXPIRED_GRACE_S:
        row["suspect"] = (
            f"expired {capacity.utc_stamp(marker['expires_at'])} and still on disk: a capacity "
            "read removes an expired marker, so none has run since or the removal fails"
        )
    return row


WORKTREE_GIT_LATEST = 3  # how many distinct worktrees the line names
GC_SKIP_MARK = " lane-worktree-gc skip-git "


def _gc_log_path() -> Path:
    """The lane GC's log, as `~/.codex/bin/lane-worktree-gc.sh` resolves it (LANE_GC_LOG)."""
    explicit = os.environ.get("LANE_GC_LOG")
    if explicit:
        return Path(explicit)
    handoff = os.environ.get("HANDOFF_DIR") or str(Path.home() / ".codex" / "handoff")
    return Path(handoff) / "lane-worktree-gc.log"


def _latest_distinct(rows: list[tuple[int, str]]) -> list[str]:
    out: list[str] = []
    for _ts, name in sorted(rows, reverse=True):
        if name not in out:
            out.append(name)
        if len(out) == WORKTREE_GIT_LATEST:
            break
    return out


def worktree_git_refusals(
    *, now: float | None = None, log_path: Path | None = None, gc_log: Path | None = None
) -> dict:
    """FYI: how often the tool refused to run git in a worktree whose pointer files disagree.

    Two writers, one count each. `worktree_git.run` appends a JSON row per refusal
    (`worktree_git.refusal_log_path`); `lane-worktree-gc.sh` writes a `skip-git` line to its log
    when a removed worktree's `.git` names a canonical outside the known homes. Neither is a gate
    and nothing here clears anything: a refusal is cleared by re-provisioning that worktree, a GC
    skip needs nothing (the directory was removed anyway).

    Absent and unreadable are different answers. The refusal log is created by the first refusal,
    so its absence is a measured zero ("never recorded"); a log that exists but cannot be read is
    `unknown`. The GC log exists wherever the GC has run, so its absence is `unmeasured`.
    `now` is the real clock, never the review's: these are real-world times.
    """
    import worktree_git

    now = time.time() if now is None else now
    since = now - REVIEW_DAYS * 86400
    path = Path(log_path) if log_path is not None else worktree_git.refusal_log_path()
    refusals: dict = {"path": str(path), "count": 0, "latest": [], "malformed": 0}
    rows: list[tuple[int, str]] = []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
        refusals["status"] = "ok"
    except FileNotFoundError:
        text = ""
        refusals["status"] = "never_recorded"
    except OSError as exc:
        text = ""
        refusals["status"] = "unknown"
        refusals["reason"] = f"{type(exc).__name__}: {exc}"
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
            ts, worktree = row["ts"], str(row["worktree"])
            if type(ts) is not int:
                raise TypeError("ts")
        except (ValueError, KeyError, TypeError):
            refusals["malformed"] += 1
            continue
        if since <= ts <= now + 300:
            rows.append((ts, worktree))
    refusals["count"] = len(rows)
    refusals["latest"] = _latest_distinct(rows)

    gpath = Path(gc_log) if gc_log is not None else _gc_log_path()
    skips: dict = {"path": str(gpath), "count": 0, "latest": []}
    srows: list[tuple[int, str]] = []
    try:
        gtext = gpath.read_text(encoding="utf-8", errors="replace")
        skips["status"] = "ok"
    except FileNotFoundError:
        gtext = ""
        skips["status"] = "unmeasured"
        skips["reason"] = "no GC log at this path"
    except OSError as exc:
        gtext = ""
        skips["status"] = "unmeasured"
        skips["reason"] = f"{type(exc).__name__}: {exc}"
    for line in gtext.splitlines():
        if GC_SKIP_MARK not in line:
            continue
        stamp, _, rest = line.partition(GC_SKIP_MARK)
        try:
            ts = int(
                datetime.strptime(stamp.strip(), "%Y-%m-%dT%H:%M:%SZ")
                .replace(tzinfo=timezone.utc)
                .timestamp()
            )
        except ValueError:
            continue
        worktree = rest.partition(" reason=")[0].removeprefix("worktree=")
        if since <= ts <= now + 300:
            srows.append((ts, worktree))
    skips["count"] = len(srows)
    skips["latest"] = _latest_distinct(srows)
    return {"window_days": REVIEW_DAYS, "refusals": refusals, "gc_skips": skips}


def format_worktree_git_refusals(section: dict) -> list[str]:
    """Always prints both numbers, so a zero is a statement rather than a missing line."""
    days = section.get("window_days", REVIEW_DAYS)
    lines = ["## Worktree git guard (FYI only; nothing here clears a refusal)", ""]
    ref = section.get("refusals", {})
    if ref.get("status") == "unknown":
        lines.append(
            f"  worktree-git refusals: NOT MEASURED — {ref['path']} unreadable ({ref.get('reason')})"
        )
    else:
        line = f"  worktree-git refusals: {ref.get('count', 0)} in {days}d"
        if ref.get("latest"):
            line += f" (latest: {', '.join(ref['latest'])})"
        elif ref.get("status") == "never_recorded":
            line += f" (no refusal ever recorded at {ref['path']})"
        if ref.get("malformed"):
            line += f"; {ref['malformed']} malformed row(s) not counted"
        lines.append(line)
        if ref.get("count"):
            lines.append(
                "    clear: remove each named worktree and re-provision it; nothing else does"
            )
    gc = section.get("gc_skips", {})
    if gc.get("status") != "ok":
        lines.append(
            f"  lane-worktree-gc pointer skips: NOT MEASURED — {gc.get('path')} "
            f"({gc.get('reason', 'unreadable')})"
        )
    else:
        line = f"  lane-worktree-gc pointer skips: {gc.get('count', 0)} in {days}d"
        if gc.get("latest"):
            line += f" (latest: {', '.join(gc['latest'])})"
        lines.append(line)
    return lines + [""]


def credential_exposure(*, now: float | None = None) -> dict:
    """FYI: the files under the dispatch-log and agent-runtime directories that hold a credential.

    Edits and deletes nothing (`credential_redaction.exposure_report`). The two directories are
    read from `dispatcher`, the module that writes the first and provisions the second, so this
    section cannot drift from where agent output actually lands. Weekly, from the CLI alone: the
    scan reads every file there through rg, about half a minute on the owner's machine, which a
    test calling `review()` must not pay.
    """
    import credential_redaction
    import dispatcher

    try:
        return credential_redaction.exposure_report(
            {
                "dispatch-logs": dispatcher.DISPATCH_LOG_DIR,
                "agent-runtime": dispatcher.AGENT_RUNTIME_DIR,
            },
            now=now,
            window_days=REVIEW_DAYS,
        )
    except Exception as exc:  # noqa: BLE001 — the weekly artifact keeps its other sections
        return {"status": "unmeasured", "reason": f"exposure scan failed: {type(exc).__name__}"}


# The gate fields an ON-but-idle bootstrap row carries: what is measured and what is still needed.
_BOOTSTRAP_GATE_KEYS = (
    "synced_role_outcomes",
    "synced_needed",
    "linked_disagreements",
    "disagreements_needed",
    "bootstrap_needed",
)


def _redirect_bootstrap_inputs() -> dict[str, Path]:
    """The files the bootstrap's drain is read from, each resolved by the module that owns it.

    The three `redirect_apply.status` reads: the redirect corpus (the gate's deficits, and what was
    already judged or applied), the supervisor's stage-2 plan (its CURRENT candidates, so the
    drainable population) and its report directory (counted, never judged). Resolved here and passed
    explicitly, so the row names what it read and a test can point all three at a sandbox.
    """
    import keepalive_supervisor
    import redirect_apply
    import redirect_shadow

    return {
        "corpus_path": Path(redirect_shadow.CORPUS_PATH),
        "plan_path": redirect_apply.default_stage2_plan_path(),
        "report_dir": Path(keepalive_supervisor.DEFAULT_STAGE2_REPORT_DIR),
    }


def _redirect_bootstrap_drain(env: Mapping[str, str], *, now: int) -> dict:
    """The bootstrap's Stage-2 deficits beside its drainable count, from `redirect_apply.status`.

    `status()` owns that pair, so nothing is composed here: the deficits are its gate, and the
    drainable count is its free screen of the supervisor's CURRENT candidates, which runs no role and
    spends no offload. Every input is explicit and only read: the files from
    `_redirect_bootstrap_inputs`; the `env` that just read this switch as ON, so status never
    re-resolves the flag by executing the tick's prologue; and `link_preview=False`, which skips its
    one Brain read, because that opens a connection that runs the schema script and commits, and this
    row does not use what it reads.

    `drainable` is an int, and 0 is a measurement; None means the candidate population could not be
    read, and `reason` says why. A read that fails is REPORTED, never raised: the switch is ON and
    idle either way, so its row is raised either way, and only the drain goes unmeasured.
    """
    drain: dict = {"source": "redirect_apply.status", "inputs": {}}
    try:
        import redirect_apply

        inputs = _redirect_bootstrap_inputs()
        drain["inputs"] = {name: str(value) for name, value in inputs.items()}
        out = redirect_apply.status(
            inputs["corpus_path"],
            env=dict(env),
            report_dir=inputs["report_dir"],
            plan_path=inputs["plan_path"],
            now=now,
            link_preview=False,
        )
        population = out.get("drainable_population") or {}
        drain.update(
            gate={key: out["gate"][key] for key in _BOOTSTRAP_GATE_KEYS},
            drainable=out["drainable"],
            current_candidates=out["current_candidates"],
            population=str(population.get("status") or "unknown"),
            reason=str(population.get("reason") or ""),
        )
    except Exception as exc:  # noqa: BLE001
        drain.update(
            gate=None,
            drainable=None,
            current_candidates=None,
            population="unmeasured",
            reason=f"redirect_apply.status raised {type(exc).__name__}: {exc}"[:240],
        )
    drain["summary"] = _bootstrap_drain_summary(drain)
    return drain


def _bootstrap_drain_summary(drain: dict) -> str:
    """The drain in one sentence, which the report and the owner question both print.

    Every state has its own words, because only some of them are good news: a measured zero (the
    deadlock), a positive count (the apply step could act), an unknown population, a finished gate,
    and a read that failed. None and 0 must never print alike.
    """
    gate = drain.get("gate")
    if not gate:
        return f"drain UNMEASURED — {drain.get('reason') or 'no reason recorded'}"
    if not gate.get("bootstrap_needed"):
        return (
            "FINISHED — the Stage-2 deficits are closed (synced_role_outcomes "
            f"{gate.get('synced_role_outcomes')}, linked_disagreements "
            f"{gate.get('linked_disagreements')}), so the bootstrap has disarmed itself and idle "
            "is its end state: the switch can go off"
        )
    needed = (gate.get("synced_needed"), gate.get("disagreements_needed"))
    deficits = (
        f"Stage-2 deficits {needed[0]}/{needed[1]} (needs {needed[0]} more synced_role_outcomes "
        f"and {needed[1]} more linked_disagreements)"
    )
    drainable = drain.get("drainable")
    if drainable is None:
        reason = drain.get("reason") or "the candidate population was not read"
        return f"{deficits}, drainable UNKNOWN — {reason}"
    current = drain.get("current_candidates")
    if drainable == 0:
        return (
            f"{deficits}, drainable 0 of {current} current candidate(s) — nothing current can "
            "drain them: a deadlock, not patience"
        )
    # `--screen` in text mode prints only the candidates that FAIL the screen; the JSON lists every
    # candidate, so it is the one form that names the ones this count is about.
    return (
        f"{deficits}, drainable {drainable} of {current} current candidate(s) — they pass the free "
        "screen and none was authorised; `redirect_apply.py --screen --json` lists them "
        "(passes_screen: true)"
    )


# flag -> the reader of that switch's DRAINABLE quantity, run only for its ON-but-idle row.
#
# "ON, idle" reads as patience; "ON, deficits 5/3, drainable 0" is a deadlock. Only the second is a
# diagnosis, so a switch whose owner can say what would drain its gate carries that count beside the
# idleness: the runtime rule, blocking and drainable quantity in one place. A reader must keep
# `switch_states` as cheap as its docstring promises (local reads only: no gh, no heartbeat, no
# write) and must report a failure rather than raise it.
SWITCH_DRAIN: dict[str, Callable[..., dict]] = {
    "ORCH_REDIRECT_APPLY_BOOTSTRAP": _redirect_bootstrap_drain,
}


def env_as_the_tick_sees_it() -> tuple[dict[str, str], dict[str, str]]:
    """Each reviewed switch's value as THE TICK sees it, and where each value came from.

    For a reader OUTSIDE the tick. orchestrate.sh exports some switches ON by default, so a process
    reading only its own environment sees them unset, and so off, while every tick has them on: an
    interactive run listed ORCH_REDIRECT_APPLY_BOOTSTRAP under "held off, a decision waiting to be
    made" and a re-offer echoed it as `gate_state: off` while the tick had it armed. This resolves
    each mapped switch with `capability_recurrence_check.as_the_tick_sees_it`, the one resolver that
    EXECUTES the prologue, conditionals included, and names every source. A value this process sets
    meets what it would meet in a real tick: kept when non-empty, replaced by the default when empty,
    and overridden where a prologue conditional says so.

    It runs bash, so a CLI entry point calls it and `switch_states()` never does: that read must stay
    cheap, and a library or test caller must never execute orchestrate.sh. The tick does not call it
    either, because its environment already IS the tick's (`main --env process`).

    Returns `(env, sources)`: the values that are set, and one source per mapped switch.
    """
    import capability_recurrence_check as rc

    env: dict[str, str] = {}
    sources: dict[str, str] = {}
    for flag in sorted(SWITCH_CAPABILITY):
        value, sources[flag] = rc.as_the_tick_sees_it(flag)
        if value is not None:
            env[flag] = value
    return env, sources


def _not_live_capabilities(path=None) -> tuple[set[str], str | None]:
    """Capabilities the declared ledger holds retired or superseded, and why it could not be read.

    Unreadable reads as "none retired", so every OFF switch is still raised: the review fails toward
    motion, never toward silence. The second value names the failure (None when the ledger was read),
    so the report can say the retirement evidence was unavailable instead of hiding it. A malformed
    ledger counts as unreadable: a non-object payload (`capabilities._checked_ledger` raises
    ValueError), or a row that is not a mapping, which reconciliation or this reader would trip on.
    """
    try:
        ledger = capabilities.load_declared(path or capabilities.REG)
        bad = sorted(str(cid) for cid, cap in ledger.items() if not isinstance(cap, Mapping))
        if bad:
            raise ValueError(f"capability ledger rows are not objects: {', '.join(bad[:5])}")
        # Inside the `try`: an unhashable status (a list, an object) raises TypeError here.
        not_live = {
            cid for cid, cap in ledger.items() if cap.get("status") in capabilities.NOT_LIVE_STATES
        }
    except (OSError, ValueError, AttributeError, TypeError) as exc:
        return set(), f"{type(exc).__name__}: {exc}"
    return not_live, None


# A switch that selects a MODE is never empty or "0": this value selects its baseline, so the mapped
# capability is off. Read as ON, a retired picker would be asked about once it had been idle a window.
OFF_VALUES = {"ORCH_EXPLORATION_MODE": ("epsilon-greedy",)}


def switch_states(
    *,
    now: int | None = None,
    env: Mapping[str, str] | None = None,
    path=None,
    sources: Mapping[str, str] | None = None,
) -> dict:
    """The switch rows alone: each `SWITCH_CAPABILITY` flag that is held off or on but idle.

    `review()` is a SWEEP. Beside these rows it runs `fleet_gates` (live `gh` calls: one PR listing
    per consumer repo, one GraphQL review-thread query per open canary), `mirror_drift` (git),
    `stale_runners` (ps), the exploration gate (a Brain read) and a heartbeat. A consumer
    that needs only which flag holds which capability must not pay for any of that, and must not be
    able to reach GitHub: `capability_propensity.declared_facts` called `review()` twice per lookup
    to echo a gate, so one `offer-improvements` pass ran the whole sweep twice for every bound
    capability, and the propensity selftest ran it against real GitHub. This is the part of the
    review such a consumer needs, and it lives HERE so the flag -> capability mapping, and the
    on/off/idle reading of it, still have exactly one owner.

    An ON-but-idle row may also carry its switch's `drain` (`SWITCH_DRAIN`): what could clear the
    gate behind the idle switch, beside what blocks it. It is read only for a switch already ON and
    idle, from local files and read-only, so still no gh, no heartbeat and no Brain; a consumer whose
    environment holds the switch off pays nothing for it.

    Every row carries the switch's `value` (None when unset) and its `value_source`, in
    `capability_recurrence_check.as_the_tick_sees_it`'s vocabulary. `sources` supplies them, as
    `env_as_the_tick_sees_it()` returns them. Without it, a value from a passed `env` is `explicit`,
    and a read of this process's environment is `ambient` where the switch is set and
    `tick-unconsulted` where it is not: the tick may well set it, and nothing here asked. That is
    the label that keeps "unset in this process" from reading as a measured off, and it is all this
    function does about the tick: resolving it runs bash.
    """
    import capability_recurrence_check as rc

    now = int(now if now is not None else time.time())
    explicit = env is not None
    env = os.environ if env is None else env
    window = REVIEW_DAYS * 86400
    due, quiet = [], []
    not_live: set[str] | None = None  # read once, and only when a switch is OFF
    ledger_error: str | None = None

    for flag, cap_id in sorted(SWITCH_CAPABILITY.items()):
        value = env.get(flag)
        on = bool(value) and value != "0" and value not in OFF_VALUES.get(flag, ())
        if sources is not None and flag in sources:
            source = str(sources[flag])
        elif explicit:
            source = "explicit"
        else:
            source = "ambient" if value is not None else rc.TICK_UNCONSULTED
        criterion = rc.SWITCH_ON_CRITERIA.get(flag)

        if not on:
            # OFF and its capability RETIRED: the switch is decided, not "a decision waiting to be
            # made". ORCH_REDIRECT_APPLY_BOOTSTRAP is the case (retired 2026-11-28): raising it
            # weekly with its old switch-on criterion would ask the owner to re-arm a retired step.
            # An ON switch of a retired capability is still reported below while it is idle; one that
            # runs is the firing monitor's `retired_but_invoked`, which files the repair issue.
            if not_live is None:
                not_live, ledger_error = _not_live_capabilities(path)
                if ledger_error:
                    print(
                        f"switch_review: ledger unreadable, retired switches raised as OFF "
                        f"({ledger_error})",
                        file=sys.stderr,
                    )
            if cap_id in not_live:
                continue
            # OFF: raise only when a criterion exists, so an unconditioned switch is not nagged
            # about forever. An unconditioned switch is a documentation gap, reported separately.
            if rc.tick_value_unknown(source):
                # UNKNOWN IS NOT OFF. Off is this process's reading, and the tick's could differ.
                reason = (
                    "reads OFF in this process only: the tick's value is UNKNOWN (its "
                    "value_source says why), so whether the tick holds it off is not known"
                )
            elif criterion:
                reason = (
                    "held off; a machine-checkable precondition is recorded, so this is a "
                    "decision waiting to be made"
                )
            else:
                reason = "held off with NO recorded switch-on criterion"
            due.append(
                {
                    "flag": flag,
                    "capability": cap_id,
                    "state": "off",
                    "value": value,
                    "value_source": source,
                    "criterion": criterion,
                    "reason": reason,
                    "has_criterion": bool(criterion),
                }
            )
            continue

        # ON but silent for the whole window: enabling it changed nothing observable. A consult
        # trial is not the switch's capability doing anything (`_invocation_evidence`).
        evidence = _invocation_evidence(cap_id, now=now, path=path)
        last = evidence["last"]
        if last == 0 or (now - last) > window:
            row: dict = {
                "flag": flag,
                "capability": cap_id,
                "state": "on",
                "value": value,
                "value_source": source,
                "idle_days": _age_days(last, now),
                "trials_excluded": evidence["trials_excluded"],
                "newest_trial_days": evidence["newest_trial_days"],
                "no_event_days": evidence["no_event_days"],
                "reason": (
                    f"ON but {cap_id} recorded no invocation outside consult trials in the last "
                    f"{REVIEW_DAYS}d — an enabled switch that dispatches nothing is "
                    "indistinguishable from one left off"
                ),
            }
            reader = SWITCH_DRAIN.get(flag)
            if reader is not None:
                row["drain"] = reader(env, now=now)
            quiet.append(row)
    out: dict = {"held_off": due, "on_but_idle": quiet}
    if ledger_error:
        # Named, never swallowed: every OFF switch above was raised because retirement could not be
        # read, so a retired switch in `held_off` is this failure, not a decision to re-arm it.
        out["ledger_unreadable"] = ledger_error
    return out


def firing_regressions(*, now: int, path=None, state_dir: Path | None = None) -> dict:
    """Consume the weekly firing report without running or recording the monitor.

    Re-read the ledger and cadence files: a historical alarm must not claim the
    heartbeat is still silent after a repair. No finding is cleared or acted on.
    """
    import capability_firing_monitor as firing

    root = (
        state_dir
        if state_dir is not None
        else Path(os.environ.get("ORCH_STATE_DIR", str(Path.home() / ".codex/orchestrator")))
    )
    report_path = root / "capability-firing-monitor.json"
    try:
        report = json.loads(report_path.read_text())
        if not isinstance(report, dict) or not isinstance(report.get("generated_at"), int):
            raise ValueError("missing integer generated_at")
        findings: dict[str, list[str]] = {}
        for kind in ("regressed", "overdue"):
            values = report[kind]
            if not isinstance(values, list):
                raise ValueError(f"{kind} is not a list")
            for row in values:
                cap_id = row["capability_id"]
                if not isinstance(cap_id, str) or not cap_id:
                    raise ValueError("missing capability_id")
                findings.setdefault(cap_id, []).append(kind)
        ledger = capabilities.load_declared(path or capabilities.REG)
        rows = []
        for cap_id, kinds in sorted(findings.items()):
            cap = ledger.get(cap_id)
            last = int(cap.get("last_invocation") or 0) if cap is not None else None
            steps = firing.step_evidence(cap_id, now=now, state_dir=root)
            rows.append(
                {
                    "capability_id": cap_id,
                    "findings": kinds,
                    "last_heartbeat": last,
                    "step_evidence": steps,
                }
            )
        return {
            "status": "ok",
            "report_path": str(report_path),
            "generated_at": report["generated_at"],
            "rows": rows,
        }
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {
            "status": "unknown",
            "report_path": str(report_path),
            "reason": str(exc),
            "rows": [],
        }


def _firing_lines(section: dict) -> list[str]:
    """Render heartbeat and step times independently; absent evidence stays unknown."""

    def date(value):
        return datetime.fromtimestamp(value, timezone.utc).isoformat() if value else "never"

    lines = ["## Firing regressions and overdue steps", ""]
    if section.get("status") != "ok":
        return lines + [f"  UNKNOWN — {section.get('reason')}", ""]
    lines.append(f"  monitor snapshot: {date(section['generated_at'])}")
    for row in section["rows"]:
        last = row["last_heartbeat"]
        lines.append(f"  {row['capability_id']}: {', '.join(row['findings'])}")
        lines.append(
            f"      ledger last heartbeat: {date(last) if last is not None else 'UNKNOWN'}"
        )
        if last and last > section["generated_at"]:
            lines.append(
                "      heartbeat recorded since monitor snapshot; finding retained as history"
            )
        for step in row["step_evidence"]:
            stamp, age = step["stamp_mtime"], step["stamp_age_seconds"]
            if stamp is None:
                phrase = f"step last ran UNKNOWN ({step['stamp_error'] or 'no stamp declared'})"
            elif age < 0:
                phrase = f"step last ran UNKNOWN (future stamp {date(stamp)})"
            elif last is not None and stamp > (last or 0) and age <= step["stale_after_seconds"]:
                phrase = f"heartbeat silent, step ran {date(stamp)}"
            else:
                phrase = f"step last ran {date(stamp)}"
            lines.append(f"      {step['step']}: {phrase}; stamp age seconds={age}")
            lines.append(
                f"      artifact mtime: {date(step['artifact_mtime']) if step['artifact_mtime'] is not None else 'UNKNOWN'}"
                f"; {step['artifact_path'] or 'no artifact declared'}"
            )
            if step.get("gate"):
                lines.append(f"      enclosing-step evidence only; {step['gate']}")
        if not row["step_evidence"]:
            lines.append("      step last ran UNKNOWN (no declared cadence carrier)")
    return lines + [""]


def adversarial_shape_population(*, state_dir: Path | None = None, now: int | None = None) -> dict:
    """Read the fleet counter's exact population, never infer risk from its top-three classes."""
    import adversarial
    import fleet_shapes

    root = state_dir or fleet_shapes.default_state_dir()
    now = int(time.time()) if now is None else now
    report_path = root / "fleet-shapes.json"
    try:
        payload = json.loads(report_path.read_text())
        section = dict(payload["adversarial_shape"])
        stamp = payload["generated_at"]
        if type(stamp) is not int or not 0 <= now - stamp <= 2 * 86400:
            raise ValueError("fleet-shapes population is stale or future-dated")
        if section.get("rule") != adversarial.shape_rule_id():
            raise ValueError("fleet-shapes population was measured under a different shape rule")
        for key in ("shape_candidates", "label_candidates", "population", "unknown"):
            if type(section.get(key)) is not int or section[key] < 0:
                raise ValueError(f"invalid {key}")
        if section["population"] != payload["counts"]["prs"]:
            raise ValueError("population disagrees with fleet-shapes PR count")
        if any(
            section[k] > section["population"]
            for k in ("shape_candidates", "label_candidates", "unknown")
        ):
            raise ValueError("candidate count exceeds population")
        if section.get("status") not in {"ok", "partial"} or (section["status"] == "ok") != (
            section["unknown"] == 0
        ):
            raise ValueError("measurement status disagrees with unknown count")
        return {**section, "report_path": str(report_path), "generated_at": stamp}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return {"status": "unknown", "report_path": str(report_path), "reason": str(exc)}


def adversarial_shape_line(section: dict) -> str:
    if section.get("status") not in {"ok", "partial"}:
        return f"adversarial-review: high-stakes candidates unmeasured ({section.get('reason', 'missing population')})"
    line = (
        f"adversarial-review: high-stakes candidates {section['shape_candidates']} of "
        f"{section['population']} merged PRs (shape rule), {section['label_candidates']} by label"
    )
    if section["unknown"]:
        line += f"; {section['unknown']} PRs unmeasured (counts are lower bounds)"
    return line


def capability_admission_section(*, now: int, path=None, gh=None) -> dict:
    """`capability_admission.report` on the live ledger, reduced to what a reader needs: which rows
    it judged and which of the enforced ones block. An error is recorded with `judged` None
    (unmeasured), never an empty list (judged nothing). Kill switch: ORCH_SWITCH_REVIEW_ADMISSION=0
    (the test suite sets it, since each run reads the whole ledger for about 20 seconds)."""
    if os.environ.get("ORCH_SWITCH_REVIEW_ADMISSION", "1") == "0":
        return {"generated_at": now, "judged": None, "skipped": "ORCH_SWITCH_REVIEW_ADMISSION=0"}
    try:
        import capability_admission

        rep = capability_admission.report(path=path)
        import admission_catches

        catch_error = None
        try:
            if (
                gh is not None
            ):  # the weekly review's own call; every other reader takes the kept answers
                admission_catches.scan(gh, now=now)
        except Exception as exc:  # noqa: BLE001 - the kept answers still stand; the gap is named
            catch_error = f"{type(exc).__name__}: {exc}"[:200]
        return {
            "generated_at": now,
            "catches": admission_catches.catches(admission_catches.DECIDED_AT, now),
            "catch_error": catch_error,
            "judged": [row["capability_id"] for row in rep["rows"]],
            "total": rep["total"],
            "enforced_total": rep["enforced_total"],
            # Which judged rows the verdict BINDS (not legacy, not waived): the value chain's
            # acted_on for this gate. Absent in an older artifact, which leaves it unmeasured.
            "enforced": [row["capability_id"] for row in rep["rows"] if row.get("enforced")],
            "enforced_failing": list(rep["enforced_failing"]),
        }
    except Exception as exc:  # noqa: BLE001 - an FYI section must not stop the review
        return {"generated_at": now, "judged": None, "error": f"{type(exc).__name__}: {exc}"}


def _display_value_chain_rows(rows: list[dict], renewed_ids: set[str]) -> list[dict]:
    """Live rows print every week; expiry-retired rows print only when auto-renew picked them up.

    An exception (stranske/Orchestrator#1942): an expiry-retired row whose weekly monitor row now
    carries integer ``usable`` and ``acted_on`` stays visible. ``renewal_conditions.value_chain_measured``
    and capability verdicts cite ``switch-review.md``; hiding the row after measurement would leave
    the hold waiting forever while the monitor had already answered."""
    shown: list[dict] = []
    for row in rows:
        if not row.get("retired_by_expiry"):
            shown.append(row)
            continue
        if row.get("capability") in renewed_ids:
            shown.append(row)
            continue
        if type(row.get("usable")) is int and type(row.get("acted_on")) is int:
            shown.append(row)
    return shown


def review(
    *,
    now: int | None = None,
    env: Mapping[str, str] | None = None,
    path=None,
    sources: Mapping[str, str] | None = None,
    value_chain_inputs: dict | None = None,
    credential_exposure_report: dict | None = None,
    python_standard_report: dict | None = None,
    admission_report: dict | None = None,
    feature_goals_fn=None,
    settle_renewal_conditions: bool = False,
) -> dict:
    """Which held-or-idle switches are due for an owner decision, and why.

    `credential_exposure_report` is computed by the weekly CLI caller (`credential_exposure`) and
    carried as an FYI section; a caller that passes none gets no such section.

    `settle_renewal_conditions`: explicit opt-in (default False for both CLI and direct calls).
    Only when True (e.g. from the weekly tick's `--settle-renewal-conditions`, or a caller that
    explicitly opts in on a private `path`) does `review()` settle renewal conditions; live callers
    without it get a read-only reading, and injected-clock fixture callers skip filesystem-backed
    renewal condition reads/writes altogether. Outcome-based auto-renew keeps its own policy
    independent of this flag."""
    _capability_heartbeat()

    import feature_goals

    if feature_goals_fn is None:
        feature_goals_fn = (
            (lambda stamp: feature_goals.drift([], stamp))
            if sources is not None or path is not None or "--selftest" in sys.argv
            else feature_goals.report
        )
    live_review_clock = now is None
    now = int(now if now is not None else time.time())
    states = switch_states(now=now, env=env, path=path, sources=sources)
    due, quiet = states["held_off"], states["on_but_idle"]
    ledger_unreadable = states.get("ledger_unreadable")

    # NOT `now=now`: `stale_runners` derives a process start from `now - etime` and compares it to
    # the mirror's real mtime, so an injected review clock (the selftest uses 2023) puts every start
    # before every mirror write and reports every live process stale. Two real-world quantities must
    # be compared on the real clock; `now` here dates the REVIEW, not the process table.
    runners = stale_runners()
    import runtime_ac_gate

    # A retired check has no weekly numbers to report; both sections are left out while it stands.
    runtime_ac_live = not runtime_ac_gate.retired()
    runtime_ac_shadow = runtime_ac_gate.shadow_summary(now=now) if runtime_ac_live else None
    value_chain = {"total": 0, "rows": [], "errors": [], "disabled": True}
    if (env if env is not None else os.environ).get("ORCH_VALUE_CHAIN_MONITOR", "1") != "0":
        import value_chain_monitor

        try:
            capabilities.production_heartbeat(
                "value-chain-monitor", "invocation", ref="switch_review.review"
            )
        except Exception as exc:
            print(f"switch_review: value-chain heartbeat failed: {exc}", file=sys.stderr)
        try:
            # The heartbeat may cross a second boundary during earlier readers.
            # Include it in a live snapshot; keep explicitly injected clocks exact.
            review_ts = now
            if live_review_clock:
                now = int(time.time())
            if value_chain_inputs is not None:
                # This review's own switch positions, not last week's artifact: the switch-review
                # row compares a question's raised position with the latest review's.
                populations = dict(value_chain_inputs.get("populations") or {})
                populations[value_chain_monitor.SWITCH_REVIEW_CAPABILITY] = {
                    **populations.get(value_chain_monitor.SWITCH_REVIEW_CAPABILITY, {}),
                    "positions": value_chain_monitor.review_positions(
                        {"held_off": due, "on_but_idle": quiet}
                    ),
                    "review_ts": review_ts,
                }
                value_chain_inputs = {**value_chain_inputs, "populations": populations}
            value_chain = value_chain_monitor.report(
                now=now, path=path, env=env, inputs=value_chain_inputs, include_expired=True
            )
        except Exception as exc:  # noqa: BLE001 — preserve the weekly artifact with honest errors
            value_chain = {
                "total": 0,
                "rows": [],
                "errors": [
                    *(value_chain_inputs or {}).get("errors", []),
                    f"Value-chain report failed: {exc}",
                ],
                "disabled": False,
            }
    # Auto-renew on outcomes (owner 2026-11-28): a delivering row renews itself here, before the expiry
    # notice below reads the ledger. This is the one write the weekly run makes WITHOUT
    # ORCH_SWITCH_REVIEW=1 (that flag still gates owner questions): the owner chose renewal on outcomes
    # over hand renewal, and its own kill switch is ORCH_CAPABILITY_AUTO_RENEW=0 (cadence_registry row).
    # Only on the live weekly run or an explicit ledger path: a test that injects a clock against the
    # real ledger must never write it.
    auto_renew: dict = {"line": "auto-renew on outcomes: not run (injected clock, real ledger)"}
    # Renewal conditions first (2026-12-07): a hold whose completion condition completed is settled
    # here whatever its date, so auto-renew and the expiry notice below read the settled ledger. The
    # daily tick step runs the same `settle`; this is the weekly reader #575's check quotes. Same
    # guard as auto-renew: never against the real ledger on an injected clock.
    import renewal_conditions

    # WRITES ONLY WHERE EXPLICITLY ASKED (2026-12-07). Neither a live clock nor an explicit `path`
    # opts into settling renewal conditions: report-only callers (including the switch-review rail
    # exercise fixture) pass `path=fixture_ledger` and expect no ledger or lock-file writes.
    # Settlement requires explicit opt-in (`settle_renewal_conditions=True` /
    # `--settle-renewal-conditions`) and still never writes the real ledger on an injected clock.
    # Injected-clock report-only callers also skip `renewal_conditions.read`, isolating fixtures
    # from filesystem-backed renewal paths.
    settle_here = bool(settle_renewal_conditions) and (live_review_clock or path is not None)
    conditions: dict = {
        "status": "unknown",
        "measurement": (
            "not run (injected clock, real ledger)"
            if path is None
            else "not run (report-only, injected clock)"
        ),
    }
    vc_rows: list[dict] = list(value_chain.get("rows") or [])  # type: ignore[call-overload]
    if settle_here:
        try:
            conditions = renewal_conditions.settle(
                now=now,
                path=Path(path or capabilities.REG),
                env=env,
                acting={
                    str(r.get("capability")): r.get("acted_on")
                    for r in vc_rows
                    if type(r.get("acted_on")) is int
                },
            )
        except Exception as exc:  # noqa: BLE001 — unmeasured is a word, never a zero
            conditions = {
                "status": "unknown",
                "measurement": f"settle failed ({type(exc).__name__}: {exc})",
            }
    elif live_review_clock:
        try:
            conditions = renewal_conditions.read(now=now, path=Path(path or capabilities.REG))
        except Exception as exc:  # noqa: BLE001 — unmeasured is a word, never a zero
            conditions = {
                "status": "unknown",
                "measurement": f"read failed ({type(exc).__name__}: {exc})",
            }
    if live_review_clock or path is not None:
        try:
            auto_renew = capabilities.auto_renew_on_outcomes(
                vc_rows,
                now=now,
                horizon_days=GATE_EXPIRY_NOTICE_DAYS,
                path=Path(path or capabilities.REG),
                env=env,
            )
        except Exception as exc:  # noqa: BLE001 — unmeasured is a word, never a zero
            auto_renew = {
                "line": f"auto-renew on outcomes: unmeasured ({type(exc).__name__}: {exc})"
            }
    renewed_ids = {r.get("capability_id") for r in auto_renew.get("renewed") or []}
    if vc_rows:
        shown = _display_value_chain_rows(vc_rows, renewed_ids)
        value_chain["rows"] = shown
        value_chain["total"] = len(shown)
    import adjudicator_live
    import adjudicator_retro
    import playbook_miner

    rep = {
        "auto_renew": auto_renew,
        "renewal_conditions": conditions,
        "generated_at": now,
        "review_loop": review_round_snapshot(),
        "adjudicator_shadow": adjudicator_retro.weekly_line(),
        # The live arm (M2 live, #643): new disputes certified and advised once, graded on truth.
        "adjudicator_live": adjudicator_live.weekly_line(),
        "playbook_production_read": playbook_miner.stored_production_read_line(now=now),
        "adversarial_shape": adversarial_shape_population(now=now),
        "value_chain": value_chain,
        "runtime_ac_shadow": runtime_ac_shadow,
        "runtime_ac_post_merge": (
            runtime_ac_gate.post_merge_summary() if runtime_ac_live else None
        ),
        "review_days": REVIEW_DAYS,
        # The switches this report may name, and the evidence its idle rule counts. Declared so that
        # EDITING either is not graded as a finding: `capability_propensity.tick_evidence`
        # re-baselines a report whose declared population changed, where an undeclared one would
        # score a newly mapped switch's first row, or a row a new rule names idle, as the sweep
        # having found something (`capabilities.FINDING_POPULATION_KEY`).
        capabilities.FINDING_POPULATION_KEY: {
            "switches": sorted(SWITCH_CAPABILITY),
            "idle_evidence": IDLE_EVIDENCE,
        },
        "held_off": due,
        "on_but_idle": quiet,
        **({"ledger_unreadable": ledger_unreadable} if ledger_unreadable else {}),
        "unconditioned": [d["flag"] for d in due if not d["has_criterion"]],
        # Reported here rather than in a second auditor, per the standing rule: a stale runner
        # is a switch-shaped problem -- something was decided and the decision never landed.
        "stale_runners": runners,
        # Same rule, one step earlier in the same chain: a stale RUNNER is code the sync could not
        # reach, and a drifted MIRROR is code the sync did not carry. Both are decisions that never
        # landed, so both belong in this sweep rather than in a second auditor.
        "mirror_drift": mirror_drift(),
        "fleet_gates": fleet_gates(now=now),
        "firing_regressions": firing_regressions(now=now, path=path),
        "feature_goals": feature_goals_fn(now),
        "exploration_gate": _exploration_gate(),
        # Same rule again: a row retired by its expiry with nobody having looked is a decision that
        # never happened. FYI only, so it is not counted in `raise_count` and raises no question.
        "gate_expiry": gate_expiry(now=now, path=path),
        # And a seat stood down by hand is a switch held off. FYI only, on the real clock.
        "capacity_shed": capacity_shed(),
        "stuck_lane_targets": stuck_lane_targets(now=now),
        "weekly_pacing": weekly_pacing_check(now=now),
        # Collected by the CLI, so pure readers/selftests never probe the host's interpreters.
        "python_standard": python_standard_report,
        # And a guard refusal is evidence that an agent's worktree disagreed with where the tool
        # put it. FYI only, real clock, never counted in `raise_count`.
        "worktree_git_refusals": worktree_git_refusals(),
        "raise_count": len(due) + len(quiet),
    }
    annotate_criteria(rep, read_machine=live_review_clock and path is None, now=now)
    # What `--raise` WOULD ask, beside whether it may: the cost of ORCH_SWITCH_REVIEW in questions,
    # weekly, so turning it on is decided on a number. Reads the Brain only on the live weekly run.
    preview_reader = None
    if live_review_clock and path is None:
        preview_reader = last_switch_question_ts
    try:
        rep["switch_questions"] = {
            **raise_questions(rep, dry_run=True, now=now, last_asked=preview_reader),
            "apply_enabled": APPLY_ENABLED,
        }
    except Exception as exc:  # noqa: BLE001
        rep["switch_questions"] = {"error": f"{type(exc).__name__}: {exc}"}
    try:
        rep["assess_sandbox_fallback"] = assess_sandbox_fallback_report(now=now)
    except Exception as exc:  # noqa: BLE001 — a report still names an unreadable ledger
        rep["assess_sandbox_fallback"] = {
            "status": "unmeasured",
            "reason": f"{type(exc).__name__}: {exc}",
            "window_days": ASSESS_SANDBOX_WINDOW_DAYS,
            "fallback_runs": None,
            "network_caused_assess_incompletions": None,
            "window_complete": False,
        }
    # FYI only, never counted in `raise_count`, and outside the graded projection
    # (capability_propensity.TICK_FINDING_FIELDS["switch-review"]), so it mints no verdict.
    if credential_exposure_report is not None:
        rep["credential_exposure"] = credential_exposure_report
    # FYI as well: the admission gate's verdict on the LIVE ledger. It otherwise runs only inside
    # verify.py, on CI's bootstrapped ledger or a private copy, so no record showed which live rows
    # it judged (value-chain usable for capability-admission-gate). Never blocks, never raises.
    if admission_report is not None:
        rep["capability_admission"] = admission_report
    return rep


def raise_questions(
    rep: dict,
    *,
    dry_run: bool = True,
    now: int | None = None,
    last_asked: Callable[[str], int | None] | None = None,
) -> dict:
    """Record ONE non-blocking, auto-expiring owner question per DECISION-READY switch.

    Decision-ready (see CRITERION_REVISIT_DAYS): every ON-but-idle row; a held row whose criterion
    reads met or possibly met; a held row whose criterion is unevaluated and was not asked about in
    the last CRITERION_REVISIT_DAYS (`last_asked`, the Brain by default on a real raise; a dry run
    with no reader counts it as due, toward motion). A held row the machine reads UNMET is named
    under `not_decision_ready`, never asked. A held row with no `criterion_state` (a caller that
    did not annotate) is unevaluated.

    Never for a row whose tick value is UNKNOWN (`capability_recurrence_check.tick_value_unknown`).
    Its "off" is one process's reading, so the question could ask the owner to turn on a switch the
    tick already has on, and its default would ratify that misreading at expiry. Such a row is
    named under `unknown_tick_value` instead, never dropped without a word. The tick never produces
    one: it reads its own environment, which IS the tick's.
    """
    import capability_recurrence_check as rc

    raised: list = []
    deduped: list = []
    errors: list = []
    unknown: list = []
    not_ready: list = []
    warnings: list = []
    now = int(now if now is not None else time.time())
    if last_asked is None and not dry_run:
        last_asked = last_switch_question_ts
    for row in rep["held_off"] + rep["on_but_idle"]:
        flag, cap_id, state = row["flag"], row["capability"], row["state"]
        if rc.tick_value_unknown(str(row.get("value_source") or "")):
            unknown.append(flag)
            continue
        criterion_state = str(row.get("criterion_state") or "unevaluated")
        if state == "off" and criterion_state == "unmet":
            not_ready.append({"flag": flag, "why": row.get("criterion_evidence") or "unmet"})
            continue
        if state == "off" and criterion_state not in DECISION_READY_STATES:
            try:
                asked = last_asked(flag) if last_asked is not None else None
            except Exception as exc:  # noqa: BLE001 — an unreadable Brain asks, toward motion
                asked = None
                warnings.append(f"{flag}: question history unreadable, asked anyway ({exc})"[:200])
            if asked is not None and now - asked < CRITERION_REVISIT_DAYS * 86400:
                not_ready.append(
                    {
                        "flag": flag,
                        "why": (
                            f"decision revisited {round((now - asked) / 86400)}d ago; next "
                            f"revisit after {CRITERION_REVISIT_DAYS}d"
                        ),
                    }
                )
                continue
        if state == "off" and criterion_state in DECISION_READY_STATES:
            question = (
                f"{flag} is off and {cap_id}'s switch-on criterion reads "
                f"{criterion_state.replace('_', ' ')} ({row.get('criterion_evidence')}). "
                f"Turn it on?"
            )
            default = "keep it off; re-ask in a week"
        elif state == "off":
            question = (
                f"{flag} has been off by a recorded decision or policy; no question on it in "
                f"{CRITERION_REVISIT_DAYS}d. Still right to keep it off? Criterion: "
                f"{str(row.get('criterion') or 'none recorded')[:300]} "
                f"(revisit window from {revisit_window_start(now)})"
            )
            default = f"keep it off; revisit in {CRITERION_REVISIT_DAYS} days"
        else:
            question = (
                f"{flag} is ON but {cap_id} has recorded no invocation outside consult trials in "
                f"{REVIEW_DAYS}d. Keep it on, turn it off, or fix what feeds it?"
            )
            if row.get("drain"):
                # The pair is what makes the question answerable at a glance. Its text changes only
                # when a number in it moves, so a gate that stays stuck stays ONE deduped question.
                question += f" Its gate: {row['drain']['summary']}."
            default = "keep the current position; re-ask in a week"
        if dry_run:
            raised.append(flag)
            continue
        try:
            import feedback

            res = feedback.record_owner_question(
                question,
                default,
                repo="orchestrator",
                target=f"switch:{flag}",
                options=["on", "off", "investigate"],
                expires_days=QUESTION_EXPIRY_DAYS,
            )
            (deduped if res.get("deduped") else raised).append(flag)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{flag}: {str(exc)[:100]}")
    return {
        "raised": raised,
        "already_open": deduped,
        "errors": errors,
        "unknown_tick_value": unknown,
        "not_decision_ready": not_ready,
        "history_warnings": warnings,
        "dry_run": dry_run,
    }


def question_position(question: str, flag: str) -> str | None:
    """The review position a switch question was raised from: "held" (an OFF switch) or "idle" (an
    ON switch whose capability did nothing), read from the question's own wording, which
    `raise_questions` above writes in exactly three forms. None for any other text: a question this
    function cannot place is never read as a move. The value-chain monitor compares this with the
    switch's position in a later review to count a decision carried out at the tick
    (`value_chain_monitor._switch_review_chain`); the owner_questions row stores no position, and a
    second store for it would duplicate what the text already says.
    """
    text = str(question or "")
    if text.startswith(f"{flag} is ON but "):
        return "idle"
    if text.startswith((f"{flag} is off and ", f"{flag} has been off ")):
        return "held"
    return None


def decision_due_headline(rep: dict) -> str:
    """Decision-ready count first, beside held rows — must match switch_questions_line."""
    section = rep.get("switch_questions")
    if section and not section.get("error"):
        ready = len(list(section.get("raised") or []) + list(section.get("already_open") or []))
        held = len(section.get("not_decision_ready") or [])
        return f"  due for a decision: {ready} decision-ready, {held} not decision-ready"
    return f"  due for a decision: {rep.get('raise_count', 0)}"


def switch_questions_line(section: dict | None) -> str:
    """How many switch rows are decision-ready, and whether they reach the owner."""
    if not section:
        return "  switch questions: not computed"
    if section.get("error"):
        return f"  switch questions: unmeasured ({section['error']})"
    ready = list(section.get("raised") or []) + list(section.get("already_open") or [])
    held = section.get("not_decision_ready") or []
    gate = (
        "raising enabled (ORCH_SWITCH_REVIEW=1)"
        if section.get("apply_enabled")
        # The tick exports ORCH_SWITCH_REVIEW=1 by default (orchestrate.sh), so this branch is a run
        # by hand: say the run did not raise, never that raising is off in production.
        else "NOT raised by this run (ORCH_SWITCH_REVIEW is not 1 here; the tick defaults it to 1)"
    )
    # Counts only: the rows are listed under their own headings below, and a flag named up here
    # would read as belonging to whichever heading a reader splits the text at.
    return (
        f"  switch questions: {len(ready)} decision-ready, {gate}; "
        f"{len(held)} not decision-ready (criterion unmet or revisited recently)"
        + (
            f"; {len(section['history_warnings'])} with unreadable question history, asked anyway"
            if section.get("history_warnings")
            else ""
        )
    )


def value_phrase(row: dict) -> str:
    """A row's switch value and where it came from, in words.

    Every source has its own sentence, because the readings mean different things and two of them
    must never print alike: "unset" (nothing sets the switch) and "0" (something set it off) both
    read OFF. Nor may an UNKNOWN tick value read as either.
    """
    import capability_recurrence_check as rc

    value, source = row.get("value"), str(row.get("value_source") or "")
    shown = "unset" if value is None else repr(str(value))
    if source == "ambient":
        return f"{shown} — set in this process's environment"
    if source == "tick":
        return (
            f"{shown} — set by orchestrate.sh's prologue (this process does not set it, or sets "
            "a value the prologue replaces)"
        )
    if source == "explicit":
        return f"{shown} in the environment passed to this review"
    if source == "unset":
        return "unset — neither this process nor orchestrate.sh's prologue sets it"
    if source.startswith(rc.TICK_UNRESOLVED_PREFIX):
        reason = source[len(rc.TICK_UNRESOLVED_PREFIX) :]
        return (
            f"{shown} in this process, and the tick's value is UNKNOWN: orchestrate.sh's "
            f"prologue did not evaluate ({reason})"
        )
    if source == rc.TICK_UNCONSULTED:
        return (
            f"{shown} in this process, and the tick's value is UNKNOWN: nothing asked "
            "orchestrate.sh's prologue, which may set it"
        )
    return f"{shown} — source {source or 'not recorded'}"


def idle_phrase(row: dict) -> str:
    """An ON-but-idle row's idleness: a number of days, or never, which is not a number of days.

    And never is a measurement: a capability with no ledger row on this machine was never READ
    (`trials_excluded` is None), which must not print as never invoked.
    """
    if row.get("trials_excluded") is None:
        return "UNMEASURED (no ledger row for it on this machine)"
    days = row.get("idle_days")
    return "never invoked" if days is None else f"{days}d"


def not_counted_phrase(row: dict) -> str:
    """What the idle rule left out of an ON-but-idle row, in words; empty when nothing was.

    Empty is plain idleness. Anything else is "idle, a trial ignored", which must never read alike:
    the ledger's `last_invocation` can look recent while the row says idle.
    """
    parts = []
    trials = int(row.get("trials_excluded") or 0)
    if trials:
        newest = row.get("newest_trial_days")
        inside = newest is not None and newest <= REVIEW_DAYS
        parts.append(
            f"{trials} consult trial{'' if trials == 1 else 's'}, the newest {newest}d ago"
            + (f", inside the {REVIEW_DAYS}d window" if inside else "")
            + " (a trial triggers an advised candidate; it is not the switch's own path running)"
        )
    if row.get("no_event_days") is not None:
        parts.append(
            f"a last_invocation {row['no_event_days']}d ago that no invocation event recorded "
            "(a causal reconciliation sets it, from edges a consult trial's verdict can make)"
        )
    return "; ".join(parts)


def main_model_lines(*, now: int | None = None) -> list[str]:
    """What each main-model change did to real pass rates, from the week's stored comparison."""
    import model_change_review

    path = model_change_review.state_path()
    if not path.exists():
        return ["main-model changes on live work: unmeasured, no comparison has been written yet"]
    try:
        state = model_change_review.load_state(path)
        return model_change_review.format_lines(state, now=now or int(time.time()))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return [f"main-model changes on live work: unmeasured ({type(exc).__name__}: {exc})"]


def strategy_completed_line(result: dict, costs: dict) -> str:
    """One line for a completed strategy experiment: the score verdict, then the cost.

    A completed verdict no longer implies a measured cost (strategy_experiment.write_scored_result
    completes on scores alone), so an arm whose ``cost_usd`` is None is UNMEASURED and the line says
    so with the count; it never sums None as zero into a ``$0.0000`` total, which would print a
    measured zero for a cost nobody measured (the latched-gate question 4 failure, in the consumer).
    """
    unmeasured = sorted(key for key, row in costs.items() if row.get("cost_usd") is None)
    if result.get("cost_status") == "unmeasured" or unmeasured:
        cost_bit = f"cost unmeasured ({len(unmeasured)} of {len(costs)} arm(s) without a whole-run cost row)"
    else:
        total = sum(float(row["cost_usd"]) for row in costs.values())
        cost_bit = f"total_cost=${total:.4f}"
    comparison = result.get("comparison") or {}
    score_bits = "/".join(
        f"{name} {float(row['score_mean']):.2f}"
        for name, row in sorted(comparison.items())
        if isinstance(row, dict) and isinstance(row.get("score_mean"), (int, float))
    )
    score_bit = f" scores {score_bits}" if score_bits else ""
    import strategy_experiment

    fair = strategy_experiment.pair_against_best_single(result)
    if fair is not None:
        # The strategy scores above are MEANS; the pair test compares with the best single.
        score_bit += f" (best single {fair[1]:.2f})"
    return f"  strategy experiment: completed {result.get('exp_id')}{score_bit} {cost_bit}"


def comparative_routing_line(rep: dict) -> str:
    """Read the same hourly shadow report as the export CLI, with unknowns explicit."""
    import comparative
    import feedback

    result = rep.get("comparative") or comparative.report(
        feedback.resolve_db_path(), comparative.history_path(), now=rep.get("generated_at")
    )
    prices = " ".join(
        f"{agent} {value if value is not None else 'unmeasured'}"
        for agent, value in sorted({"codex": None, "claude": None, **result["lambda"]}.items())
    )
    # Include route_enabled and reason if available
    route_enabled = result.get("route_enabled")
    route_reason = result.get("route_reason", "")
    route_bit = (
        f" route_enabled={route_enabled} ({route_reason})" if route_enabled is not None else ""
    )
    cd = result["classes_differing"] if result["status"] == "optimal" else "unmeasured"
    line = (
        f"comparative routing: classes_differing {cd} (window {result['window_days']}d), "
        f"λ {prices or 'unmeasured'}, status {result['status']}{route_bit}"
    )
    if result["status"] != "optimal":
        line += " — unmeasured; " + "; ".join(result["reasons"])
    return line


def strategy_pair_text(state) -> str:
    """The pair-arm funnel over launched producer subjects; `unmeasured` before the first count."""
    counts = (state or {}).get("strategy_pair")
    if not isinstance(counts, dict) or not counts:
        return "strategy pair unmeasured (no launch counted since the counter shipped)"
    import experiment_producer

    words = experiment_producer.STRATEGY_PAIR_STATES
    shown = ", ".join(f"{w} {int(counts.get(w, 0))}" for w in words)
    return f"strategy pair over {sum(int(v) for v in counts.values())} launches: {shown}"


def experiment_producer_line(gh_fn=None):
    import experiment_producer

    # No reader injected: keep the pre-#2177 zero-argument call, so existing
    # stand-ins for producer_summary (tests replace it with a zero-arg lambda)
    # keep working; only an explicit reader is passed through.
    m = (
        experiment_producer.producer_summary()
        if gh_fn is None
        else experiment_producer.producer_summary(gh_fn=gh_fn)
    )
    verdict = experiment_producer.trial_verdict(summary_fn=lambda: m)
    state = experiment_producer.read_state()
    end = state.get("trial_end", "not_started")
    seconds_left = experiment_producer.trial_window_end(state) - time.time()
    days_left = (
        max(0, math.ceil(seconds_left / 86400))
        if state.get("trial_start")
        else experiment_producer.COVERAGE_DAYS
    )
    reasons = ", ".join(f"{k}={v}" for k, v in sorted(m["skips"].items())) or "none"
    classes = m.get("no_named_test_classes", {})
    test_metrics = (
        f"no_named_test={m['skips'].get('no_named_test', 0)} "
        f"(file-only={classes.get('file-only', 0)}, ci-only={classes.get('ci-only', 0)}, "
        f"none={classes.get('none', 0)}), derived_tests={m.get('derived_tests', 0)}, "
        f"derive_failed={m.get('derive_failed', 0)}"
    )
    legacy_classes = max(0, m["skips"].get("no_named_test", 0) - sum(classes.values()))
    if legacy_classes:
        test_metrics += f", UNKNOWN historical_test_class={legacy_classes}"
    unknown = "; UNKNOWN " + ", ".join(m["unknowns"]) if m["unknowns"] else ""
    if verdict == "pending" and state.get("pending_since"):
        verdict += f" since {state['pending_since']}, resolves fail on {state.get('resolves_on')}"
    elif state.get("trial_reason"):
        verdict += f" ({state['trial_reason']})"
    return (
        f"  experiment producer: launched {m['launched']}, evaluated {m['evaluated']}, "
        f"winner_prs {m['winner_prs']}, winner_merged {m['winner_merged']}, "
        f"post_window_launches={m.get('post_window_launches', 0)}, "
        f"cells_fresh {m['cells_fresh']}/{m['cells_total']}, "
        f"skipped {sum(m['skips'].values())} ({reasons}); {test_metrics}{unknown}; "
        f"{strategy_pair_text(state)}; "
        f"trial_end {end}, verdict {verdict}, days_left {days_left}; "
        f"winner merge grace {experiment_producer.WINNER_MERGE_GRACE_DAYS}d"
    )


def review_round_snapshot() -> dict:
    """Observe rounds without creating/migrating the Brain during a report."""
    import feedback

    try:
        return {"status": "measured", "rows": feedback.review_round_rows()}
    except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
        return {"status": "unmeasured", "reason": type(exc).__name__}


def review_loop_share_line(rows) -> str:
    """Report first-pass advisory acceptance without treating it as merge authority."""
    # The issue's evaluation cohort is the first twenty opted-in deliveries.
    first = [row for row in rows if int(row[5]) == 1][:20]
    if not first:
        return "  review loop first-pass MERGE-WHEN-GREEN: n/a (0 rounds)"
    accepted = sum(1 for row in first if row[3] == "MERGE-WHEN-GREEN")
    return f"  review loop first-pass MERGE-WHEN-GREEN: {accepted}/{len(first)} ({accepted / len(first):.0%})"


# Explicit seven-day interval for the assess-sandbox fallback. Not a rolling default
# hidden in a call site: the report names this many days, and a window that has not
# elapsed stays unverified rather than printing a success zero.
ASSESS_SANDBOX_WINDOW_DAYS = 7
_ASSESS_NETWORK_FAILURE_PATTERNS = (
    r"could not resolve host",
    r"no such host",
    r"name or service not known",
    r"temporary failure in name resolution",
    r"nodename nor servname",
    r"lookup api\.github\.com",
    r"connection refused",
    r"connection reset",
    r"network is unreachable",
    r"no route to host",
    r"failed to connect",
    r"error connecting to api\.github\.com",
    r"i/o timeout",
    r"connection timed out",
    r"curl: \(6\)",
    r"curl: \(7\)",
    r"curl: \(28\)",
    r"dial tcp",
    r"probe exceeded",
)


def _parse_window_start(value: str) -> int:
    text = value.strip()
    if re.fullmatch(r"\d+", text):
        return int(text)
    parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _assess_text_is_network(text: str) -> bool:
    return any(
        re.search(pattern, text, re.IGNORECASE) for pattern in _ASSESS_NETWORK_FAILURE_PATTERNS
    )


def assess_sandbox_fallback_report(
    *,
    ledger_path: Path | str | None = None,
    now: int | None = None,
    since: int | None = None,
    until: int | None = None,
) -> dict:
    """Count fallback runs and network-caused assess incompletions in an interval.

    A missing ledger is unmeasured, never zero. An assess failure whose log cannot
    be read, and a window that has not elapsed, stay unverified: neither is a
    success. `since` is the implementation-merge instant; without it the window
    is the seven days ending at `now`, which has elapsed. An explicit `until`
    requires `since` and replaces the default seven-day end. The start is inclusive
    and the end exclusive, so adjacent intervals never count the same event twice.
    """
    window_days: int | float = ASSESS_SANDBOX_WINDOW_DAYS
    default_window_seconds = ASSESS_SANDBOX_WINDOW_DAYS * 86400
    now_ts = int(time.time()) if now is None else int(now)
    if until is not None and since is None:
        raise ValueError("until requires since")
    if since is None:
        start = now_ts - default_window_seconds
        end = now_ts
        window_complete = True
    else:
        start = int(since)
        end = int(until) if until is not None else start + default_window_seconds
        if end <= start:
            raise ValueError("window end must be after window start")
        window_days = (end - start) / 86400
        window_complete = now_ts >= end
    if ledger_path is None:
        import adapters

        path = adapters.LEDGER
    else:
        path = Path(ledger_path)
    report = {
        "window_days": window_days,
        "window_start": start,
        "window_end": end,
        "now": now_ts,
        "window_complete": window_complete,
        "ledger": str(path),
    }
    if not path.is_file():
        return {
            **report,
            "status": "unmeasured",
            "reason": "capacity ledger absent",
            "fallback_runs": None,
            "network_caused_assess_incompletions": None,
            "unclassifiable": None,
            "malformed_rows": None,
        }
    fallback_ids: set[str] = set()
    network = 0
    unclassifiable = 0
    malformed = 0
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(row, dict):
            malformed += 1
            continue
        stamp = row.get("ts")
        if type(stamp) is not int or not (start <= stamp < end and stamp <= now_ts):
            continue
        if row.get("sandbox_fallback") is True and isinstance(row.get("run_id"), str):
            fallback_ids.add(row["run_id"])
        if row.get("event") != "complete" or row.get("mode") != "assess":
            continue
        error = str(row.get("error") or "")
        exit_code = row.get("exit")
        incomplete = "offload_incomplete" in error.lower() or exit_code not in (0, None)
        if not incomplete:
            continue
        log_text = ""
        log_readable = False
        log_file = row.get("log_file")
        if isinstance(log_file, str) and log_file:
            try:
                log_text = Path(log_file).read_text(encoding="utf-8", errors="replace")[:262144]
                log_readable = True
            except OSError:
                log_readable = False
        evidence = f"{error}\n{log_text}"
        if _assess_text_is_network(evidence):
            network += 1
        elif log_readable:
            continue
        else:
            unclassifiable += 1
    reasons = []
    if malformed:
        reasons.append(f"{malformed} malformed ledger row(s)")
    if unclassifiable:
        reasons.append(f"{unclassifiable} assess incompletion(s) lack classifiable evidence")
    if not window_complete:
        reasons.append(
            "seven-day window has not elapsed"
            if window_days == ASSESS_SANDBOX_WINDOW_DAYS
            else "observation window has not elapsed"
        )
    if reasons:
        status = "unverified"
        reason = "; ".join(reasons)
    else:
        status = "measured"
        reason = ""
    return {
        **report,
        "status": status,
        "reason": reason,
        "fallback_runs": len(fallback_ids),
        "network_caused_assess_incompletions": network,
        "unclassifiable": unclassifiable,
        "malformed_rows": malformed,
    }


def format_assess_sandbox_fallback(section: dict) -> str:
    """One line: interval bounds, counts, and any evidence limitations."""
    days = section.get("window_days", ASSESS_SANDBOX_WINDOW_DAYS)
    interval = ""
    if "window_start" in section and "window_end" in section:
        start, end = (
            datetime.fromtimestamp(section[key], timezone.utc).isoformat().replace("+00:00", "Z")
            for key in ("window_start", "window_end")
        )
        interval = f" [{start}, {end})"

    def _num(key: str) -> str:
        value = section.get(key)
        return str(value) if type(value) is int else "unmeasured"

    line = (
        f"  assess sandbox fallback ({days:g}d){interval}: fallback_runs {_num('fallback_runs')}; "
        f"network-caused assess incompletions {_num('network_caused_assess_incompletions')}"
    )
    status = section.get("status") or "unmeasured"
    if status != "measured":
        line += f"; {status}: {section.get('reason') or 'evidence incomplete'}"
    return line


def format_report(rep: dict, gh_fn=None) -> str:
    lines = [
        "# Switch review — held switches must be revisited, not forgotten",
        "",
        f"  review window: {rep['review_days']}d",
        decision_due_headline(rep),
        switch_questions_line(rep.get("switch_questions")),
        "",
    ]
    if rep.get("assess_sandbox_fallback"):
        lines += [format_assess_sandbox_fallback(rep["assess_sandbox_fallback"]), ""]
    lines += [comparative_routing_line(rep), ""]
    loop = rep.get("review_loop") or {}
    if loop.get("status") == "measured":
        lines += [review_loop_share_line(loop["rows"]), ""]
    else:
        lines += [
            "  review loop first-pass MERGE-WHEN-GREEN: UNMEASURED ("
            + str(loop.get("reason", "no snapshot"))
            + ")",
            "",
        ]
    try:
        import strategy_experiment

        result_path = strategy_experiment.strategy_result_path()
        result = json.loads(result_path.read_text())
        if not isinstance(result, dict):
            raise ValueError("strategy result must be an object")
        if result.get("status") == "completed":
            costs = result.get("costs", {})
            if costs is None:
                costs = {}
            if not isinstance(costs, dict) or any(
                not isinstance(row, dict) for row in costs.values()
            ):
                raise ValueError("strategy costs must contain objects")
            lines += [strategy_completed_line(result, costs), ""]
        else:
            lines += [
                f"  strategy experiment: UNKNOWN — {result.get('unknown_reason', 'incomplete evidence')}",
                "",
            ]
    except (OSError, ValueError, TypeError):
        lines += ["  strategy experiment: UNKNOWN — no completed scored evaluation", ""]
    # Same zero-argument compatibility as experiment_producer_line: stand-ins
    # replaced with a zero-arg lambda must not receive an unexpected keyword.
    lines += [
        experiment_producer_line() if gh_fn is None else experiment_producer_line(gh_fn=gh_fn),
        "",
    ]
    adjudicator = [rep[key] for key in ("adjudicator_shadow", "adjudicator_live") if rep.get(key)]
    if adjudicator:
        lines += ["; ".join(adjudicator), ""]
    lines += [adversarial_shape_line(rep.get("adversarial_shape", {})), ""]
    lines += [*main_model_lines(now=rep.get("generated_at")), ""]
    import playbook_miner
    import triage_shadow

    lines += [triage_shadow.summary_line(), ""]
    pbm_line = rep.get("playbook_production_read")
    if pbm_line is None:
        pbm_line = playbook_miner.stored_production_read_line(now=rep.get("generated_at"))
    if pbm_line:
        lines += [pbm_line, ""]
    if rep.get("value_chain") and not rep["value_chain"].get("disabled"):
        import value_chain_monitor

        lines += value_chain_monitor.format_lines(rep["value_chain"])
    import feature_goals

    lines += feature_goals.format_lines(
        rep.get("feature_goals") or feature_goals.drift([], goals=feature_goals.FEATURES)
    )
    if rep.get("ledger_unreadable"):
        lines += [
            "## Ledger unreadable",
            "",
            f"  {rep['ledger_unreadable']}",
            "  Retirement could not be read, so every OFF switch below is raised, retired or not.",
            "",
        ]
    if rep["held_off"]:
        lines += ["## Held OFF", ""]
        for row in rep["held_off"]:
            lines.append(f"  {row['flag']}  ({row['capability']})")
            lines.append(f"      value: {value_phrase(row)}")
            lines.append(f"      {row['reason']}")
            if row.get("criterion"):
                lines.append(f"      switch on when: {row['criterion'][:150]}")
            lines.append("")
    if rep["on_but_idle"]:
        lines += ["## ON but not triggering — the range-lane failure mode", ""]
        for row in rep["on_but_idle"]:
            lines.append(f"  {row['flag']}  ({row['capability']})  idle={idle_phrase(row)}")
            lines.append(f"      value: {value_phrase(row)}")
            lines.append(f"      {row['reason']}")
            uncounted = not_counted_phrase(row)
            if uncounted:
                lines.append(f"      not counted: {uncounted}")
            if row.get("drain"):
                lines.append(f"      drain: {row['drain']['summary']}")
            lines.append("")
    if "firing_regressions" in rep:
        lines += _firing_lines(rep["firing_regressions"])
    if "capability_improvement" in rep:
        lines += [
            "## Capabilities not succeeding on preliminary evidence (owner questions; "
            "`capability_improvement.py`)",
            "",
        ]
        lines += [f"  {line}" for line in rep["capability_improvement"].get("lines") or []] + [""]
    if "lane_hooks" in rep:
        lines += [
            "## Lane decision-point hooks (FYI; `lane_hooks.py veto <hook> <capability>` holds back, "
            "`lane_hooks.py veto-retirement <hook> <capability>` keeps active)",
            "",
        ]
        lines += [f"  {line}" for line in rep["lane_hooks"].get("lines") or []] + [""]
    if rep["unconditioned"]:
        lines += [
            "## Held with NO recorded criterion (a documentation gap, fix in SWITCH_ON_CRITERIA)",
            "",
        ]
        lines += [f"  {f}" for f in rep["unconditioned"]] + [""]
    if rep.get("stale_runners"):
        lines += [
            "## Running code older than the mirror — a sync does not reach a live process",
            "",
        ]
        for row in rep["stale_runners"]:
            lines.append(
                f"  pid {row['pid']}  up {row['age_hours']}h  stale by {row['stale_by_hours']}h"
            )
            lines.append(f"      {row['command']}")
            lines.append("")
        lines += [
            "  FYI only: restart these to pick up the current mirror. Nothing is killed "
            "automatically -- a live process may be serving a session.",
            "",
        ]
    drift = rep.get("mirror_drift") or {}
    if drift.get("status") != "ok":
        unread = drift.get("status") in ("unknown", "unmeasured")
        lines += [
            (
                "## The deployed mirror against the checkout"
                if unread
                else "## The deployed mirror does not carry what the checkout has"
            ),
            "",
        ]
        if unread:
            lines += [f"  NOT MEASURED — {drift.get('reason', 'no reason recorded')}", ""]
        else:
            absent = drift.get("absent_from_mirror") or []
            differing = drift.get("differing") or []
            if absent:
                lines.append(f"  absent from the mirror ({len(absent)}): {', '.join(absent[:6])}")
            if differing:
                lines.append(f"  differing ({len(differing)}): {', '.join(differing[:6])}")
            if drift.get("checkout_behind"):
                lines.append(
                    f"  the checkout is {drift['checkout_behind']} commit(s) behind upstream — "
                    "syncing from it would deploy stale code AND report success"
                )
            lines += [
                "",
                "  FYI only: run `orch-sync-mirror.sh` after bringing the checkout up to date. "
                "Nothing is deployed automatically -- the manual sync is the circuit breaker "
                "between an agent's change and the dispatcher that dispatches agents.",
                "",
            ]
    delivery = rep.get("fleet_delivery_measures") or {}
    if delivery:
        checked = datetime.fromtimestamp(delivery["as_of"], timezone.utc).isoformat()
        lines += ["## Fleet delivery measures", "", f"  As of {checked}"]
        for row in delivery["rows"].values():
            if row["value"] is None:
                value = f"unmeasured — {row['reason']}"
            else:
                value = f"{row['value']} [{row['evidence_class']}]"
            lines.append(f"  {row['name']}: {value}")
        lines.append("")
    walltime = (rep.get("fleet_delivery_measures") or {}).get("ci_walltime") or {}
    if walltime.get("error"):
        lines += ["## CI wall time (24 h, Gate and CI, FYI only)", "", f"  {walltime['error']}", ""]
    else:
        lines += render_ci_walltime(walltime)
    fleet = rep.get("fleet_gates") or {}
    if fleet:
        lines += ["## Fleet template-delivery gates (Maint 68 promote + sync canaries)", ""]
        promote = fleet.get("promote") or {}
        if promote.get("measurement", "").startswith("unmeasured"):
            lines.append(f"  Maint 68 promote: {promote['measurement']}")
        elif promote.get("days_since_success") is None:
            lines.append(f"  Maint 68 promote: {promote.get('measurement', 'unmeasured')}")
        else:
            lines.append(
                f"  Maint 68 promote: last success {promote['days_since_success']}d ago "
                f"({promote.get('display_title', 'n/a')})"
            )
        canaries = fleet.get("canaries") or {}
        if canaries.get("registry_fallback"):
            lines.append(
                "  maint-68 registry: used static fallback "
                f"({canaries.get('repos_checked', 0)} repositories)"
            )
        if (
            canaries.get("measurement", "").startswith("unmeasured")
            and canaries.get("open_count") is None
        ):
            lines.append(f"  sync canaries: {canaries['measurement']}")
        else:
            lines.append(
                f"  sync canaries: open={canaries.get('open_count')} "
                f"drainable={canaries.get('drainable_count')} "
                f"checks unknown={canaries.get('checks_unknown_count')} "
                f"(repos checked={canaries.get('repos_checked', 0)})"
            )
            for row in canaries.get("open") or []:
                unresolved = row.get("unresolved_threads")
                unresolved_text = "unmeasured" if unresolved is None else str(unresolved)
                green = row.get("checks_green")
                lines.append(
                    f"    {row.get('repo')}#{row.get('number')} "
                    f"{row.get('branch')} age={row.get('age_days')}d "
                    f"checks_green={'unknown' if green is None else green} "
                    f"unresolved_threads={unresolved_text}"
                )
        continuation = fleet.get("maint_82_continuation") or {}
        if continuation.get("measurement", "").startswith("unmeasured"):
            lines.append(f"  Maint 82 continuation: {continuation['measurement']}")
        elif continuation.get("hours_since_dispatch") is not None:
            lines.append(
                f"  Maint 82 continuation: last dispatch {continuation['hours_since_dispatch']}h ago"
            )
        if fleet.get("suspect"):
            lines.append(f"  SUSPECT — {fleet.get('suspect_reason')}")
            if fleet.get("clear_paths"):
                lines.append(f"      {fleet['clear_paths']}")
        lines.append("")
    exploration_gate = rep.get("exploration_gate") or {}
    window = exploration_gate.get("window")
    show_arms = exploration_gate.get("window_days") is not None and not exploration_gate.get(
        "suspect"
    )
    if window or show_arms:
        lines += ["## Exploration arms", ""]
    if window:
        counts = window.get("n_by_policy") or {}
        epsilon_n = counts.get("epsilon-greedy")
        thompson_n = counts.get("thompson-hybrid")
        lines += [
            f"  exploration window: rate {window['rate']} (env {window['env']}), "
            f"exploration switches since {window['start']} {window['switches']}",
            f"  exploration window: end {window.get('end', 'unmeasured')} "
            f"(extended: {window.get('extended', 'unmeasured')}, per-policy n "
            f"epsilon-greedy {epsilon_n if epsilon_n is not None else 'unmeasured'} / "
            f"thompson-hybrid {thompson_n if thompson_n is not None else 'unmeasured'})",
            *[f"  UNKNOWN — {error}" for error in window.get("errors", [])],
            "",
        ]
    if show_arms:
        arms = {row["mode"]: row for row in exploration_gate.get("arms") or []}
        lines += [
            f"  window={exploration_gate.get('window_days')}d; "
            "PASS denominator=graded G; durable denominator=completed durability sweeps D",
        ]
        for mode in ("epsilon-greedy", "thompson-hybrid"):
            arm = arms.get(mode, {})
            pass_rate = arm.get("pass_rate")
            durable_rate = arm.get("durable_rate")
            pass_text = "unmeasured" if pass_rate is None else f"{pass_rate:.1%}"
            durable_text = "unmeasured" if durable_rate is None else f"{durable_rate:.1%}"
            lines.append(
                f"  {mode}: exploration decisions N={arm.get('runs', 0)} "
                f"graded G={arm.get('graded_runs', 0)} PASS={pass_text} "
                f"durable={durable_text} D={arm.get('durability_runs', 0)}"
            )
        lines.append("")
    if exploration_gate.get("suspect"):
        lines += [
            "## Exploration evidence gate",
            "",
            f"  SUSPECT — {exploration_gate['status']}: {exploration_gate['evidence_error']}",
            f"  drainable: {exploration_gate['drainable']}",
            "",
        ]
    expiry = rep.get("gate_expiry")
    if rep.get("runtime_ac_shadow") is not None:
        import runtime_ac_gate

        lines += [runtime_ac_gate.format_shadow_summary(rep["runtime_ac_shadow"]), ""]
    if rep.get("runtime_ac_post_merge") is not None:
        import runtime_ac_gate

        lines += [runtime_ac_gate.format_post_merge_summary(rep["runtime_ac_post_merge"]), ""]
    if rep.get("renewal_conditions") is not None:
        import renewal_conditions

        lines += renewal_conditions.format_lines(rep["renewal_conditions"])
    if rep.get("auto_renew", {}).get("line"):
        lines += ["## Auto-renew on outcomes", "", f"  {rep['auto_renew']['line']}"]
        for row in rep["auto_renew"].get("renewed") or []:
            lines.append(
                f"    renewed {row['capability_id']} to {row.get('expires_on')} "
                f"(success {row.get('success')})"
            )
        for row in rep["auto_renew"].get("refused") or []:
            lines.append(f"    not renewed {row['capability_id']}: {row.get('reason')}")
        lines.append("")
    if expiry is not None:
        lines += format_gate_expiry(expiry)
    if rep.get("weekly_pacing") is not None:
        lines += [rep["weekly_pacing"], ""]
    lines += [python_standard_audit.format_line(rep.get("python_standard") or {}), ""]
    shed = rep.get("capacity_shed")
    if shed is not None:
        lines += format_capacity_shed(shed)
    stuck = rep.get("stuck_lane_targets")
    if stuck is not None:
        lines += format_stuck_lane_targets(stuck)
    unowned = rep.get("unowned_open_prs")
    if unowned is not None:
        lines += format_unowned_open_prs(unowned)
    refusals = rep.get("worktree_git_refusals")
    if refusals is not None:
        lines += format_worktree_git_refusals(refusals)
    exposure = rep.get("credential_exposure")
    if exposure is not None:
        import credential_redaction

        lines += credential_redaction.format_lines(exposure)
    if (
        not rep["raise_count"]
        and not (rep.get("feature_goals") or {}).get("drifting")
        and not (rep.get("feature_goals") or {}).get("errors")
        and not rep.get("stale_runners")
        and (rep.get("mirror_drift") or {}).get("status") == "ok"
        and not (rep.get("fleet_gates") or {}).get("suspect")
        and not exploration_gate.get("suspect")
        and (
            expiry is None
            or (
                expiry.get("status") == "ok"
                and not expiry["expiring"]
                and not expiry["lapsed"]
                and not expiry.get("retired_but_invoked")
            )
        )
        and (shed is None or (shed.get("status") == "ok" and shed.get("suspect") == 0))
        and (stuck is None or (stuck.get("status") == "ok" and stuck.get("suspect") == 0))
    ):
        lines += ["  Nothing due. Every switch is either triggering or has a fresh decision.", ""]
    return "\n".join(lines)


def format_gate_expiry(section: dict) -> list[str]:
    """The notice in words. It ALWAYS prints, because the drained state is a statement too."""
    lines = ["## Gate expiry (FYI only; nothing here renews anything)", ""]
    if section.get("status") != "ok":
        return lines + [
            f"  NOT MEASURED — {section.get('measurement', 'no reason recorded')}",
            "  retired_but_invoked: unmeasured",
            "",
        ]
    retired = section.get("retired_but_invoked", [])
    lines.append(f"  retired_but_invoked: {len(retired)}")
    for row in retired:
        retirement = row["retirement"]
        lines.append(
            f"    {row['capability_id']}  retired at {retirement['timestamp']} "
            f"({retirement.get('reason') or 'no reason recorded'}); "
            f"kill switch: {row['kill_switch'] or 'not declared'}"
        )
        for event in row["invocations"]:
            lines.append(
                f"        invocation at {event['timestamp']}  ref: {event.get('ref') or 'none'}"
            )
    window = section["window_days"]
    expiring, lapsed = section["expiring"], section["lapsed"]
    if not expiring and not lapsed:
        upcoming = section.get("next_expiry")
        if upcoming:
            lines.append(
                f"  nothing expires within {window}d and nothing was retired by its expiry in the "
                f"last {window}d. {section['rows_with_expiry']} live row(s) carry an expiry; the "
                f"next is {upcoming['capability_id']} on {upcoming['expires_on']} "
                f"(in {upcoming['days_left']}d)"
            )
        else:
            lines.append(
                "  no live ledger row carries an expiry, and none was retired by one in the last "
                f"{window}d, so the timeout has nothing to retire"
            )
        return lines + [""]
    lines.append(
        f"  {len(expiring)} live row(s) expire within {window}d and {len(lapsed)} were retired by "
        f"their expiry in the last {window}d; renewable {section['renewable']}"
    )

    def activity(row: dict) -> str:
        # Two different measurements, both labelled: the count is invocation EVENTS in the usage
        # window, while `last_invocation` may also be advanced by causal reconciliation from the Brain.
        last = row["last_invocation_on"] or "never"
        return (
            f"{row['recent_invocations']} invocation event(s) in {row['recent_window_days']}d, "
            f"last invocation {last}; renewed {row['renewals']}x before"
        )

    for row in expiring:
        when = (
            f"in {row['days_left']}d"
            if row["days_left"] >= 0
            else "already passed; retires at the next writing load"
        )
        lines.append(
            f"    {row['capability_id']}  {row['status']}  expires {row['expires_on']} ({when})  "
            f"{activity(row)}"
        )
        if not row["renewable"]:
            lines.append(f"        not renewable: {row['blocker']}")
    for row in lapsed:
        lines.append(
            f"    {row['capability_id']}  retired by its expiry {row['retired_on']} (was "
            f"{row['status_before']})  {activity(row)}"
        )
        if not row["renewable"]:
            lines.append(f"        not renewable: {row['blocker']}")
    lines += [
        f"  renew one: {capabilities.renew_command('<id>')}",
        "  Unrenewed, a row retires at its expiry: the safe default, and it takes no action from "
        f"anyone. A renewal records why the row should stay and the evidence, and holds it "
        f"{section['ttl_days']}d from that day.",
        "",
    ]
    return lines


def format_stuck_lane_targets(section: dict) -> list[str]:
    """Always name the drained state; partial measurements retain known suspects."""
    lines = ["## Stuck lane targets (FYI only)", ""]
    if section["status"] != "ok":
        lines.append(f"  stuck lane targets: unknown — {section['measurement']}")
    if section["suspect"]:
        lines.append(f"  stuck lane targets: {section['suspect']} SUSPECT")
        for row in section[
            "rows"
        ]:  # every row: a cut at five hid most of them (2026-12-05: 22 suspects)
            since = row["since"]
            lines.append(
                f"    {row['lane']} {row['target']}: {row['action']} — {row['reason']} "
                f"({row['rounds']} rounds, since {since})"
            )
    elif section["status"] == "ok":
        counts = section["rounds_read"]
        lines.append(
            f"  stuck lane targets: none (opener {counts['opener-core']} rounds, "
            f"closer {counts['closer-core']} rounds read)"
        )
    exempt = section.get("exempt") or {}
    if exempt:
        lines.append(
            "  repeating on purpose, not counted: "
            + ", ".join(f"{key} {n}" for key, n in sorted(exempt.items()))
        )
    return lines + [""]


def format_unowned_open_prs(section: dict) -> list[str]:
    """Always name the state: no unowned PR is a statement too, and unknown is never zero."""
    lines = ["## Open PRs no lane has named (FYI only)", ""]
    if section.get("status") == "disabled":
        return lines + [f"  not run — {section.get('reason', 'disabled')}", ""]
    if section["status"] != "ok":
        lines.append(f"  unowned open PRs: unknown — {section['measurement']}")
    hours = section["window_hours"]
    if section["suspect"]:
        lines.append(
            f"  unowned open PRs: {section['suspect']} SUSPECT "
            f"(no lane round named them in {hours}h; idle a day or more)"
        )
        for row in section["rows"][:10]:
            notes = []
            if row["closes"]:
                notes.append("closes " + ", ".join(row["closes"]))
            else:
                notes.append("closes no issue")
            if row["route_labels"]:
                notes.append("labels " + ", ".join(row["route_labels"]))
            lines.append(
                f"    {row['repo']}#{row['number']} ({row['branch']}): idle "
                f"{row['idle_days']}d; " + "; ".join(notes)
            )
        if section["suspect"] > 10:
            lines.append(f"    ... and {section['suspect'] - 10} more in the JSON report")
    elif section["status"] == "ok":
        lines.append(
            f"  unowned open PRs: none in {section['repos_checked']} repos "
            f"(lane rounds read over {hours}h)"
        )
    if section.get("held"):
        lines.append(f"  held by a hold label, not counted: {len(section['held'])}")
        for row in section["held"][:5]:
            lines.append(
                f"    {row['repo']}#{row['number']}: {', '.join(row['held_by'])}; "
                f"idle {row['idle_days']}d"
            )
    if section.get("window_note"):
        lines.append(f"  note: {section['window_note']}")
    return lines + [""]


def format_capacity_shed(section: dict) -> list[str]:
    """The shed markers in words. It ALWAYS prints, because no seat shed is a statement too."""
    lines = ["## Capacity shed markers (FYI only; nothing here removes a marker)", ""]
    if section.get("status") != "ok":
        return lines + [f"  NOT MEASURED — {section.get('measurement', 'no reason recorded')}", ""]
    markers = section["markers"]
    if not markers:
        return lines + [f"  no seat is shed: no marker in {section['dir']}", ""]
    lines.append(f"  {len(markers)} marker(s) in {section['dir']}; {section['suspect']} SUSPECT")
    for row in markers:
        if not row["read_by_capacity"]:
            lines.append(f"    {row['agent']}  inert: capacity reads no seat by this name")
            continue
        lines.append(f"    {row['agent']}  {row['reason']}")
        if row["suspect"] is not None:
            lines.append(f"        SUSPECT — {row['suspect']}")
    return lines + [""]


def _selftest_stale_runners() -> None:
    """A sync does not reach a process that has already imported the code."""
    import tempfile

    # `ps` etime, all four shapes, including the one that must refuse rather than guess.
    assert _etime_seconds("07:19:52") == 26392
    assert _etime_seconds("04:30") == 270
    assert _etime_seconds("1-02:03:04") == 93784
    assert _etime_seconds("bogus") is None

    # An empty mirror yields nothing: no mtime means no claim, never "everything is stale".
    with tempfile.TemporaryDirectory(prefix="switch-review-mirror-") as td:
        assert stale_runners(mirror=Path(td)) == []

    # DETERMINISTIC CLASSIFICATION, exercised with no dependence on the real process table. Until
    # 2026-08-23 the only coverage of the compare-and-classify path needed a live process running
    # mirror code, so on any CI runner this selftest returned early and the logic below could
    # regress unseen -- the normal case going unchecked, which is the exact hole verify.py exists
    # to close. A fabricated `ps` line plus a controlled mirror mtime pins both directions.
    with tempfile.TemporaryDirectory(prefix="switch-review-fake-") as td:
        fake_mirror = Path(td)
        stamp = fake_mirror / "dispatcher.py"
        stamp.write_text("# mirror code\n", encoding="utf-8")
        mtime = 1_800_000_000.0
        os.utime(stamp, (mtime, mtime))
        real_run = subprocess.run

        def fake_ps(*_a, **_k):
            class R:
                stdout = f"  4242    07:19:52 python3 {fake_mirror}/dispatcher.py --tick\n"

            return R()

        subprocess.run = fake_ps
        try:
            age = 7 * 3600 + 19 * 60 + 52  # the etime above, in seconds
            # STALE: the process started one hour BEFORE the mirror was written.
            rows = stale_runners(now=mtime + age - 3600, mirror=fake_mirror)
            assert len(rows) == 1, rows
            assert rows[0]["pid"] == "4242", rows
            assert rows[0]["stale_by_hours"] == 1.0, rows
            assert rows[0]["reason"], "a stale runner must say why it is stale"
            # NOT STALE: the same process started one hour AFTER the mirror was written.
            assert stale_runners(now=mtime + age + 3600, mirror=fake_mirror) == []

            # An unparseable etime must be skipped, never guessed at.
            def fake_ps_bogus(*_a, **_k):
                class R:
                    stdout = f"  4242    bogus python3 {fake_mirror}/dispatcher.py\n"

                return R()

            subprocess.run = fake_ps_bogus
            assert stale_runners(now=mtime + age, mirror=fake_mirror) == []
        finally:
            subprocess.run = real_run

    live = stale_runners()
    if not live:
        # Prerequisite absent (nothing is running from the mirror), NAMED rather than silently
        # passing -- the comparison below needs a real process to compare against.
        print(
            "switch_review: stale-runner comparison skipped (no process running mirror code)",
            file=sys.stderr,
        )
        return
    # THE COMPARISON, exercised in both directions against the real process table: shift `now`
    # forward far enough that every process appears to have started AFTER the mirror was written,
    # and nothing may be reported stale. Without this the check could report every process forever
    # and still look correct.
    assert (
        stale_runners(now=time.time() + 20 * 365 * 86400) == []
    ), "a process started after the mirror was written is not stale"
    for row in live:
        assert row["stale_by_hours"] >= 0 and row["pid"].isdigit(), row
        assert row["reason"], "a stale runner must say why it is stale"


def _selftest_fleet_gates() -> None:
    """Template-delivery chain latched when promote and canaries both exceed the horizon."""
    now = 1_700_000_000
    promote_ts = datetime.fromtimestamp(now - 8 * 86400, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    canary_ts = datetime.fromtimestamp(now - 8 * 86400, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    cont_ts = datetime.fromtimestamp(now - 12 * 3600, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    maint68_runs = json.dumps(
        [
            {
                "databaseId": 68001,
                "displayTitle": "Maint 68 promote consumers",
                "conclusion": "success",
                "createdAt": promote_ts,
                "status": "completed",
            }
        ]
    )
    pr_list = json.dumps(
        [
            {
                "number": 42,
                "headRefName": "sync/workflows-candidate",
                "createdAt": canary_ts,
                "statusCheckRollup": {"state": "FAILURE", "contexts": []},
                "isDraft": False,
            }
        ]
    )
    review_threads = json.dumps(
        {
            "data": {
                "repository": {
                    "pullRequest": {
                        "reviewThreads": {"nodes": [{"isResolved": False}]},
                    }
                }
            }
        }
    )
    maint82_runs = json.dumps(
        [
            {
                "databaseId": 82001,
                "conclusion": "success",
                "createdAt": cont_ts,
                "status": "completed",
            }
        ]
    )
    maint82_log = f"setup\n{CONTINUATION_LOG_MARKER} candidate-lane\n"

    def fake_gh(args, *, timeout_s=30):
        if args[:2] == ["run", "list"] and MAINT_68_WORKFLOW in args:
            return True, maint68_runs, ""
        if args[:2] == ["run", "list"] and MAINT_82_WORKFLOW in args:
            return True, maint82_runs, ""
        if args[:2] == ["pr", "list"]:
            return True, pr_list, ""
        if args[:2] == ["api", "graphql"] and "reviewThreads" in " ".join(args):
            return True, review_threads, ""
        if args[:2] == ["run", "view"] and "--log" in args:
            return True, maint82_log, ""
        return False, "", f"unmeasured: unexpected gh call {args!r}"

    def repos():
        return ["stranske/Example"]

    rep = fleet_gates(now=now, gh_fn=fake_gh, repos_fn=repos)
    assert rep["suspect"], rep
    assert "promote stale 8.0d" in rep["suspect_reason"], rep["suspect_reason"]
    assert "open canaries 1 (drainable 0)" in rep["suspect_reason"], rep["suspect_reason"]
    assert "clears when" in rep["clear_paths"], rep

    text = format_report(
        {
            "generated_at": now,
            "review_days": REVIEW_DAYS,
            "held_off": [],
            "on_but_idle": [],
            "unconditioned": [],
            "stale_runners": [],
            "mirror_drift": {"status": "ok"},
            "fleet_gates": rep,
            "raise_count": 0,
        }
    )
    assert "SUSPECT" in text, text
    assert "drainable=0" in text, text
    assert "Nothing due" not in text, text

    def fail_gh(args, *, timeout_s=30):
        return False, "", "unmeasured: auth required"

    bad = fleet_gates(now=now, gh_fn=fail_gh, repos_fn=repos)
    assert bad["promote"]["measurement"].startswith("unmeasured"), bad
    assert bad["canaries"]["open_count"] is None, bad
    assert bad["canaries"]["drainable_count"] is None, bad

    young_ts = datetime.fromtimestamp(now - 2 * 86400, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    young_pr_list = json.dumps(
        [
            {
                "number": 7,
                "headRefName": "sync/workflows-delivery",
                "createdAt": young_ts,
                "statusCheckRollup": {"state": "SUCCESS", "contexts": []},
                "isDraft": False,
            }
        ]
    )

    def young_gh(args, *, timeout_s=30):
        if args[:2] == ["run", "list"] and MAINT_68_WORKFLOW in args:
            return True, maint68_runs, ""
        if args[:2] == ["run", "list"] and MAINT_82_WORKFLOW in args:
            return True, maint82_runs, ""
        if args[:2] == ["pr", "list"]:
            return True, young_pr_list, ""
        if args[:2] == ["api", "graphql"] and "reviewThreads" in " ".join(args):
            return (
                True,
                json.dumps(
                    {
                        "data": {
                            "repository": {
                                "pullRequest": {"reviewThreads": {"nodes": []}},
                            }
                        }
                    }
                ),
                "",
            )
        if args[:2] == ["run", "view"] and "--log" in args:
            return True, maint82_log, ""
        return False, "", f"unmeasured: unexpected gh call {args!r}"

    young = fleet_gates(now=now, gh_fn=young_gh, repos_fn=repos)
    assert not young[
        "suspect"
    ], "SUSPECT must require a canary older than the horizon, not merely an open canary"


def _selftest_maint_68_registry_fallback() -> None:
    """Offline registry reads use the full Workflows static list and say so in the report."""
    assert len(MAINT_68_REGISTRY_FALLBACK) == 17, len(MAINT_68_REGISTRY_FALLBACK)
    assert "stranske/Orchestrator" in MAINT_68_REGISTRY_FALLBACK

    def offline_gh(args, *, timeout_s=30):
        if args[0] == "api" and "maint-68-sync-consumer-repos.yml" in args[1]:
            return False, "", "unmeasured: offline"
        if args[:2] == ["pr", "list"]:
            return True, "[]", ""
        if args[:2] == ["run", "list"]:
            return True, "[]", ""
        if args[:2] == ["api", "graphql"]:
            return (
                True,
                json.dumps(
                    {"data": {"repository": {"pullRequest": {"reviewThreads": {"nodes": []}}}}}
                ),
                "",
            )
        raise AssertionError(f"unexpected gh call in maint-68 fallback selftest: {args!r}")

    now = 1_728_547_200  # 2024-10-10T12:00:00Z
    repos, reason = _registered_consumer_repos(gh_fn=offline_gh)
    assert repos == list(MAINT_68_REGISTRY_FALLBACK), repos
    assert reason.startswith("unmeasured:"), reason
    fleet = fleet_gates(now=now, gh_fn=offline_gh, repos_fn=None)
    canaries = fleet["canaries"]
    assert canaries.get("registry_fallback") is True, canaries
    assert canaries.get("repos_checked") == 17, canaries
    text = format_report(
        {
            "review_days": REVIEW_DAYS,
            "raise_count": 0,
            "held_off": [],
            "on_but_idle": [],
            "unconditioned": [],
            "fleet_gates": fleet,
        }
    )
    assert "used static fallback" in text, text
    assert "17 repositories" in text, text


def _selftest_fleet_delivery_readers() -> None:
    """Gate cancellation share and out-of-order PR updates."""
    import re

    now = 1_793_836_800
    gate_payload = json.dumps(
        [
            {
                "total_count": 2,
                "workflow_runs": [
                    {"conclusion": "cancelled"},
                    {"conclusion": "success"},
                ],
            }
        ]
    )

    def gate_gh(args, *, timeout_s=GH_TIMEOUT_S):
        if args and args[0] == "api" and "pr-00-gate.yml/runs" in args[1]:
            return True, gate_payload, ""
        raise AssertionError(f"unexpected gh call {args!r}")

    cancel = _fleet_gate_cancellations(gate_gh, now)
    assert re.search(r"\d+% cancelled \(\d+ runs;", cancel["value"]), cancel
    assert "split not available" in cancel["value"], cancel

    prs = [
        {"number": 1, "updated_at": "2026-11-04T11:59:00Z"},
        {"number": 2, "updated_at": "2026-11-04T12:00:00Z"},
    ]

    def prs_gh(args, *, timeout_s=GH_TIMEOUT_S):
        assert args[0] == "api" and args[1].endswith("&page=1"), args
        return True, json.dumps(prs), ""

    assert _fleet_recent_prs(prs_gh, "stranske/Orchestrator", now) == prs


def _selftest() -> None:
    global _GH_CALL_RUNNER
    _selftest_stale_runners()
    _selftest_fleet_gates()
    _selftest_maint_68_registry_fallback()
    _selftest_fleet_delivery_readers()
    # NO NETWORK. `review()` runs `fleet_gates` with the real `gh` unless a runner is injected, and
    # nothing in `_selftest_review` asserts on the fleet gates (`_selftest_fleet_gates` owns those,
    # with its own fakes), so every `review()` there was a live sweep of the consumer fleet.
    gh_calls: list = []

    def no_network(args, *, timeout_s=GH_TIMEOUT_S):
        gh_calls.append(args)
        return False, "", "unmeasured: the selftest has no network"

    saved_runner, _GH_CALL_RUNNER = _GH_CALL_RUNNER, no_network
    try:
        _selftest_review(gh_calls)
    finally:
        _GH_CALL_RUNNER = saved_runner
    _selftest_gate_expiry()
    _selftest_capacity_shed()
    _selftest_checks_all_green_list_form()
    _selftest_comparative_line()
    _selftest_worktree_git_refusals()
    proof: dict = {
        "status": "ok",
        "generated_at": 1_800_000_000,
        "rows": [
            {
                "capability_id": "test-cap",
                "findings": ["overdue"],
                "last_heartbeat": 1,
                "step_evidence": [
                    {
                        "step": "test",
                        "stamp_mtime": 1_799_999_940,
                        "stamp_age_seconds": 60,
                        "stale_after_seconds": 86400,
                        "artifact_mtime": None,
                        "artifact_path": None,
                    }
                ],
            }
        ],
    }
    assert "heartbeat silent, step ran" in "\n".join(_firing_lines(proof))
    proof["rows"][0]["step_evidence"][0]["stamp_age_seconds"] = 30 * 86400
    text = "\n".join(_firing_lines(proof))
    assert "step last ran" in text and "heartbeat silent, step ran" not in text
    assert "UNKNOWN" in "\n".join(_firing_lines({"status": "unknown", "reason": "absent"}))
    assert "candidates 0 of 0" in adversarial_shape_line(
        {
            "status": "ok",
            "shape_candidates": 0,
            "population": 0,
            "label_candidates": 0,
            "unknown": 0,
        }
    )
    assert "unmeasured" in adversarial_shape_line({"status": "unknown"})

    print(
        "switch_review.py selftest: OK (held-off raised, ON-but-idle re-raised after the window, "
        "recently-triggering stays silent, a consult trial is named and not counted, "
        "'0' is off and prints apart from unset, dry-run inert, "
        "fleet_gates SUSPECT rule, fleet delivery cancel share, "
        "switch_states is the review's rows without the sweep, review writes no ledger, an idle "
        "bootstrap row carries its drain read from a sandbox, the expiry notice names soon/lapsed "
        "rows and states its drained and unmeasured states, the shed sweep names each marker's "
        "drain and removes none, the worktree-git section prints its zero and counts both writers)"
    )


def _selftest_checks_all_green_list_form() -> None:
    """#2179: `gh pr list` rolls checks up as a list; unknown when empty, not the old false negative."""
    green = [
        {"status": "COMPLETED", "conclusion": "SUCCESS", "name": "gate", "workflowName": "CI"},
        {"status": "COMPLETED", "conclusion": "NEUTRAL", "name": "hdr", "workflowName": ""},
        {"context": "Gate / gate", "state": "SUCCESS"},
    ]
    assert _checks_all_green(green) is True
    # Same four kinds as tests/test_switch_review_bootstrap_drain.py REAL_CHECKS (2026-12-28 sample).
    real = [
        {
            "__typename": "CheckRun",
            "conclusion": "SUCCESS",
            "name": "Evaluate keepalive loop",
            "startedAt": "2026-12-28T20:16:48Z",
            "status": "COMPLETED",
            "workflowName": "Agents Gate Followups",
        },
        {
            "__typename": "CheckRun",
            "conclusion": "SKIPPED",
            "name": "check",
            "startedAt": "2026-12-28T20:02:22Z",
            "status": "COMPLETED",
            "workflowName": "Agents Verifier",
        },
        {
            "__typename": "CheckRun",
            "conclusion": "NEUTRAL",
            "name": "Header rules - stranske-trip-planner",
            "startedAt": "2026-12-28T20:02:23Z",
            "status": "COMPLETED",
            "workflowName": "",
        },
        {
            "__typename": "StatusContext",
            "context": "Gate / gate",
            "startedAt": "2026-12-28T20:32:34Z",
            "state": "SUCCESS",
        },
    ]
    assert _checks_all_green(real) is True
    assert _checks_all_green([{**real[0], "conclusion": "FAILURE"}, *real[1:]]) is False
    assert (
        _checks_all_green(
            [{"status": "COMPLETED", "conclusion": "FAILURE", "name": "gate", "workflowName": "CI"}]
        )
        is False
    )
    assert _checks_all_green([]) is None
    assert _checks_all_green(None) is None


def _selftest_comparative_line() -> None:
    """The comparative line prints a measured block verbatim and an unmeasured one with reasons."""
    import tempfile

    import comparative
    import feedback

    measured = {
        "classes_differing": 1,
        "window_days": comparative.WINDOW_DAYS,
        "lambda": {"codex": 0.25, "claude": 0.0},
        "status": "optimal",
        "reasons": [],
    }
    line = comparative_routing_line({"comparative": measured})
    assert line.startswith("comparative routing: classes_differing 1 "), line
    assert "codex 0.25" in line and "status optimal" in line and "unmeasured" not in line, line
    with tempfile.TemporaryDirectory(prefix="switch-review-comparative-") as directory:
        root = Path(directory)
        saved = (comparative.history_path, feedback.resolve_db_path)
        comparative.history_path = lambda *a: root / "absent.ndjson"
        feedback.resolve_db_path = lambda *a: root / "absent.db"
        try:
            fallback = comparative_routing_line({})
        finally:
            comparative.history_path, feedback.resolve_db_path = saved
    assert "status inputs_unmeasured" in fallback and "— unmeasured;" in fallback, fallback


def _selftest_capacity_shed() -> None:
    """Each marker named with its drain; drained and unmeasured print apart; nothing is removed."""
    import tempfile

    now, day = 1_800_000_000.0, 86400
    with tempfile.TemporaryDirectory(prefix="switch-review-shed-") as td:
        shed_dir = Path(td) / "capacity-shed"
        # DRAINED, by construction: a directory nothing ever wrote reads as no seat shed...
        none = capacity_shed(now=now, shed_dir=shed_dir)
        assert none["status"] == "ok" and none["markers"] == [] and none["suspect"] == 0, none
        assert "no seat is shed" in "\n".join(format_capacity_shed(none))
        # ...and one that cannot be listed is NOT MEASURED, never drained.
        (Path(td) / "a-file").write_text("")
        unlisted = capacity_shed(now=now, shed_dir=Path(td) / "a-file")
        assert unlisted["status"] == "unknown", unlisted
        assert "NOT MEASURED" in "\n".join(format_capacity_shed(unlisted))
        shed_dir.mkdir()
        active = {"expires_at": now + 3600, "incident_id": "i1", "category": "quota"}
        (shed_dir / "codex").write_text(json.dumps({**active, "created_at": now}))
        (shed_dir / "claude").write_text("")  # stood down by hand, 20 days ago
        os.utime(shed_dir / "claude", (now - 20 * day, now - 20 * day))
        (shed_dir / "cursor").write_text(json.dumps({"expires_at": now - 2 * day}))
        (shed_dir / "claude_code").write_text("")  # no seat by that name
        (shed_dir / ".codex.tmp").write_text("{}")  # a write in progress
        (shed_dir / "archive").mkdir()
        before = sorted(path.name for path in shed_dir.iterdir())
        rep = capacity_shed(now=now, shed_dir=shed_dir)
        assert sorted(path.name for path in shed_dir.iterdir()) == before, "the sweep removed one"
        rows = {row["agent"]: row for row in rep["markers"]}
        assert sorted(rows) == ["claude", "claude_code", "codex", "cursor"], rows
        assert rows["codex"]["suspect"] is None and "shed until" in rows["codex"]["reason"], rows
        assert "held by hand for 20.0d" in (rows["claude"]["suspect"] or ""), rows["claude"]
        assert "still on disk" in (rows["cursor"]["suspect"] or ""), rows["cursor"]
        assert rows["claude_code"]["read_by_capacity"] is False, rows["claude_code"]
        assert rows["claude_code"]["suspect"] is None and rep["suspect"] == 2, rep
        text = "\n".join(format_capacity_shed(rep))
        assert "2 SUSPECT" in text and "claude_code  inert" in text, text


def _selftest_worktree_git_refusals() -> None:
    import tempfile

    now = 1_800_000_000
    with tempfile.TemporaryDirectory() as td:
        log, gc = Path(td) / "refusals.jsonl", Path(td) / "gc.log"
        zero = worktree_git_refusals(now=now, log_path=log, gc_log=gc)
        text = "\n".join(format_worktree_git_refusals(zero))
        assert "worktree-git refusals: 0 in 7d (no refusal ever recorded" in text, text
        assert "pointer skips: NOT MEASURED" in text, text
        log.write_text(
            json.dumps({"ts": now - 60, "worktree": "/w/a"})
            + "\n"
            + json.dumps({"ts": now - 8 * 86400, "worktree": "/w/old"})
            + "\nnot json\n"
        )
        gc.write_text(
            "fatal: noise\n2027-01-15T07:00:00Z lane-worktree-gc skip-git worktree=/w/g reason=x\n"
        )
        rep = worktree_git_refusals(now=now, log_path=log, gc_log=gc)
        assert rep["refusals"]["count"] == 1 and rep["refusals"]["latest"] == ["/w/a"], rep
        assert rep["refusals"]["malformed"] == 1, rep
        assert rep["gc_skips"]["count"] == 1 and rep["gc_skips"]["latest"] == ["/w/g"], rep
        text = "\n".join(format_worktree_git_refusals(rep))
        assert "refusals: 1 in 7d (latest: /w/a)" in text and "re-provision" in text, text


def _selftest_gate_expiry() -> None:
    import tempfile

    now, day = 1_700_000_000, 86400
    with tempfile.TemporaryDirectory(prefix="switch-review-expiry-") as td:
        reg = Path(td) / "capabilities.json"

        def row(cap_id: str, **fields) -> dict:
            rec = capabilities._blank_capability(cap_id)
            rec.update({"status": "wired", **fields})
            return rec

        def expired(cap_id: str, days_ago: int, reason: str) -> dict:
            event = {"timestamp": now - days_ago * day, "type": "transition", "from": "wired"}
            return row(
                cap_id,
                status="retired",
                expiry=now - days_ago * day,
                event_history=[{**event, "to": "retired", "reason": reason}],
            )

        timeout = capabilities.EXPIRY_RETIREMENT_REASON
        capabilities.save(
            {
                "soon": row("soon", expiry=now + 3 * day),
                "later": row("later", expiry=now + 40 * day),
                "lapsed": expired("lapsed", 2, timeout),
                "decided": expired("decided", 2, "no longer wanted"),
                "long-gone": expired("long-gone", GATE_EXPIRY_NOTICE_DAYS + 1, timeout),
                "no-expiry": row("no-expiry"),
            },
            reg,
        )
        before = reg.read_bytes()
        got = gate_expiry(now=now, path=reg)
        assert reg.read_bytes() == before, "the expiry notice wrote the ledger it reads"
        assert [r["capability_id"] for r in got["expiring"]] == ["soon"], got["expiring"]
        assert [r["capability_id"] for r in got["lapsed"]] == ["lapsed"], got["lapsed"]
        assert got["rows_with_expiry"] == 2 and got["renewable"] == 2, got
        assert got["next_expiry"]["capability_id"] == "later", got["next_expiry"]
        assert "renew --name soon" in got["expiring"][0]["renew"], got["expiring"][0]
        text = "\n".join(format_gate_expiry(got))
        assert "soon" in text and "lapsed" in text and "decided" not in text, text

        # DRAINED is a statement, not silence; UNMEASURED is not drained.
        capabilities.save({"later": row("later", expiry=now + 40 * day)}, reg)
        drained = gate_expiry(now=now, path=reg)
        assert not drained["expiring"] and not drained["lapsed"], drained
        assert "the next is later on" in "\n".join(format_gate_expiry(drained))
        capabilities.save({"no-expiry": row("no-expiry")}, reg)
        none = "\n".join(format_gate_expiry(gate_expiry(now=now, path=reg)))
        assert "no live ledger row carries an expiry" in none, none
        missing = gate_expiry(now=now, path=Path(td) / "absent.json")
        assert missing["status"] == "unknown", missing
        assert "NOT MEASURED" in "\n".join(format_gate_expiry(missing))
        assert not (Path(td) / "absent.json").exists(), "the notice created a ledger"


def _selftest_review(gh_calls: list) -> None:
    import tempfile
    from pathlib import Path

    import feature_goals

    def fake_goals(stamp):
        return feature_goals.drift([], stamp)

    now = 1_700_000_000
    with tempfile.TemporaryDirectory(prefix="switch-review-") as td:
        reg = Path(td) / "capabilities.json"
        caps = {}
        for cap_id in SWITCH_CAPABILITY.values():
            rec = capabilities._blank_capability(cap_id)
            rec["status"] = "generated"
            caps[cap_id] = rec
        capabilities.save(caps, reg)
        saved_ledger = reg.read_bytes()

        # ALL OFF -> each with a recorded criterion is raised as a pending decision, except a switch
        # whose capability is retired: that one is decided (the bootstrap since 2026-11-28, the
        # exploration mode since 2026-12-22, runtime-ac-checks since 2026-12-30).
        rep = review(now=now, env={}, path=reg, feature_goals_fn=fake_goals)
        flags = {r["flag"] for r in rep["held_off"]}
        decided = {f for f, c in SWITCH_CAPABILITY.items() if c in _not_live_capabilities(reg)[0]}
        assert decided == {
            "ORCH_REDIRECT_APPLY_BOOTSTRAP",
            "ORCH_EXPLORATION_MODE",
            "ORCH_RANGE_LANE_ROLLOUT",
            "ORCH_RUNTIME_AC_ALLOW_COMMANDS",
        }, decided
        assert flags == set(SWITCH_CAPABILITY) - decided, flags
        assert not rep["on_but_idle"], rep["on_but_idle"]
        # Switches WITH a criterion must be distinguishable from those without. Every real switch
        # now HAS one (that gap was closed 2026-08-20), so the mechanism is tested with a synthetic
        # flag — otherwise this assertion would quietly go vacuous the moment a gap is fixed.
        assert not rep["unconditioned"], f"a real switch lost its criterion: {rep['unconditioned']}"
        saved_map = dict(SWITCH_CAPABILITY)
        try:
            SWITCH_CAPABILITY["ORCH_SYNTHETIC_NO_CRITERION"] = "frontend-verifier"
            gap = review(now=now, env={}, path=reg, feature_goals_fn=fake_goals)
            assert gap["unconditioned"] == ["ORCH_SYNTHETIC_NO_CRITERION"], gap["unconditioned"]
            assert "NO recorded criterion" in format_report(gap)
        finally:
            SWITCH_CAPABILITY.clear()
            SWITCH_CAPABILITY.update(saved_map)
        assert "ORCH_FRONTEND_VERIFY_START_BROWSER" not in rep["unconditioned"], rep[
            "unconditioned"
        ]

        # THE RANGE-LANE CASE: ON, but the capability recorded nothing -> re-raised.
        env = {"ORCH_FRONTEND_VERIFY_START_BROWSER": "1"}
        rep2 = review(now=now, env=env, path=reg, feature_goals_fn=fake_goals)
        idle = {r["flag"] for r in rep2["on_but_idle"]}
        assert idle == {"ORCH_FRONTEND_VERIFY_START_BROWSER"}, idle
        assert "ORCH_FRONTEND_VERIFY_START_BROWSER" not in {r["flag"] for r in rep2["held_off"]}
        text = format_report(
            {
                **rep2,
                "comparative": {
                    "classes_differing": 0,
                    "window_days": 14,
                    "lambda": {},
                    "status": "not_testable_slack",
                    "reasons": ["capacity constraints are slack"],
                },
            }
        )
        assert "ON but not triggering" in text and "range-lane failure mode" in text
        # The complete report carries the comparative line once (integration, not the helper).
        assert text.count("comparative routing: classes_differing unmeasured") == 1, text
        assert (
            "status not_testable_slack — unmeasured; capacity constraints are slack" in text
        ), text
        # ...and the three reviews above were REPORTS: none wrote the ledger. It lacks every
        # declared gate row, so the writing loader would have seeded them all into it on the first.
        assert reg.read_bytes() == saved_ledger, "review() wrote the capability ledger it reads"

        def invoked(*events: tuple[int, str]) -> None:
            # As heartbeats record them: each invocation event, and the field the newest moves.
            row = caps["frontend-verifier"]
            row["event_history"] = [
                {"timestamp": stamp, "type": "invocation", "ref": ref} for stamp, ref in events
            ]
            row["last_invocation"] = max(stamp for stamp, _ in events)
            capabilities.save(caps, reg)

        # ON and RECENTLY triggering -> silent, no question.
        invoked((now - 2 * 86400, "routing-decision.json"))
        rep3 = review(now=now, env=env, path=reg, feature_goals_fn=fake_goals)
        assert not rep3["on_but_idle"], rep3["on_but_idle"]

        # ON but last invocation just past the window -> raised again. This is the component that
        # makes "turned it on and forgot" impossible.
        invoked((now - (REVIEW_DAYS + 1) * 86400, "routing-decision.json"))
        rep4 = review(now=now, env=env, path=reg, feature_goals_fn=fake_goals)
        assert {r["flag"] for r in rep4["on_but_idle"]} == {
            "ORCH_FRONTEND_VERIFY_START_BROWSER"
        }, rep4
        assert rep4["on_but_idle"][0]["idle_days"] == REVIEW_DAYS + 1
        assert rep4["on_but_idle"][0]["trials_excluded"] == 0, "plain idleness, measured"
        assert "not counted" not in format_report(rep4), format_report(rep4)

        # ...and a CONSULT TRIAL since then is not the switch doing anything: still idle, from the
        # same invocation, with the trial named beside the idleness rather than hidden in it.
        invoked(
            (now - (REVIEW_DAYS + 1) * 86400, "routing-decision.json"),
            (now - 86400, capabilities.ADVICE_REF_PREFIX + "0123456789ab"),
        )
        trialled = review(now=now, env=env, path=reg, feature_goals_fn=fake_goals)["on_but_idle"]
        assert [r["flag"] for r in trialled] == ["ORCH_FRONTEND_VERIFY_START_BROWSER"], trialled
        assert trialled[0]["idle_days"] == REVIEW_DAYS + 1, trialled[0]
        assert (trialled[0]["trials_excluded"], trialled[0]["newest_trial_days"]) == (1, 1.0)
        assert "1 consult trial, the newest 1.0d ago, inside the" in not_counted_phrase(trialled[0])

        # "0" counts as off, not on.
        rep5 = review(
            now=now,
            env={"ORCH_FRONTEND_VERIFY_START_BROWSER": "0"},
            path=reg,
            feature_goals_fn=fake_goals,
        )
        assert "ORCH_FRONTEND_VERIFY_START_BROWSER" in {r["flag"] for r in rep5["held_off"]}
        # ...and does not PRINT as unset: each row names its value and where that came from.
        by_flag = {r["flag"]: r for r in rep5["held_off"]}
        zero, unset = (
            by_flag["ORCH_FRONTEND_VERIFY_START_BROWSER"],
            by_flag["ORCH_STRATEGY_EXPERIMENT"],
        )
        assert (zero["value"], zero["value_source"]) == ("0", "explicit"), zero
        assert (unset["value"], unset["value_source"]) == (None, "explicit"), unset
        assert value_phrase(zero) != value_phrase(unset), (value_phrase(zero), value_phrase(unset))

        # Dry run never writes, and the default is always conservative.
        # raise_questions covers BOTH lists, so the ON-but-idle switch appears alongside the
        # held-off ones; what matters is that the idle one is not dropped.
        out = raise_questions(rep4, dry_run=True)
        assert out["dry_run"], out
        assert "ORCH_FRONTEND_VERIFY_START_BROWSER" in out["raised"], out
        # Every row is either asked or named as not decision-ready, never dropped; a held row is
        # not decision-ready only when its criterion reads UNMET (no reader: never "revisited").
        ready = len(out["raised"]) + len(out["not_decision_ready"])
        assert ready == len(rep4["held_off"]) + len(rep4["on_but_idle"]), out
        unmet = {r["flag"] for r in rep4["held_off"] if r["criterion_state"] == "unmet"}
        assert {r["flag"] for r in out["not_decision_ready"]} == unmet, out
        # A criterion the machine reads UNMET is never asked; the same row reading MET is.
        probe = {
            "flag": "ORCH_EXPLORATION_MODE",
            "capability": "c",
            "state": "off",
            "value_source": "explicit",
            "criterion": "x",
        }
        held = {"held_off": [{**probe, "criterion_state": "unmet"}], "on_but_idle": []}
        assert raise_questions(held, dry_run=True)["raised"] == [], "an unmet criterion was asked"
        held["held_off"][0]["criterion_state"] = "met"
        assert raise_questions(held, dry_run=True)["raised"] == ["ORCH_EXPLORATION_MODE"]
        # A decided switch asked about recently waits for its revisit, then comes back.
        held["held_off"][0]["criterion_state"] = "unevaluated"
        recent = raise_questions(held, dry_run=True, now=now, last_asked=lambda _f: now - 86400)
        assert recent["raised"] == [] and recent["not_decision_ready"], recent
        stale = now - (CRITERION_REVISIT_DAYS + 1) * 86400
        due = raise_questions(held, dry_run=True, now=now, last_asked=lambda _f: stale)
        assert due["raised"] == ["ORCH_EXPLORATION_MODE"], due

        # THE ROWS WITHOUT THE SWEEP. `switch_states` is what a consumer reads instead of `review()`
        # (`capability_propensity.declared_facts`), so it must return exactly the review's rows —
        # one owner, one reading — and nothing else: no gh call, and no heartbeat, because reading
        # the rows is not a switch review and must not be credited as one.
        beats: list = []
        real_beat = globals()["_capability_heartbeat"]
        globals()["_capability_heartbeat"] = lambda *a, **k: beats.append(a)
        # The bootstrap is ON as well, so a row that carries a DRAIN is held to the same rules. Its
        # drain is read from a sandbox (no corpus, a fresh plan with no candidates), never the live
        # files: `_redirect_bootstrap_inputs` is the one seam all three paths come through.
        plan = Path(td) / "stage2-plan.json"
        plan.write_text(json.dumps({"generated_at": now - 60, "plans": []}), encoding="utf-8")
        sandbox = {
            "corpus_path": Path(td) / "corpus.jsonl",
            "plan_path": plan,
            "report_dir": Path(td) / "reports",
        }
        real_inputs = globals()["_redirect_bootstrap_inputs"]
        globals()["_redirect_bootstrap_inputs"] = lambda: dict(sandbox)
        both_on = {**env, "ORCH_REDIRECT_APPLY_BOOTSTRAP": "1"}
        try:
            calls_before = len(gh_calls)
            swept = review(now=now, env=both_on, path=reg, feature_goals_fn=fake_goals)
            # POSITIVE CONTROL: the injected runner IS the seam the sweep uses, and the heartbeat
            # stub IS the one it calls, or the two "none" assertions below would be vacuous.
            assert len(gh_calls) > calls_before, "the injected runner is not the sweep's gh seam"
            assert beats, "the heartbeat stub is not the one review() calls"
            calls_before, beats_before = len(gh_calls), len(beats)
            rows = switch_states(now=now, env=both_on, path=reg)
            assert len(gh_calls) == calls_before, "switch_states reached gh: it is not the sweep"
            assert (
                len(beats) == beats_before
            ), "switch_states heartbeated: a consumer's read is not a review"
        finally:
            globals()["_capability_heartbeat"] = real_beat
            globals()["_redirect_bootstrap_inputs"] = real_inputs
        # The review ANNOTATES its held rows with the criterion reading (`annotate_criteria`);
        # the rows themselves must still be exactly switch_states' rows.
        unannotated = [
            {k: v for k, v in r.items() if k not in CRITERION_ANNOTATIONS}
            for r in swept["held_off"]
        ]
        assert rows == {"held_off": unannotated, "on_but_idle": swept["on_but_idle"]}, rows
        assert rows["held_off"] and rows["on_but_idle"], "both lists populated, or equality is weak"
        drained = [r for r in rows["on_but_idle"] if r["flag"] == "ORCH_REDIRECT_APPLY_BOOTSTRAP"]
        assert drained and drained[0]["drain"]["drainable"] == 0, drained
        assert drained[0]["drain"]["inputs"]["plan_path"] == str(plan), drained[0]["drain"]
        assert "drainable 0 of 0" in format_report(swept), format_report(swept)


# The pool for main()'s independent read-only sections. Four: the gh reads it overlaps stay a
# handful at a time against the account's shared API quota, never a burst. Per-repo loops in those
# sections also use `github_api_observer.map_in_order`, which holds the same four slots process-wide.
SECTION_WORKERS = 4


def _once_per_run(module, name: str, memo: dict):
    """Within the block, `module.name` answers each distinct call once from `memo` and restores the
    original on exit. Only for READ-ONLY functions whose result is a pure reading of the same clock:
    the caller passes the clock, so a different clock is a different key, never a stale answer."""
    original = getattr(module, name)
    lock = threading.Lock()

    def reuse(*args, **kwargs):
        key = (module.__name__, name, args, tuple(sorted(kwargs.items())))
        with lock:
            if key in memo:
                return memo[key]
        value = original(*args, **kwargs)
        with lock:
            return memo.setdefault(key, value)

    @contextlib.contextmanager
    def patched():
        setattr(module, name, reuse)
        try:
            yield
        finally:
            setattr(module, name, original)

    return patched()


@contextlib.contextmanager
def _read_once(memo: dict):
    """The two read-only reports one run read up to three times each: comparative routing (feature
    goals, then the text report) and the #668 pacing numbers (three feature goals on one clock)."""
    import capacity
    import comparative

    with _once_per_run(comparative, "report", memo), _once_per_run(capacity, "pacing_report", memo):
        yield


def _unowned_section(now: float) -> dict:
    """The unowned-PR scan reads live GitHub, so like the fleet measures it belongs to the weekly
    CLI and not to review(); ORCH_UNOWNED_PR_SCAN=0 turns it off (the test suite does)."""
    if os.environ.get("ORCH_UNOWNED_PR_SCAN", "1") == "0":
        return {"status": "disabled", "reason": "ORCH_UNOWNED_PR_SCAN=0"}
    try:
        return unowned_open_prs(now=now)
    except Exception as exc:  # noqa: BLE001 — preserve the weekly report on unavailable evidence
        return {
            "status": "unknown",
            "rows": [],
            "held": [],
            "suspect": 0,
            "repos_checked": 0,
            "window_hours": UNOWNED_WINDOW_S // 3600,
            "measurement": f"unmeasured: scan failed ({type(exc).__name__}: {exc})",
        }


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--json", action="store_true")
    ap.add_argument(
        "--raise",
        dest="do_raise",
        action="store_true",
        help="record owner questions (requires ORCH_SWITCH_REVIEW=1)",
    )
    ap.add_argument(
        "--env",
        choices=("tick", "process"),
        default="tick",
        help=(
            "where switch values come from. tick (the default): as the tick sees them, from "
            "orchestrate.sh's prologue executed with this process's environment inherited, so a "
            "value set here is treated as a real tick treats it. process: this process's "
            "environment alone, a switch it does not set being unset; the tick passes this, "
            "because its environment IS the tick's"
        ),
    )
    ap.add_argument(
        "--text-out",
        metavar="PATH",
        help=(
            "also write the readable report to PATH. The tick passes this beside --json: the JSON "
            "feeds the graders, and the text is what a capability verdict cites (CLAUDE.md §6)"
        ),
    )
    ap.add_argument(
        "--raise-improvement",
        action="store_true",
        help=(
            "record owner questions for capabilities not succeeding on preliminary evidence "
            "(capability_improvement.py; at most 2 a week; ORCH_CAPABILITY_IMPROVE=0 turns it off)"
        ),
    )
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument(
        "--assess-sandbox-fallback",
        action="store_true",
        help="print fallback runs and network-caused assess incompletions for the seven-day window",
    )
    ap.add_argument(
        "--since",
        type=_parse_window_start,
        help="window start as unix seconds or ISO-8601 (the implementation merge instant)",
    )
    ap.add_argument(
        "--until",
        type=_parse_window_start,
        help="exclusive window end as unix seconds or ISO-8601 (requires --since)",
    )
    ap.add_argument("--ledger", help="capacity-ledger.ndjson to read")
    ap.add_argument("--now", type=int, help="unix seconds the window clock uses")
    ap.add_argument(
        "--settle-renewal-conditions",
        action="store_true",
        help="settle renewal conditions on the real ledger (the weekly tick passes it; "
        "without it the section is read only)",
    )
    args = ap.parse_args(argv)
    if (args.since is not None or args.until is not None) and not args.assess_sandbox_fallback:
        ap.error("--since and --until require --assess-sandbox-fallback")
    if args.selftest:
        _selftest()
        return 0
    if args.assess_sandbox_fallback:
        try:
            section = assess_sandbox_fallback_report(
                ledger_path=args.ledger, now=args.now, since=args.since, until=args.until
            )
        except ValueError as exc:
            ap.error(str(exc))
        print(
            json.dumps(section, indent=2) if args.json else format_assess_sandbox_fallback(section)
        )
        return 0
    if args.env == "process":
        env = dict(os.environ)
        sources = {flag: "ambient" if flag in env else "unset" for flag in SWITCH_CAPABILITY}
    else:
        env, sources = env_as_the_tick_sees_it()
    import capability_recurrence_check as recurrence

    if args.env != "process":
        for flag in ("ORCH_DISPATCH_LANE", "ORCH_VALUE_CHAIN_MONITOR"):
            value, source = recurrence.as_the_tick_sees_it(flag)
            sources[flag] = source
            if value is not None:
                env[flag] = value
    # The row is registered by its DECLARATION, not here (2026-10-06): every writing load seeds a
    # KNOWN_DECLARATIONS entry that declares a status (capabilities.declared_row_ids), and an active
    # tick's first command is one, so it exists before this weekly step runs. This caller used to
    # register it itself, and the live mirror ran this caller only once a sync deployed it, which
    # the pre-sync verdict refused for want of the row. Reports and branch tests read with
    # load_declared, so they still never introduce a row into the shared live ledger.
    # The independent read-only sections start together (2026-12-11). Profiled serially on the
    # owner's machine the run took 584 s, 284 s of it waiting on subprocesses: the credential
    # scan's rg (94 s), 178 gh reads in per-repo loops, none overlapping. These four read only
    # (rg, gh, the Brain read-only) and none needs another's result, so they run on a small pool
    # while this thread does the admission section and review(). The pool is bounded so the gh
    # reads it overlaps stay a handful at a time, never a burst.
    import feedback
    import value_chain_monitor  # imported here once, not inside four threads at the same moment
    from backlog import SUPPORTED_REPOS

    started = int(time.time())
    memo: dict = {}
    pool = ThreadPoolExecutor(max_workers=SECTION_WORKERS, thread_name_prefix="switch-review")
    try:
        exposure_future = pool.submit(credential_exposure)
        value_chain_future = None
        if env.get("ORCH_VALUE_CHAIN_MONITOR", "1") != "0":
            repos = list(
                dict.fromkeys(
                    [
                        *SUPPORTED_REPOS,
                        "stranske/Orchestrator",
                        "stranske/Doc-Lineage",
                        "stranske/Deliverable-Render",
                        "stranske/Manager-Mosaic",
                    ]
                )
            )
            value_chain_future = pool.submit(
                value_chain_monitor.collect_inputs,
                now=started,
                gh_fn=_gh_call,
                repos=repos,
                db=feedback.DB_PATH,
            )
        # Like the interpreter audit, host-dependent fleet reads belong to the production CLI, not
        # isolated callers of review(). They read the clock this run started on, which review()
        # also takes as its generated_at within the same second.
        fleet_future = pool.submit(fleet_delivery_measures, now=started)
        unowned_future = pool.submit(_unowned_section, started)
        admission = capability_admission_section(now=int(time.time()), gh=_gh_call)
        value_chain_inputs = None
        if value_chain_future is not None:
            try:
                value_chain_inputs = value_chain_future.result()
            except Exception as exc:  # noqa: BLE001 — retain setup failure in the report
                value_chain_inputs = {
                    "errors": [f"Value-chain setup or input collection failed: {exc}"],
                    "collection_failed": True,
                }
            else:
                # This run's admission verdicts, not last week's artifact: the row grades on the
                # review that judged it.
                value_chain_inputs.setdefault("populations", {})[
                    value_chain_monitor.ADMISSION_CAPABILITY
                ] = {
                    "judged": admission.get("judged"),
                    "enforced": admission.get("enforced"),
                    "enforced_failing": admission.get("enforced_failing"),
                    "catches": admission.get("catches"),
                }
        import feature_goals

        # comparative.report and capacity.pacing_report are read-only and were each computed up to
        # three times per run on the same clock (feature goals, then the text report); one run now
        # reads each once. `memo` is shared with the text render below.
        with _read_once(memo):
            rep = review(
                feature_goals_fn=feature_goals.report,
                env=env,
                sources=sources,
                value_chain_inputs=value_chain_inputs,
                credential_exposure_report=None,
                python_standard_report=python_standard_audit.snapshot(),
                admission_report=admission,
                # Only the weekly tick settles renewal conditions on the real ledger.
                settle_renewal_conditions=args.settle_renewal_conditions,
            )
            # FYI only and outside every count (see review()); it joins the report once its rg
            # scan, the longest single read, has finished alongside review().
            exposure = exposure_future.result()
            if exposure is not None:  # review() omitted an absent scan; so does this
                rep["credential_exposure"] = exposure
            rep["fleet_delivery_measures"] = fleet_future.result()
            rep["lane_hooks"] = lane_hooks_section()
            # After both of its inputs (the value chain and the lane hooks): which capabilities
            # are not succeeding once there is preliminary evidence, raised as owner questions
            # about improving them (owner direction, 2026-12-04). The weekly conversation task
            # puts them in front of the owner.
            try:
                import capability_improvement

                rep["capability_improvement"] = capability_improvement.section(
                    rep, raise_questions=args.raise_improvement
                )
            except Exception as exc:  # noqa: BLE001 - the weekly report survives this section
                rep["capability_improvement"] = {
                    "status": "unknown",
                    "lines": [
                        f"capability improvement: unmeasured ({type(exc).__name__}: {exc!s:.160})"
                    ],
                }
            rep["unowned_open_prs"] = unowned_future.result()
    finally:
        pool.shutdown(wait=True)
    # The weekly issue-size-quality collection (`issue_size_quality.run`) was removed on 2026-11-28:
    # it existed only to decide role-decomposer, which the owner retired that day, and its decision
    # restarted whenever the fleet's repo count changed. `issue_size_quality.py --json` still runs
    # by hand, and its past observations stay in capability-program/size-quality.json.
    import adversarial

    try:
        rep["adversarial_shape_measurement_recorded"] = adversarial.record_shape_measurement(
            rep.get("adversarial_shape", {"status": "unknown"}),
            now=rep.get("generated_at", int(time.time())),
        )
    except (OSError, ValueError) as exc:
        rep["adversarial_shape_measurement_error"] = str(exc)
    if args.do_raise:
        if not APPLY_ENABLED:
            print("refusing to raise: set ORCH_SWITCH_REVIEW=1", file=sys.stderr)
            return 2
        rep["questions"] = raise_questions(rep, dry_run=False)
    # Rendered once: the text report runs live readers (comparative routing, the triage shadow), so
    # printing it and writing it used to pay for them twice (89 s of a 584 s run).
    text = None
    if not args.json or args.text_out:
        with _read_once(memo):
            text = format_report(rep)
    print(json.dumps(rep, indent=2) if args.json else text, end="")
    if args.text_out:
        try:
            write_text_report(rep, Path(args.text_out), text=text)
        except OSError as exc:
            print(f"switch_review: could not write {args.text_out}: {exc}", file=sys.stderr)
            return 1
    return 0


def lane_hooks_section() -> dict:
    """Capabilities active at the lanes' decision points (lane_hooks.py): both arms per hook, and
    the retirements and reactivations this week's review applies. Weekly CLI only, because it WRITES
    `lane-hooks.json` (a due retirement applies); ORCH_LANE_HOOKS_REVIEW=0 turns it off
    (the test suite does). FYI: it never raises a question; `lane_hooks.py veto` holds back and
    `lane_hooks.py veto-retirement` stops a proposed retirement."""
    if os.environ.get("ORCH_LANE_HOOKS_REVIEW", "1") == "0":
        return {
            "status": "disabled",
            "lines": ["lane hooks: review off (ORCH_LANE_HOOKS_REVIEW=0)"],
        }
    try:
        import lane_hooks

        out = lane_hooks.review()
        section = {"status": "ok", "lines": out["lines"], "rows": out["rows"]}
    except Exception as exc:  # noqa: BLE001 - the weekly report survives an unreadable hook state
        section = {
            "status": "unknown",
            "lines": [f"lane hooks: unmeasured ({type(exc).__name__}: {str(exc)[:160]})"],
        }
    # Where the NEXT hook belongs: closer decision points failing above baseline (read-only, FYI).
    try:
        import lane_hooks

        gaps = lane_hooks.gaps_report()
    except Exception as exc:  # noqa: BLE001 - one unreadable source never hides the other
        gaps = {
            "status": "unmeasured",
            "rows": [],
            "lines": [f"lane failure gaps: unmeasured ({exc!r:.160})"],
        }
    section["gaps"] = {k: v for k, v in gaps.items() if k != "lines"}
    section["lines"] = section["lines"] + gaps["lines"]
    return section


def write_text_report(rep: dict, path: Path, *, text: str | None = None) -> None:
    """Write the readable report beside the JSON one, whole or not at all.

    THE CONSUMER THIS EXISTS FOR (2026-10-12). The tick ran this module with `--json` alone, so
    `format_report` never ran in production: the value-chain section, whose declared consumer it
    is, reached `switch-review.json` and nothing read it there. The text is what a capability
    verdict cites (CLAUDE.md §6). Written to a temporary file and moved into place, so a reader
    never sees half a week's report.
    """
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(format_report(rep) if text is None else text, encoding="utf-8")
    os.replace(tmp, path)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
