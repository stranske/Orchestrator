#!/usr/bin/env python3
"""capability_firing_monitor.py — DOES each capability fire, and did one stop?

The does-fire counterpart to `capability_activation_audit`'s can-fire. Both questions were needed
and only one was instrumented:

  * `capability_activation_audit` answers "CAN it fire" and persists snapshots, so a reachability
    regression is visible.
  * `capabilities usage` answers "did it fire in the last 28 days" and gives a next action — but
    only as a SNAPSHOT. Nothing was stored, so a capability that fired last week and went silent
    this week looked identical to one that has been healthy all along.
  * `switch_review` detects exactly that silence, but only for the gated switches in
    `SWITCH_CAPABILITY`. The other thirty-odd capabilities had no such watch.

The gap this closes is therefore narrow and specific: **persisted per-capability firing history, and
a regression alarm when a capability that used to fire stops.** That is the failure this project
keeps paying for — `range-lane-rollout` went quiet for 36 days, `consumer_sync_artifact_ingest`
failed every run for four weeks, and the role-lineage stamp was never emitted at all. None of those
announced itself; each was found by someone going to look.

Two design choices worth stating, both learned the hard way here:

**Observers are held to a different standard.** A cadence step that emits a report can never produce
a merged PR, so `capabilities.is_observer` capabilities are judged on whether they RAN, never on
outcomes. Judging them on delivery is the category error that had 8 capabilities sitting in a
"measurement gap" they could never leave.

**Silence is only meaningful against a promise.** A capability with no `trigger_cadence` has
promised nothing, so calling it "overdue" would be noise. Those are reported as `no_cadence_declared`
— a documentation gap, not an alarm. This is the same reason `switch_review` refuses to nag about a
switch with no recorded switch-on criterion.

**Only a live row is judged.** A retired or superseded row (`capabilities.NOT_LIVE_STATES`) is not
expected to fire, so "does it fire?" does not apply to it. A row retired on 2026-09-03, the day it was
registered, was listed `never_fired` on every run from then on, and each of those listings was a
false positive. Such a row is still NAMED, under `not_monitored` beside `ledger_total`, so the report
accounts for every ledger row; it is kept out of every finding list and every count. The report also
declares that rule as `finding_population`, because a finding that disappears when the rule changes
was not resolved by anything: the tick's output-change grader re-baselines on a changed population
instead of crediting the monitor with the edit.

**A deliberately-off capability is HELD OFF, not overdue.** Silence against a promise the system
itself withdrew is not a finding. Until 2026-10-02 every run listed `issue-readiness` (its cadence
step retired by default on 2026-09-15) and `range-lane-rollout` (its declared gate blocks the
delivering path, and the tick has held its flag at 0 since the trial window closed on 2026-07-22)
under both `overdue` and `regressed`: two permanent alarms nobody could act on, beside the real
ones. A live row whose silence would be a finding (`SILENCE_FINDINGS`) and which a DECLARED hold
keeps off is named under `held_off` instead, with the hold and what lifts it. Two holds count:
the row's `gate_blocks_execution` gate, which is the declared branch of
`capabilities.classify_liveness` and never the weaker `gate_reason`-only branch (that one does not
say the delivering path is blocked); and the retirement of every cadence step that declares the
row under `capabilities` (`cadence_registry.retirement_holds`), never a match on names. Nothing is
hidden: each entry names the findings it would otherwise be, and the report states both counts.
A declared-off row that is evidently firing has no silence to explain, so it is not listed:
`thompson-hybrid-routing` declares its gate and fired the day this was written. And
`no_cadence_declared` is untouched, because a hold explains a silence, not a missing promise. The
report declares this rule as its population (`finding_population`), so the grader re-baselines
instead of crediting the edit, and a hold added or lifted LATER is graded like a retirement.

Dedup for that change (2026-10-02): read this module, `switch_review` (whose `held_off` covers the
env switches in `SWITCH_CAPABILITY` and raises owner questions, a different concept),
`cadence_registry.inspect_cadence` (the step-level `retired` verdict this follows),
`capabilities.classify_liveness`, `capability_activation_audit` (not-live rows only), the
improvement log (PR #372's note names this gap as left open), open PRs and recent branches. No
capability-level hold existed and nothing declared a capability-to-step link, so this module was
extended and the link declared on the cadence row; nothing new was registered.

**A silence that the row's own history contradicts says so.** Only an `invocation` event moves
`last_invocation`, and two things are not ticks: a `success`/`failure` heartbeat moves
`last_success` alone, and a consult trial writes an invocation from any session. On 2026-10-02 four
of the five overdue rows read "silent since 2026-09-03" because their only invocations were consult
trials that day, and three of them had recorded a `success` on every run since. `silence_evidence`
names both under each silent row, from `event_history` alone: the runs recorded later than the last
invocation's tolerance window, and whether a trial set the field. It annotates; no finding list,
count or population depends on it, and the tick's grader projects the findings to their ids.

Dedup for that change: read this module, `capability_activation_audit.heartbeat_reachable` and
`capability_admission.req_heartbeat` (both accept a heartbeat of any event type, which is how the
success-only modules were admitted), `capabilities.usage_rate` (it counts invocation EVENTS, so the
ledger cannot infer the field from a success without the two disagreeing), `switch_review` (it reads
`last_invocation` for `on_but_idle`), the improvement log and open PRs. Nothing reported a run
recorded without an invocation.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from contextlib import closing
from datetime import datetime
from typing import Any

import cadence_registry
import capabilities

STATE_DIR = pathlib.Path(
    os.environ.get("ORCH_STATE_DIR", str(pathlib.Path.home() / ".codex/orchestrator"))
)
HISTORY = STATE_DIR / "capability-firing-history.json"
DISABLED = os.environ.get("ORCH_FIRING_MONITOR_DISABLED", "").strip() == "1"
MAX_SNAPSHOTS = 52  # a year of weekly runs; enough to see a slow decay

# `trigger_cadence` is free prose across the ledger ("daily", "weekly (cron '0 8 * * 1')",
# "every suite run", "supervised CLI and focused activation probe"). Parse it into a tolerance
# rather than demanding a schema migration for 20 existing records.
CADENCE_PATTERNS: tuple[tuple[str, float], ...] = (
    (r"every tick|hourly|per tick", 0.25),
    # The lane seats start closer/opener/sync/local-loop "once per 15-minute tick" or "once per
    # discovery pass". Until 2026-12-06 nothing here parsed that, so the four rows carrying every
    # fleet merge had no tolerance and could never be overdue or regressed. A day of silence from a
    # quarter-hourly rail is a real stop; a day, not 0.25, so one slow controller pass is not one.
    (r"\b\d+-minute\b|\bper (?:[a-z-]+ )?pass\b", 1.0),
    (r"every suite run|every run", 7.0),  # bounded by how often anyone runs the suite
    (r"\bdaily\b|every day|1 ?/ ?day", 2.0),
    (r"\bweekly\b|per week|mondays?", 10.0),
    (r"\bmonthly\b|per month", 40.0),
    (r"quarterly", 120.0),
)
# Cadences that describe a HUMAN or ad-hoc trigger promise nothing about elapsed time. Treating
# these as overdue would manufacture an alarm nobody can act on — and per the owner's attention
# budget, a "supervised CLI" step is precisely the thing that will not happen on a schedule.
ONDEMAND_RE = re.compile(
    r"supervised|on demand|ad hoc|manual|dispatch|when |focused activation", re.IGNORECASE
)
# The HUMAN half of ONDEMAND_RE, which still beats a period word ("supervised CLI, nominally
# weekly" promises nothing). The machine half (`dispatch`, `when `) no longer does: "weekly (cron
# '0 8 * * 1') + workflow_dispatch" is a weekly promise with a manual extra door, and reading it as
# on-demand left docs-drift-fix-agent unjudged. Neither half is ever given an observed rhythm when
# it is human: a person's schedule is not a rail's.
HUMAN_TRIGGER_RE = re.compile(
    r"supervised|on demand|ad hoc|manual|focused activation|explicit", re.IGNORECASE
)
# "cadence step <key>": the step's own `cadence_days` in cadence_registry, the table the tick runs.
CADENCE_STEP_RE = re.compile(r"cadence step ([a-z0-9][a-z0-9-]*)", re.IGNORECASE)

# OBSERVED RHYTHM (2026-12-06). 31 of 45 live rows declared no period this module could parse
# ("every dispatch", "per closer item carrying a high-stakes label", "per route decision"), so
# their silences could never be findings. A 90-day replay against the ledger's non-trial invocation
# events found 27 gaps longer than max(7d, 3x the row's own median gap) after a regular rhythm; the
# five on declared-cadence rows were all flagged within a week, and every one on an undeclared row
# was missed: offload, agy-runtime-isolation and completion-event-lineage silent 9.8d from
# 2026-10-02, role-triage 38.2d from 2026-09-03, role-redirect 26.2d, testgen-lane 10.8d,
# abcd-experiment 32.8d, adversarial-review 28.6d. A machine-triggered row that fired at least
# RHYTHM_MIN_INVOCATIONS times in the RHYTHM_WINDOW_DAYS before its newest non-trial invocation is
# judged against its OWN rhythm. Consult trials never count (`capabilities.split_invocations`).
RHYTHM_WINDOW_DAYS = 30
RHYTHM_MIN_INVOCATIONS = 3
RHYTHM_FLOOR_DAYS = 7.0
RHYTHM_MULTIPLE = 3.0
TOLERANCE_SOURCES = (
    "declared_cadence",
    "cadence_registry_step",
    "observed_rhythm",
    # 2026-12-22: a declared period tighter than the rail's own recorded gap. review-outcomes runs
    # hourly and records once a day, research-scheduler runs its phase every tick and launches about
    # twice a day; both were "overdue" at 0.25 d most days. The tolerance is 3x the row's own median
    # gap, capped at RHYTHM_FLOOR_DAYS, so a rail that stops is still named within a week.
    "declared_widened_to_rhythm",
)


# `capabilities.production_heartbeat` is a NO-OP unless ORCH_CAPABILITY_HEARTBEATS=1, which only
# orchestrate.sh sets, at `ORCH-ANCHOR: heartbeat-export`, inside an active tick. (That said "line
# ~152" until 2026-08-22, by which point the export was at 190 — hence the anchor. Everything
# invoked ABOVE that anchor records nothing at all; `capability_activation_audit.heartbeat_env_gate`
# is what watches for that, and it caught two live cases.) So a production heartbeat records TICK
# activity and nothing else. A capability whose caller is the test suite or a hand-run CLI will
# therefore read "never fired" forever while working perfectly — an artifact of where heartbeats are
# enabled, not a fact about the capability. Reporting those in the same column as a genuinely dormant
# lane would be the same category error as judging an observer on deliveries.
#
# BUT `last_invocation` IS NOT ONLY TICK ACTIVITY. A consult trial (`capability_propensity.
# record_trigger`) writes an `invocation` with an `advice:` ref through `capabilities.heartbeat`,
# which no env gate holds, so a trial moves the field from any session at any time. Measured
# 2026-10-02: four rows read "silent since 2026-09-03" when their only invocations were consult
# trials that day, and three of them had recorded a `success` on every run since, which moves
# `last_success` and never `last_invocation`. `silence_evidence` names both from the row's own
# history beside every silence finding; it annotates and changes no finding.
SUITE_OR_CLI_MATCHERS = frozenset({"test_gate"})
# The ref every consult trial carries: the writer's own constant, never a copy of its spelling.
TRIAL_REF_PREFIX = capabilities.ADVICE_REF_PREFIX
# The event types a heartbeat records at the END of a run, so each is evidence that the run happened.
RUN_RESULT_EVENTS = ("success", "failure")
SUITE_CADENCE_RE = re.compile(r"every suite run|every run|supervised CLI|CLI", re.IGNORECASE)

NOT_MONITORED_REASON = (
    "a retired or superseded row is not a live capability: nothing is expected to fire, so "
    "'does it fire?' does not apply and it is not monitored"
)

# THE DECLARED HOLDS, and the findings a hold keeps a row out of. Both tuples are consumed by
# `review()`, which routes a held row away from exactly these lists, AND by `finding_population()`,
# which tells the tick's grader the rule; one constant each, so the rule the grader is told cannot
# drift from the rule the report applied. `no_cadence_declared` is deliberately not a silence
# finding: it reports a missing promise, and a hold does not explain that.
DECLARED_GATE = "declared_gate"
RETIRED_STEP = "retired_cadence_step"
HOLD_KINDS = (DECLARED_GATE, RETIRED_STEP)
SILENCE_FINDINGS = ("never_fired", "overdue", "regressed")
# What ends a declared-gate hold, read off the branch of `classify_liveness` that declares one.
DECLARED_GATE_LIFTS = (
    "the row stops declaring gate_blocks_execution, or leaves the gated statuses "
    "(promoted to active, or retired)"
)


def finding_population() -> dict[str, Any]:
    """The rule deciding which ledger rows this report's findings may name.

    Live rows only (`capabilities.live_finding_population`, the rule the activation audit declares
    too), and no row in a SILENCE finding while a declared hold keeps it off. The rule, never the
    rows: a hold declared or lifted later moves a finding exactly as a retirement does, and is graded.
    """
    return {
        **capabilities.live_finding_population(),
        "held_off_kinds": list(HOLD_KINDS),
        "held_off_excluded_from": list(SILENCE_FINDINGS),
        "own_run_record_excluded_from": list(SILENCE_FINDINGS),
        # Which rows CAN be overdue or regressed. Declared so that widening it (2026-12-06: registry
        # steps, N-minute rails, observed rhythm) re-baselines the tick's grader instead of scoring
        # every newly judged row as the monitor having found something.
        "tolerance_sources": list(TOLERANCE_SOURCES),
        "observed_rhythm": {
            "window_days": RHYTHM_WINDOW_DAYS,
            "min_invocations": RHYTHM_MIN_INVOCATIONS,
            "floor_days": RHYTHM_FLOOR_DAYS,
            "multiple_of_median_gap": RHYTHM_MULTIPLE,
        },
    }


def holds_for(
    cap_id: str,
    cap: dict[str, Any],
    *,
    liveness: str,
    step_holds: Mapping[str, list[dict[str, Any]]],
    now: int,
) -> list[dict[str, Any]]:
    """Every DECLARED reason this live row is deliberately off; [] when nothing holds it.

    Two declarations count, and nothing is inferred. The gate is `classify_liveness`'s DECLARED
    branch: `deliberately_gated` together with `gate_blocks_execution`, because the same label is
    also reached by a `gate_reason` alone, which says a gate exists and not that it blocks the path
    that fires (on 2026-10-02 the five `role-*` rows read `deliberately_gated` that way, and every
    tick-observable one had fired). The retirement is `step_holds`, the run's
    `cadence_registry.retirement_holds`.
    """
    holds: list[dict[str, Any]] = []
    if liveness == "deliberately_gated" and cap.get("gate_blocks_execution"):
        expiry = int(cap.get("expiry") or 0)
        expires_on = capabilities.utc_date(expiry) if expiry else None
        lifts = DECLARED_GATE_LIFTS
        if expires_on:
            # The expiry is the hold's mechanical drain: a writing load retires a live row at its
            # expiry unless it is renewed, and a retired row leaves the monitor as not live.
            lifts += (
                f"; its expiry passed on {expires_on}, so the next writing load retires it "
                "unless it is renewed"
                if expiry <= now
                else f"; its expiry retires it on {expires_on} unless it is renewed"
            )
        holds.append(
            {
                "kind": DECLARED_GATE,
                "reason": str(cap.get("gate_reason")),
                "lifts_when": lifts,
                "expires_on": expires_on,
            }
        )
    for step in step_holds.get(cap_id) or []:
        holds.append(
            {
                "kind": RETIRED_STEP,
                "step": step["step"],
                "reason": step["line"],
                "lifts_when": f"{step['re_enable_when']} in the tick's environment",
            }
        )
    return holds


def heartbeat_observable(cap: dict[str, Any]) -> bool:
    """Would a TICK ever credit this capability? If not, its firing record is uninformative."""
    if str((cap.get("matcher") or {}).get("kind") or "") in SUITE_OR_CLI_MATCHERS:
        return False
    return not SUITE_CADENCE_RE.search(str(cap.get("trigger_cadence") or ""))


def declared_tolerance(
    cap: dict[str, Any], registry: tuple[dict[str, Any], ...] | None = None
) -> tuple[float, str] | None:
    """The row's DECLARED promise as (tolerance_days, source), or None when it declares none."""
    cadence = str(cap.get("trigger_cadence") or "").strip()
    if not cadence or HUMAN_TRIGGER_RE.search(cadence):
        return None
    step = CADENCE_STEP_RE.search(cadence)
    if step:
        rows = cadence_registry.CADENCE_STEPS if registry is None else registry
        for entry in rows:
            if entry.get("key") == step.group(1).lower():
                days = entry.get("cadence_days")
                if isinstance(days, (int, float)) and not isinstance(days, bool):
                    # Twice the step's period, never under a day: a weekly step one tick late is
                    # not silent, and an every-tick step (0 days) gets a day, not zero.
                    return max(2.0 * float(days), 1.0), "cadence_registry_step"
    for pattern, tolerance in CADENCE_PATTERNS:
        if re.search(pattern, cadence, re.IGNORECASE):
            return tolerance, "declared_cadence"
    return None


def expected_interval_days(cap: dict[str, Any]) -> float | None:
    """How long may this capability stay silent before that means something? None = no promise."""
    declared = declared_tolerance(cap)
    return None if declared is None else declared[0]


def observed_rhythm(cap: dict[str, Any]) -> dict[str, Any] | None:
    """The row's OWN rhythm, for a machine-triggered row that declares no period; else None.

    Read from non-trial invocation events alone. Returns the tolerance it implies and the newest
    non-trial invocation the silence is measured from, because a consult trial moving
    `last_invocation` must not hide a rail that stopped (the reason switch_review reads the same
    split).
    """
    if HUMAN_TRIGGER_RE.search(str(cap.get("trigger_cadence") or "")):
        return None
    stamps = sorted(set(capabilities.split_invocations(cap)["other"]))
    if not stamps:
        return None
    last = stamps[-1]
    recent = [t for t in stamps if t >= last - RHYTHM_WINDOW_DAYS * 86400]
    if len(recent) < RHYTHM_MIN_INVOCATIONS:
        return None
    gaps = sorted((b - a) / 86400 for a, b in zip(recent, recent[1:]))
    mid = len(gaps) // 2
    median = gaps[mid] if len(gaps) % 2 else (gaps[mid - 1] + gaps[mid]) / 2
    return {
        "tolerance_days": round(max(RHYTHM_FLOOR_DAYS, RHYTHM_MULTIPLE * median), 1),
        "median_gap_days": median,
        "last_non_trial": last,
        "invocations_in_window": len(recent),
    }


def silence_evidence(cap: dict[str, Any], tolerance_days: float | None, now: int) -> dict[str, Any]:
    """What a silent row's OWN history says about the silence `last_invocation` reports.

    Read from `event_history` alone, never from a field a reconciliation can set:

      * `runs_after_last_invocation` — `success`/`failure` events that cannot be the result of the
        last invocation, because they landed more than the row's own tolerance after it (any of
        them, for a row with no invocation at all). The window is the one that makes the row
        overdue, so a result seconds behind its invocation never counts, while a later run that
        recorded no invocation of its own does: a recording defect in the module.
      * `ran_within_tolerance` — whether the newest of those runs is inside the tolerance NOW. Only
        then is the row not silent at all; a recorder that ran without invocations and then
        stopped is both a recording defect and a silence. Three-valued: None when there is no such
        run, or no tolerance to judge it against.
      * `last_invocation_from` — whether the newest invocation EVENT set `last_invocation`, and what
        it was: `consult_trial`, `non_trial`, or `no_event` when the field moved without one. A
        non-trial invocation is not proof of a tick (the external-CI bridge writes them too); a row
        whose every invocation is a trial has never fired in a tick.

    Every count is always present and zero-able, so "measured, none" never looks like "not measured".
    Trials are told from the rest by `capabilities.split_invocations`, the split `switch_review`'s
    idle rule reads too.
    """
    last = int(cap.get("last_invocation") or 0)
    after = last + (tolerance_days or 0) * 86400 if last else 0
    split = capabilities.split_invocations(cap)
    newest = split["newest"]
    runs: list[tuple[int, str]] = []
    for event in cap.get("event_history") or []:
        kind = event.get("type")
        stamp = int(event.get("timestamp") or 0)
        if kind in RUN_RESULT_EVENTS and stamp > after:
            runs.append((stamp, str(kind)))
    if not last:
        source = None
    elif newest is None or newest[0] < last:
        source = "no_event"
    else:
        source = "consult_trial" if newest[1] else "non_trial"
    latest_run = max(runs, default=None)
    age = None if latest_run is None else round((now - latest_run[0]) / 86400, 1)
    return {
        "non_trial_invocations": len(split["other"]),
        "trial_invocations": len(split["trial"]),
        "last_invocation_from": source,
        "runs_after_last_invocation": len(runs),
        "last_run": (
            None
            if latest_run is None
            else {"timestamp": latest_run[0], "type": latest_run[1], "age_days": age}
        ),
        "ran_within_tolerance": (
            None if age is None or tolerance_days is None else age <= tolerance_days
        ),
        "tolerance_days": tolerance_days,
    }


def step_evidence(
    cap_id: str,
    *,
    now: int,
    state_dir: pathlib.Path | None = None,
    registry: tuple[dict[str, Any], ...] | None = None,
) -> list[dict[str, Any]]:
    """Declared step evidence, never a name guess or proof that an apply occurred.

    A success stamp proves the enclosing cadence completed; an artifact alone can
    be unchanged for months or written by a failed run. Keep both times separate.
    """
    root = STATE_DIR if state_dir is None else state_dir
    rows = cadence_registry.CADENCE_STEPS if registry is None else registry
    result = []
    for row in rows:
        if cap_id not in cadence_registry.carried_capabilities(row):
            continue
        evidence: dict[str, Any] = {"step": row["key"], "gate": row.get("gate")}
        for kind, field in (("stamp", "success_stamp"), ("artifact", "artifact")):
            name = row.get(field)
            target = root / name if name else None
            timestamp = None
            error = None
            if target is not None:
                try:
                    timestamp = int(target.stat().st_mtime)
                except FileNotFoundError:
                    error = "missing"
                except OSError as exc:
                    error = str(exc)
            evidence[f"{kind}_path"] = str(target) if target else None
            evidence[f"{kind}_mtime"] = timestamp
            evidence[f"{kind}_age_seconds"] = now - timestamp if timestamp is not None else None
            evidence[f"{kind}_error"] = error
        evidence["stale_after_seconds"] = cadence_registry.stale_after_seconds(row)
        result.append(evidence)
    return result


# THE CAPABILITY'S OWN RUN RECORD (owner decision, 2026-12-22). A heartbeat is written only inside an
# active tick and only on some branches of a run, so its silence is not the capability's. On
# 2026-12-22 the monitor named adversarial-review silent for 44.8 days with 64 panels recorded,
# repo-playbook for 20.9 with 537 injections in 14 days, and range-lane-rollout for 66.2 while its
# daily step ran and found nothing to start. Before a row's silence becomes a finding it is asked:
#   - the success stamp of every cadence step that declares it carries the capability, current by the
#     registry's own rule (`stale_after_seconds`);
#   - the reader below, where the capability keeps a record of its own.
# A row with a current record moves to `ran_unrecorded`: named and counted, never dropped. An unread
# record is unknown and changes nothing, so the finding stands.
def _newest_panel(state_dir: pathlib.Path, errors: list[str]) -> int | None:
    import adversarial

    newest = None
    for path in (state_dir / adversarial.PANEL_ARTIFACT_DIR).glob("*.json"):
        if path.name.endswith(".followup.json"):
            continue
        try:
            stamp = json.loads(path.read_text()).get("recorded_at")
            if isinstance(stamp, str):
                stamp = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
            if stamp is not None:
                newest = max(newest or 0, int(stamp))
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            errors.append(f"panel {path.name}: unread ({type(exc).__name__})")  # the others count
    return newest


def _newest_playbook_injection(state_dir: pathlib.Path, errors: list[str]) -> int | None:
    import feedback

    with closing(
        sqlite3.connect(f"{feedback.DB_PATH.resolve().as_uri()}?mode=ro", uri=True)
    ) as conn:
        row = conn.execute(
            "SELECT max(ts) FROM runs WHERE json_valid(routing_metadata) "
            "AND json_extract(routing_metadata, '$.repo_playbook.injected') = 1"
        ).fetchone()
    return None if row is None or row[0] is None else int(row[0])


def _newest_research_phase(state_dir: pathlib.Path, errors: list[str]) -> int | None:
    """The research phase's own decision log. A launch is a run. So is a tick that found no eligible
    issue, but only within RHYTHM_FLOOR_DAYS of a launch: it explains a quiet day, never a scheduler
    that stopped. A plan is neither, because a planned job launches only when its random draw fires.
    """
    import feedback

    newest = (
        "SELECT max(ts) FROM research_subject_events WHERE ts <= coalesce(?, ts) "
        "AND decision = ? AND reason = ?"
    )
    with closing(
        sqlite3.connect(f"{feedback.DB_PATH.resolve().as_uri()}?mode=ro", uri=True)
    ) as conn:
        launch = conn.execute(newest, (None, "launched", "research_tick_launch")).fetchone()[0]
        if launch is None:
            return None
        explained = launch + RHYTHM_FLOOR_DAYS * 86400
        idle = conn.execute(newest, (explained, "rejected", "no_subject")).fetchone()[0]
    return int(max(launch, idle or 0))


OWN_RUN_READERS: dict[str, tuple[str, Callable[[pathlib.Path, list[str]], int | None]]] = {
    "adversarial-review": ("a recorded review panel", _newest_panel),
    # The experiment launches, whoever plans them (under research-scheduler until it was retired).
    "abcd-experiment": ("a launch, or no eligible issue", _newest_research_phase),
    "repo-playbook": ("a dispatched run whose prompt carried it", _newest_playbook_injection),
}


def own_run(
    cap_id: str,
    *,
    tolerance_days: float | None,
    now: int,
    state_dir: pathlib.Path | None = None,
    registry: tuple[dict[str, Any], ...] | None = None,
) -> dict[str, Any]:
    """The newest run the capability's own records show: {ran_at, record, current, errors}.

    `current` is None when no record exists or none could be read: unknown, never "not running".
    """
    root = STATE_DIR if state_dir is None else state_dir
    seen: list[tuple[bool, int, str]] = []
    errors: list[str] = []
    try:
        for step in step_evidence(cap_id, now=now, state_dir=root, registry=registry):
            if step["stamp_mtime"] is not None:
                fresh = step["stamp_age_seconds"] <= step["stale_after_seconds"]
                seen.append((fresh, step["stamp_mtime"], f"cadence step {step['step']} succeeded"))
    except ValueError as exc:
        errors.append(str(exc))
    if cap_id in OWN_RUN_READERS:
        label, reader = OWN_RUN_READERS[cap_id]
        try:
            stamp = reader(root, errors)
        except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error) as exc:
            errors.append(f"{label}: unread ({type(exc).__name__})")
        else:
            if stamp is not None:
                limit = (RHYTHM_FLOOR_DAYS if tolerance_days is None else tolerance_days) * 86400
                seen.append((now - stamp <= limit, stamp, label))
    if not seen:
        return {"ran_at": None, "record": None, "current": None, "errors": errors}
    current, stamp, label = max(seen)
    return {"ran_at": stamp, "record": label, "current": current, "errors": errors}


def _load_history() -> list[dict]:
    if not HISTORY.exists():
        return []
    try:
        data = json.loads(HISTORY.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    return data if isinstance(data, list) else list(data.get("snapshots") or [])


def _capability_heartbeat(event_type: str = "invocation") -> None:
    """Credit this capability when it runs.

    Non-negotiable here: this module's whole subject is capabilities that fire without being
    recorded. `issue-readiness` and `switch-review` both shipped without a heartbeat and read as
    dormant for it; a firing monitor with no firing record of its own would be self-refuting.
    """
    try:
        capabilities.production_heartbeat(
            "capability-firing-monitor", event_type, ref="capability_firing_monitor.review"
        )
    except Exception:  # noqa: BLE001
        pass


def review(
    *,
    now: int | None = None,
    path: pathlib.Path | None = None,
    environ: Mapping[str, str] | None = None,
    registry: tuple[dict[str, Any], ...] | None = None,
) -> dict:
    """Current firing state for EVERY capability, plus regressions against stored history.

    `environ` decides whether a retired cadence step's re-enable flag holds; it defaults to this
    process's environment, which inside the tick is the tick's own. `registry` defaults to
    `cadence_registry.CADENCE_STEPS`.
    """
    _capability_heartbeat()
    now = int(now if now is not None else time.time())
    # `load_declared`, not `load`: this is a REPORT. The writing loader creates a missing ledger,
    # seeds declared gate rows, reconciles declarations and expires rows, and writes the result into
    # the shared ledger, while this step promises to write only its own history and, in a live
    # tick, the invocation heartbeat above (the kill switch stops the history write). `load_declared`
    # reconciles an in-memory copy and writes nothing. It seeds and expires nothing, even in memory:
    # until a writer does, the ledger is judged as it is.
    ledger_path = pathlib.Path(path or capabilities.REG)
    # Two measurements, carried separately: an unreadable LEDGER leaves every live finding
    # unmeasured, while one retired row's malformed history leaves only the retirement count so.
    ledger_measurement = "measured"
    try:
        ledger = capabilities.load_declared(ledger_path)
        if not ledger and not ledger_path.exists():
            raise FileNotFoundError(f"no capability ledger at {ledger_path}")
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        ledger = {}
        ledger_measurement = (
            f"unmeasured: capability ledger unreadable ({type(exc).__name__}: {exc})"
        )
    retired_measurement = ledger_measurement
    history = _load_history()
    previous = {row["capability_id"]: row for row in (history[-1]["rows"] if history else [])}
    # ONE READ of the registry's retirements for the whole run. A malformed declaration holds
    # NOTHING and is named: every row it would have held stays judged, so the failure is loud in
    # the findings and in `hold_unevaluated` rather than a silence. "Evaluated, nothing held" and
    # "could not evaluate" must not share the empty map.
    try:
        step_holds = cadence_registry.retirement_holds(environ, registry)
        hold_unevaluated = None
    except ValueError as exc:
        step_holds, hold_unevaluated = {}, f"cadence registry: {exc}"

    rows: list[dict[str, Any]] = []
    no_cadence: list[str] = []
    held_off: list[dict[str, Any]] = []
    ran_unrecorded: list[dict[str, Any]] = []
    found: dict[str, list[Any]] = {key: [] for key in SILENCE_FINDINGS}
    evidence: dict[str, dict[str, Any]] = {}
    not_monitored: dict[str, list[str]] = {}
    retired_but_invoked: list[dict[str, Any]] = []
    for cap_id in sorted(ledger):
        cap = ledger[cap_id]
        if retired_measurement == "measured":
            try:
                retirement = capabilities.invoked_after_retirement(cap)
            except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as exc:
                # An unreadable history cannot establish a complete anomaly count. Discard any
                # partial evidence, but keep judging live rows and accounting for non-live rows.
                retired_but_invoked.clear()
                retired_measurement = (
                    f"unmeasured: capability retirement history unreadable for {cap_id} "
                    f"({type(exc).__name__}: {exc})"
                )
            else:
                if retirement:
                    retired_but_invoked.append({"capability_id": cap_id, **retirement})
        last = int(cap.get("last_invocation") or 0)
        silent_days = None if not last else round((now - last) / 86400, 1)
        observer = capabilities.is_observer(cap)
        monitored = cap.get("status") not in capabilities.NOT_LIVE_STATES
        declared = declared_tolerance(cap, registry)
        tolerance, tolerance_source = declared if declared else (None, None)
        rhythm_error = None
        if declared is None and cap.get("status") not in capabilities.NOT_LIVE_STATES:
            # Live rows only, like every finding: a retired row's history may be malformed, and
            # the retirement diagnostic above already owns saying so.
            try:
                rhythm = observed_rhythm(cap)
            except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as exc:
                rhythm = None  # the declared or missing tolerance stands; the row says why
                rhythm_error = f"{type(exc).__name__}: {exc}"
            if rhythm is not None:
                tolerance, tolerance_source = rhythm["tolerance_days"], "observed_rhythm"
                # Measured from the rail's own last firing, never from a trial's stamp.
                silent_days = round((now - rhythm["last_non_trial"]) / 86400, 1)
        elif tolerance_source == "declared_cadence" and monitored:
            try:
                rhythm = observed_rhythm(cap)
            except (AttributeError, KeyError, OverflowError, TypeError, ValueError) as exc:
                rhythm = None  # the declared or missing tolerance stands; the row says why
                rhythm_error = f"{type(exc).__name__}: {exc}"
            own = (
                0.0
                if rhythm is None
                else round(min(RHYTHM_FLOOR_DAYS, RHYTHM_MULTIPLE * rhythm["median_gap_days"]), 2)
            )
            if tolerance is not None and own > tolerance:
                tolerance, tolerance_source = own, "declared_widened_to_rhythm"
        liveness = capabilities.classify_liveness(cap, now=now)
        observable = heartbeat_observable(cap)
        row = {
            "capability_id": cap_id,
            "status": cap.get("status"),
            "observer": observer,
            "last_invocation": last,
            "silent_days": silent_days,
            "tolerance_days": tolerance,
            "tolerance_source": tolerance_source,
            "liveness": liveness,
            "ever_fired": bool(last),
            "tick_observable": observable,
            "monitored": monitored,
        }
        if rhythm_error:
            row["rhythm_error"] = rhythm_error
        rows.append(row)
        if not monitored:
            # LIVE ROWS ONLY. The row stays in `rows`, and so in the history snapshot, which keeps
            # the ledger accounted for and lets a row revived out of `retired` be compared against
            # its past; it reaches no finding list and no count.
            row["not_monitored_because"] = f"status {cap.get('status')!r}: {NOT_MONITORED_REASON}"
            not_monitored.setdefault(str(cap.get("status")), []).append(cap_id)
            continue
        # Every live row carries its declared holds, whether or not it is silent, so a reader can
        # see a hold on a row that is evidently firing; only a SILENT held row leaves the findings.
        row["holds"] = holds_for(cap_id, cap, liveness=liveness, step_holds=step_holds, now=now)
        if not observable:
            # Its caller is the suite or a CLI; tick heartbeats cannot see it either way.
            continue

        if declared is None and not cap.get("trigger_cadence"):
            # An on-demand cadence promises nothing and is not a gap; NO cadence is a gap.
            no_cadence.append(cap_id)

        # What this row's silence would be reported as, keyed by finding list.
        silence: dict[str, Any] = {}
        if not last:
            silence["never_fired"] = cap_id
        elif tolerance is not None and silent_days is not None and silent_days > tolerance:
            silence["overdue"] = {
                "capability_id": cap_id,
                "silent_days": silent_days,
                "tolerance_days": tolerance,
                "tolerance_source": tolerance_source,
                "cadence": cap.get("trigger_cadence"),
                "observer": observer,
            }

        # REGRESSION: it fired by the previous snapshot and has not fired since. This is the case no
        # existing instrument covered, and the reason range-lane's 36-day silence went unremarked.
        prior = previous.get(cap_id)
        if (
            prior
            and prior.get("ever_fired")
            and last
            and last == int(prior.get("last_invocation") or 0)
        ):
            elapsed = (now - int(history[-1]["generated_at"])) / 86400
            if tolerance is not None and elapsed > tolerance:
                silence["regressed"] = {
                    "capability_id": cap_id,
                    "unchanged_for_days": round(elapsed, 1),
                    "tolerance_days": tolerance,
                    "last_invocation": last,
                }

        if silence and row["holds"]:
            # DELIBERATELY OFF: named with what holds it and which findings it would otherwise be,
            # and counted beside `overdue`. Moved, never dropped.
            held_off.append(
                {
                    "capability_id": cap_id,
                    "held_from": [key for key in SILENCE_FINDINGS if key in silence],
                    "holds": row["holds"],
                    "silent_days": silent_days,
                    "tolerance_days": tolerance,
                    "cadence": cap.get("trigger_cadence"),
                    "last_invocation": last,
                }
            )
            continue
        if silence:
            record_seen = own_run(cap_id, tolerance_days=tolerance, now=now, registry=registry)
            if record_seen["current"]:
                ran_unrecorded.append(
                    {
                        "capability_id": cap_id,
                        "moved_from": [key for key in SILENCE_FINDINGS if key in silence],
                        "silent_days": silent_days,
                        "tolerance_days": tolerance,
                        "ran_days_ago": round((now - record_seen["ran_at"]) / 86400, 1),
                        **record_seen,
                    }
                )
                continue
        for key in SILENCE_FINDINGS:
            if key in silence:
                found[key].append(silence[key])
        if silence:
            evidence[cap_id] = silence_evidence(cap, tolerance, now)
            evidence[cap_id]["own_run"] = record_seen
            try:
                evidence[cap_id]["step_evidence"] = step_evidence(
                    cap_id, now=now, registry=registry
                )
            except ValueError as exc:
                evidence[cap_id]["step_evidence"] = []
                evidence[cap_id]["step_evidence_error"] = str(exc)
            for key in SILENCE_FINDINGS:
                if isinstance(silence.get(key), dict):
                    silence[key]["step_evidence"] = evidence[cap_id]["step_evidence"]

    live = [r for r in rows if r["monitored"]]
    return {
        "generated_at": now,
        # `total` is the LIVE denominator every count below shares; `ledger_total` is every row, so
        # `ledger_total == total + not_monitored_count` and nothing leaves the report unnamed.
        "total": len(live),
        "ledger_total": len(rows),
        "not_monitored": {status: sorted(ids) for status, ids in sorted(not_monitored.items())},
        "not_monitored_count": sum(len(ids) for ids in not_monitored.values()),
        "retired_but_invoked": retired_but_invoked,
        "retired_but_invoked_count": (
            len(retired_but_invoked) if retired_measurement == "measured" else None
        ),
        "retired_but_invoked_measurement": retired_measurement,
        "ledger_measurement": ledger_measurement,
        capabilities.FINDING_POPULATION_KEY: finding_population(),
        "fired_ever": sum(1 for r in live if r["ever_fired"]),
        "never_fired": found["never_fired"],
        "not_tick_observable": [r["capability_id"] for r in live if not r["tick_observable"]],
        "observers": sum(1 for r in live if r["observer"]),
        "overdue": found["overdue"],
        "regressed": found["regressed"],
        "no_cadence_declared": no_cadence,
        # BOTH QUANTITIES, always and side by side: the silences that are findings, and the ones a
        # declared hold explains. `overdue_count: 0` beside `held_off_count: 2` is a drained alarm;
        # either number alone could be read as the whole story.
        "overdue_count": len(found["overdue"]),
        "held_off": held_off,
        "held_off_count": len(held_off),
        "ran_unrecorded": ran_unrecorded,
        "ran_unrecorded_count": len(ran_unrecorded),
        "hold_unevaluated": hold_unevaluated,
        # Keyed by every row in a silence finding above, and only those: what its own history says
        # the silence is. An annotation, so no finding list and no count depends on it.
        "silence_evidence": evidence,
        "snapshots_stored": len(history),
        "rows": rows,
    }


def record(rep: dict) -> dict:
    """Append this review to history so the NEXT run can see a regression.

    Without this the monitor would be another snapshot, which is what already existed.
    """
    if DISABLED:
        return {"recorded": False, "reason": "ORCH_FIRING_MONITOR_DISABLED=1"}
    history = _load_history()
    history.append(
        {
            "generated_at": rep["generated_at"],
            "rows": [
                {k: r[k] for k in ("capability_id", "last_invocation", "ever_fired", "liveness")}
                for r in rep["rows"]
            ],
        }
    )
    history = history[-MAX_SNAPSHOTS:]
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    HISTORY.write_text(json.dumps(history, indent=1) + "\n", encoding="utf-8")
    return {"recorded": True, "snapshots": len(history), "path": str(HISTORY)}


def routing_hint(cap: dict[str, Any]) -> str | None:
    """For a capability starved of work, which label would route some to it?

    Deliberately a HINT, not a dispatch. The fleet's true backlog is 0 and the repo-review queue
    holds specified candidates behind a gate; naming the label is useful, silently filing issues
    from here would be a second work queue nobody asked for.
    """
    matcher = cap.get("matcher") or {}
    task = str(matcher.get("task_type") or matcher.get("name") or "")
    known = {
        "testgen": "testgen",
        "epic": "epic",
        "codemod": "refactor",
        "cross_repo": "cross-repo",
        "runtime_ac": "runtime-ac",
    }
    for key, label in known.items():
        if key in task or key in str(cap.get("capability_id") or ""):
            return label
    return None


def _held_from(held: list[dict], key: str) -> int:
    """How many held rows would otherwise be in the silence finding `key`."""
    return sum(1 for r in held if key in r["held_from"])


def _format_held_off(held: list[dict], unevaluated: str | None) -> list[str]:
    """The held-off section. It always prints, so a drained list says so in words, and an
    UNKNOWN one says that instead: "none held" is good news only when the holds were evaluated."""
    out = [""]
    if unevaluated:
        out.append(
            f"  RETIREMENT HOLDS NOT EVALUATED ({unevaluated}): no retired step holds anything "
            "off this run, so every capability one would hold is judged above as live"
        )
    if not held:
        out.append(
            "  held off: none by a declared gate; whether a retired cadence step holds anything is "
            "UNKNOWN this run (not evaluated, above), so this is not a drained state"
            if unevaluated
            else "  held off: none — no live capability's silence is explained by a declared gate "
            "or a retired cadence step"
        )
        return out
    out.append(
        f"  HELD OFF ({len(held)}) — deliberately off, so the silence is named here and is not a "
        "finding:"
    )
    for r in held:
        silent = "never fired" if r["silent_days"] is None else f"silent {r['silent_days']}d"
        tolerance = "" if r["tolerance_days"] is None else f" (tolerance {r['tolerance_days']}d)"
        out.append(
            f"    {r['capability_id']:<38} {silent}{tolerance}; would be "
            f"{' and '.join(r['held_from'])}"
        )
        for hold in r["holds"]:
            if hold["kind"] == RETIRED_STEP:
                out.append(f"      held by cadence step {hold['step']}: {hold['reason']}")
            else:
                out.append(f"      held by its declared gate: {hold['reason']}")
            out.append(f"      lifts when: {hold['lifts_when']}")
    return out


def _format_ran_unrecorded(ran: list[dict]) -> list[str]:
    """Always printed, so "none" is said in words rather than by a missing section."""
    if not ran:
        return ["", "  ran without a heartbeat: none"]
    out = [
        "",
        f"  RAN WITHOUT A HEARTBEAT ({len(ran)}) — the capability's own record shows a current run, "
        "so its heartbeat's silence is not a finding:",
    ]
    for r in ran:
        silent = "none ever" if r["silent_days"] is None else f"{r['silent_days']}d ago"
        out.append(
            f"    {r['capability_id']:<38} heartbeat {silent}; {r['record']} {r['ran_days_ago']}d "
            f"ago; would be {' and '.join(r['moved_from'])}"
        )
    return out


def _evidence_lines(found: dict[str, Any] | None) -> list[str]:
    """What a silent row's own history says, one line per fact, under that row's finding."""
    if not found:
        return []
    out = []
    runs, last_run = found["runs_after_last_invocation"], found["last_run"]
    if runs and last_run:
        within, tolerance = found["ran_within_tolerance"], found["tolerance_days"]
        when = f"the latest a {last_run['type']} {last_run['age_days']}d ago"
        if within is not None:
            when += f", {'inside' if within else 'past'} its {tolerance}d tolerance"
        # Three-valued on purpose: only a run inside the tolerance rules the silence out.
        verdict = {
            True: "a recording defect, not a silence",
            False: "a recording defect, and silent since",
        }.get(within, "a recording defect")
        out.append(
            f"      RAN {runs}x with no invocation of its own, {when}: its heartbeat records the "
            f"result and no invocation, {verdict}"
        )
    if found["last_invocation_from"] == "consult_trial":
        others = found["non_trial_invocations"]
        out.append(
            "      its only invocations are consult trials, so it has never fired in a tick"
            if not others
            else f"      its last invocation is a consult trial; its {others} non-trial "
            "invocation(s) are older still"
        )
    for error in (found.get("own_run") or {}).get("errors") or []:
        out.append(f"      its own run record: {error}")
    return out


def format_report(rep: dict) -> str:
    ledger_measurement = rep.get("ledger_measurement", "measured")
    if ledger_measurement != "measured":
        # No ledger was read, so the empty finding lists are not a measured zero: print no count
        # and no all-clear sentence, only what could not be measured and why.
        return (
            "\n".join(
                [
                    "# Capability firing monitor",
                    "",
                    f"  live findings: {ledger_measurement}",
                    f"  retired_but_invoked: {rep.get('retired_but_invoked_measurement')}",
                    "",
                ]
            )
            + "\n"
        )
    out = [
        "# Capability firing monitor",
        "",
        f"  {rep['fired_ever']} of {rep['total']} live capabilities have ever fired "
        f"({rep['observers']} are observers, judged on running rather than delivering)",
    ]
    not_monitored_count = rep.get("not_monitored_count", 0)
    if not_monitored_count:
        statuses = "; ".join(
            f"{status}: {', '.join(ids)}" for status, ids in rep.get("not_monitored", {}).items()
        )
        ledger_total = rep.get("ledger_total", rep["total"] + not_monitored_count)
        out += [
            f"  not live: {not_monitored_count} (not monitored — {statuses})",
            f"  ledger rows: {ledger_total} = {rep['total']} monitored + "
            f"{not_monitored_count} not live",
        ]
    held = rep.get("held_off") or []
    out.append(
        f"  overdue: {len(rep['overdue'])} · held off: {len(held)} (deliberately off by a declared "
        "hold, so named below with what holds it and never counted as overdue)"
    )
    out.append(f"  history: {rep['snapshots_stored']} prior snapshot(s)")
    if rep["snapshots_stored"] == 0:
        out.append(
            "  NOTE: no prior snapshot, so regressions cannot be computed yet — this run "
            "establishes the baseline"
        )
    out.append("")
    measurement = rep.get("retired_but_invoked_measurement", "measured")
    if measurement != "measured":
        out += [f"  retired_but_invoked: {measurement}", ""]
    else:
        retired = rep.get("retired_but_invoked", [])
        out.append(f"  retired_but_invoked: {len(retired)}")
        for row in retired:
            retirement = row["retirement"]
            out.append(
                f"    {row['capability_id']}  retired at {retirement['timestamp']} "
                f"({retirement.get('reason') or 'no reason recorded'}); "
                f"kill switch: {row['kill_switch'] or 'not declared'}"
            )
            for event in row["invocations"]:
                out.append(
                    f"        invocation at {event['timestamp']}  ref: {event.get('ref') or 'none'}"
                )
        out.append("")
    evidence = rep.get("silence_evidence") or {}
    shown: set[str] = set()

    def contradicted(cap_id: str) -> list[str]:
        # A row can sit in two silence lists; its history is printed under the first one only.
        if cap_id in shown:
            return []
        shown.add(cap_id)
        return _evidence_lines(evidence.get(cap_id))

    if rep["regressed"]:
        out.append("  REGRESSED (fired before, unchanged since the last snapshot):")
        for r in rep["regressed"]:
            out.append(
                f"    {r['capability_id']:<38} unchanged {r['unchanged_for_days']}d "
                f"(tolerance {r['tolerance_days']}d)"
            )
            out += contradicted(r["capability_id"])
    elif _held_from(held, "regressed"):
        # Empty because every row that went quiet is HELD, which is not the same as nothing having
        # gone quiet: the drained sentence would contradict the held-off section below.
        out.append(
            f"  no judged regressions: {_held_from(held, 'regressed')} capability(ies) that went "
            "quiet are held off by a declared hold, named below"
        )
    else:
        out.append("  no regressions: nothing that used to fire has gone quiet")
    if rep["overdue"]:
        out += ["", "  OVERDUE against its own declared cadence or observed rhythm:"]
        for r in rep["overdue"]:
            out.append(
                f"    {r['capability_id']:<38} silent {r['silent_days']}d "
                + (
                    f"(tolerance {r['tolerance_days']}d from its own observed rhythm; "
                    f"cadence {r['cadence']!r} declares no period)"
                    if r.get("tolerance_source") == "observed_rhythm"
                    else f"(tolerance {r['tolerance_days']}d; cadence {r['cadence']!r})"
                )
            )
            out += contradicted(r["capability_id"])
    elif _held_from(held, "overdue"):
        out += [
            "",
            f"  nothing overdue among judged capabilities: {_held_from(held, 'overdue')} silent "
            "past their cadence are held off by a declared hold, named below",
        ]
    else:
        out += ["", "  nothing overdue: no judged capability is silent past its declared cadence"]
    out += _format_ran_unrecorded(rep.get("ran_unrecorded") or [])
    out += _format_held_off(held, rep.get("hold_unevaluated"))
    if rep.get("not_tick_observable"):
        out += [
            "",
            f"  not observable via tick heartbeats ({len(rep['not_tick_observable'])}) — "
            "their caller is the suite or a CLI, where production_heartbeat is a no-op, so "
            "their firing record says nothing either way:",
        ]
        out.append("    " + ", ".join(rep["not_tick_observable"]))
    if rep["never_fired"]:
        out += [
            "",
            f"  NEVER FIRED IN A TICK ({len(rep['never_fired'])}) — can-fire is not " "does-fire:",
        ]
        for cap_id in rep["never_fired"]:
            out.append(f"    {cap_id}")
            out += contradicted(cap_id)
    if rep["no_cadence_declared"]:
        out += [
            "",
            f"  no cadence declared ({len(rep['no_cadence_declared'])}) — silence cannot be "
            "judged, which is a documentation gap rather than an alarm:",
        ]
        out.append("    " + ", ".join(rep["no_cadence_declared"][:12]))
    return "\n".join(out) + "\n"


def _selftest() -> None:
    now = 1_800_000_000
    import tempfile

    with tempfile.TemporaryDirectory() as directory:
        root = pathlib.Path(directory)
        stamp = root / ".last-test"
        stamp.touch()
        os.utime(stamp, (now - 60, now - 60))
        declared = (
            {
                "key": "test",
                "capabilities": ("test-cap",),
                "success_stamp": ".last-test",
                "artifact": "absent.json",
                "cadence_days": 0,
            },
        )
        proof = step_evidence("test-cap", now=now, state_dir=root, registry=declared)
        assert proof[0]["stamp_age_seconds"] == 60
        assert proof[0]["artifact_error"] == "missing"
        assert step_evidence("undeclared", now=now, state_dir=root, registry=declared) == []

    # Cadence parsing must handle the prose actually in the ledger, and must refuse to invent a
    # deadline for an on-demand trigger.
    assert expected_interval_days({"trigger_cadence": "daily"}) == 2.0
    assert expected_interval_days({"trigger_cadence": "weekly (cron '0 8 * * 1', Mondays"}) == 10.0
    assert expected_interval_days({"trigger_cadence": "every suite run"}) == 7.0
    assert expected_interval_days({"trigger_cadence": "monthly"}) == 40.0
    assert expected_interval_days({}) is None
    # DISCRIMINATING CASE. The first version of this assertion used "supervised CLI and focused
    # activation probe", which matches no CADENCE_PATTERN either — so it returned None with OR
    # without the on-demand guard and the test could not fail. Deleting the guard passed it. The
    # cadence below contains BOTH an on-demand marker AND a period word, so only the guard can
    # produce None; without it the answer is 10.0 and a false "overdue" alarm follows.
    both = {"trigger_cadence": "supervised CLI, nominally weekly"}
    assert (
        expected_interval_days(both) is None
    ), "an on-demand trigger promises no interval even when it mentions a period"
    assert expected_interval_days({"trigger_cadence": "nominally weekly"}) == 10.0, (
        "...and the same wording without the on-demand marker MUST still yield a tolerance, or the "
        "guard is just swallowing everything"
    )

    # TICK-OBSERVABILITY. production_heartbeat is a no-op outside a tick, so a suite-triggered
    # capability can never accrue a firing record. Reporting it as "never fired" alongside a truly
    # dormant lane would be a false alarm about the instrument rather than the subject.
    # Each clause must be decided by ONE mechanism, or removing that mechanism goes unnoticed. The
    # first version paired `test_gate` with "every suite run", so the cadence regex answered it and
    # deleting the matcher check still passed.
    assert not heartbeat_observable(
        {"matcher": {"kind": "test_gate"}, "trigger_cadence": "daily"}
    ), "a test_gate is decided by its MATCHER; pairing it with a suite cadence hides that"
    assert not heartbeat_observable(
        {"matcher": {"kind": "transport"}, "trigger_cadence": "every suite run"}
    ), "...and a suite CADENCE decides it independently of the matcher"
    assert heartbeat_observable({"matcher": {"kind": "tick_phase"}, "trigger_cadence": "daily"})
    assert heartbeat_observable({"matcher": {"kind": "transport"}, "trigger_cadence": "weekly"})

    # OBSERVERS ARE JUDGED ON RUNNING, NOT DELIVERING. Guards the category error that parked 8
    # capabilities in a measurement gap they could never leave.
    observer = {
        "matcher": {"kind": "tick_phase", "name": "x"},
        "status": "wired",
        "last_invocation": now - 3600,
        "event_history": [],
        "trigger_cadence": "daily",
    }
    assert capabilities.is_observer(observer)
    assert capabilities.classify_liveness(observer, now=now) == "observing"

    # SILENCE EVIDENCE. A result seconds behind its own invocation is THAT invocation's result; a
    # result past the tolerance window is a later run that recorded no invocation, which is NOT a
    # silence only while that run is itself inside the tolerance; a field set by a trial is not a
    # tick; and a field set with no event at all (a reconciliation) is neither.
    month = now - 30 * 86400

    def history(*events: tuple[str, int, str]) -> list[dict]:
        return [{"type": kind, "timestamp": stamp, "ref": ref} for kind, stamp, ref in events]

    paired = silence_evidence(
        {
            "last_invocation": month,
            "event_history": history(("invocation", month, "x.main"), ("success", month + 5, "x")),
        },
        2.0,
        now,
    )
    assert paired["runs_after_last_invocation"] == 0, paired
    assert paired["last_invocation_from"] == "non_trial", paired
    unpaired = silence_evidence(
        {
            "last_invocation": month,
            "event_history": history(
                ("invocation", month, TRIAL_REF_PREFIX + "abc"),
                ("success", now - 86400, "x"),
                ("failure", now - 2 * 86400, "x"),
            ),
        },
        2.0,
        now,
    )
    assert unpaired["runs_after_last_invocation"] == 2, unpaired
    assert unpaired["last_run"] == {"timestamp": now - 86400, "type": "success", "age_days": 1.0}
    assert unpaired["ran_within_tolerance"] is True, unpaired
    assert unpaired["last_invocation_from"] == "consult_trial", unpaired
    assert unpaired["non_trial_invocations"] == 0 and unpaired["trial_invocations"] == 1
    # A success-only recorder that then STOPPED: invoked 30 days ago, last result 25 days ago. Both
    # a recording defect and a silence, and the line must not call it "not a silence".
    stopped = silence_evidence(
        {
            "last_invocation": month,
            "event_history": history(
                ("invocation", month, "x.main"), ("success", now - 25 * 86400, "x")
            ),
        },
        2.0,
        now,
    )
    assert stopped["runs_after_last_invocation"] == 1, stopped
    assert stopped["ran_within_tolerance"] is False, stopped
    (stopped_line,) = _evidence_lines(stopped)
    assert "silent since" in stopped_line and "not a silence" not in stopped_line, stopped_line
    reconciled = silence_evidence({"last_invocation": month, "event_history": []}, 2.0, now)
    assert reconciled["last_invocation_from"] == "no_event", reconciled
    never = silence_evidence(
        {"last_invocation": None, "event_history": history(("success", month, "x"))}, None, now
    )
    assert never["runs_after_last_invocation"] == 1 and never["last_invocation_from"] is None
    assert never["ran_within_tolerance"] is None, "no tolerance means no verdict, never False"
    assert not _evidence_lines(paired), "a healthy history must print nothing"
    assert len(_evidence_lines(unpaired)) == 2, _evidence_lines(unpaired)
    assert "not a silence" in _evidence_lines(unpaired)[0], _evidence_lines(unpaired)

    import tempfile

    with tempfile.TemporaryDirectory(prefix="firing-") as td:
        reg = pathlib.Path(td) / "capabilities.json"
        fresh = capabilities._blank_capability("cap-fresh")
        fresh.update(
            {
                "status": "wired",
                "last_invocation": now - 86400,
                "trigger_cadence": "daily",
                "matcher": {"kind": "transport", "name": "t"},
            }
        )
        stale = capabilities._blank_capability("cap-stale")
        stale.update(
            {
                "status": "wired",
                "last_invocation": now - 30 * 86400,
                "trigger_cadence": "daily",
                "matcher": {"kind": "transport", "name": "t"},
            }
        )
        silent = capabilities._blank_capability("cap-never")
        silent.update(
            {
                "status": "generated",
                "last_invocation": None,
                "matcher": {"kind": "transport", "name": "t"},
            }
        )
        # Fired once, promises NOTHING about cadence. It must never be called a regression: the
        # `tolerance is not None` guard is the only thing preventing that, and a first-run
        # assertion cannot reach the guard at all, so this fixture is what makes it testable.
        nocadence = capabilities._blank_capability("cap-nocadence")
        nocadence.update(
            {
                "status": "wired",
                "last_invocation": now - 86400,
                "matcher": {"kind": "transport", "name": "t"},
            }
        )
        # Fired once, promises MONTHLY. Eight days of silence is well inside its tolerance, so it
        # must not regress either — that exercises the `elapsed > tolerance` half.
        monthly = capabilities._blank_capability("cap-monthly")
        monthly.update(
            {
                "status": "wired",
                "last_invocation": now - 86400,
                "trigger_cadence": "monthly",
                "matcher": {"kind": "transport", "name": "t"},
            }
        )
        # NOT LIVE. Each is shaped so that, judged as live, it would land in every finding list:
        # the retired one never fired and declares no cadence (`never_fired`, `no_cadence_declared`),
        # the superseded one is a month past a daily cadence (`overdue`, and a regression once there
        # is history). So each list below is proven to exclude them, not merely not to contain them.
        retired = capabilities._blank_capability("cap-retired")
        retired.update(
            {
                "status": "retired",
                "last_invocation": None,
                "matcher": {"kind": "transport", "name": "t"},
            }
        )
        superseded = capabilities._blank_capability("cap-superseded")
        superseded.update(
            {
                "status": "superseded",
                "last_invocation": now - 30 * 86400,
                "trigger_cadence": "daily",
                "matcher": {"kind": "transport", "name": "t"},
            }
        )
        capabilities.save(
            {
                "cap-fresh": fresh,
                "cap-stale": stale,
                "cap-never": silent,
                "cap-nocadence": nocadence,
                "cap-monthly": monthly,
                "cap-retired": retired,
                "cap-superseded": superseded,
            },
            reg,
        )

        saved_hist = globals()["HISTORY"]
        globals()["HISTORY"] = pathlib.Path(td) / "hist.json"
        saved_ledger = reg.read_bytes()
        try:
            # Scope every assertion to the fixtures. `capabilities.load_declared` seeds nothing, so
            # this temp file reads as exactly its rows today; but it reconciles whatever the code
            # declares, so a total would be an assertion about the declaration tables, not this.
            mine = {
                "cap-fresh",
                "cap-stale",
                "cap-never",
                "cap-nocadence",
                "cap-monthly",
                "cap-retired",
                "cap-superseded",
            }
            rep = review(now=now, path=reg)
            rows = {r["capability_id"]: r for r in rep["rows"] if r["capability_id"] in mine}
            assert set(rows) == mine, f"a not-live row must stay in `rows`, accounted for: {rows}"
            assert rows["cap-fresh"]["ever_fired"] and rows["cap-stale"]["ever_fired"]
            assert "cap-nocadence" in rep["no_cadence_declared"], rep["no_cadence_declared"]
            assert not rows["cap-never"]["ever_fired"]
            assert "cap-never" in rep["never_fired"], rep["never_fired"]
            ov = {r["capability_id"] for r in rep["overdue"]} & mine
            assert ov == {"cap-stale"}, f"only the stale daily capability is overdue: {ov}"
            # LIVE ROWS ONLY: named with the reason, and in no finding list.
            for cap_id in ("cap-retired", "cap-superseded"):
                assert rows[cap_id]["monitored"] is False, rows[cap_id]
                assert rows[cap_id]["status"] in rows[cap_id]["not_monitored_because"]
                for key in ("never_fired", "no_cadence_declared"):
                    assert cap_id not in rep[key], (key, rep[key])
            assert rows["cap-never"]["monitored"] is True
            named = {s: sorted(set(ids) & mine) for s, ids in rep["not_monitored"].items()}
            assert {s: ids for s, ids in named.items() if ids} == {
                "retired": ["cap-retired"],
                "superseded": ["cap-superseded"],
            }, rep["not_monitored"]
            assert rep["ledger_total"] == rep["total"] + rep["not_monitored_count"], rep
            assert rep[capabilities.FINDING_POPULATION_KEY] == {
                "excluded_statuses": ["retired", "superseded"],
                "held_off_kinds": ["declared_gate", "retired_cadence_step"],
                "held_off_excluded_from": ["never_fired", "overdue", "regressed"],
                "own_run_record_excluded_from": ["never_fired", "overdue", "regressed"],
                "tolerance_sources": [
                    "declared_cadence",
                    "cadence_registry_step",
                    "observed_rhythm",
                    "declared_widened_to_rhythm",
                ],
                "observed_rhythm": {
                    "window_days": 30,
                    "min_invocations": 3,
                    "floor_days": 7.0,
                    "multiple_of_median_gap": 3.0,
                },
            }, "the report must declare the rule it applied, or the tick cannot see it change"
            # Nothing here is held, and the report says so with a count, not an absent key.
            assert rep["held_off"] == [] and rep["held_off_count"] == 0, rep["held_off"]
            assert rep["hold_unevaluated"] is None, rep["hold_unevaluated"]
            # No history yet, so no regression can be claimed. Claiming one would be fabrication.
            assert rep["regressed"] == [], rep
            assert rep["snapshots_stored"] == 0, rep

            rec = record(rep)
            assert rec["recorded"] and rec["snapshots"] == 1, rec

            # REGRESSION DETECTION: a week later, cap-fresh has not fired again.
            later = now + 8 * 86400
            rep2 = review(now=later, path=reg)
            reg_ids = {r["capability_id"] for r in rep2["regressed"]} & mine
            assert (
                "cap-fresh" in reg_ids
            ), f"a capability that fired then went quiet must regress: {rep2['regressed']}"
            # cap-never never fired, so it cannot REGRESS — it is a never-fired, not a regression.
            assert "cap-never" not in reg_ids, rep2
            # A capability that promised no cadence cannot be late for anything.
            assert (
                "cap-nocadence" not in reg_ids
            ), f"no declared cadence means no promise to break: {rep2['regressed']}"
            # ...and one still inside its tolerance is not late either.
            assert (
                "cap-monthly" not in reg_ids
            ), f"8d of silence is inside a monthly tolerance: {rep2['regressed']}"
            # Fired before the snapshot and unchanged 8d later against a daily cadence: exactly a
            # regression, if it were live. A superseded row cannot go quiet; it was replaced.
            assert (
                "cap-superseded" not in reg_ids
            ), f"a superseded row is not monitored, so it cannot regress: {rep2['regressed']}"

            # The kill switch must stop writes, not just reads.
            globals()["DISABLED"] = True
            try:
                assert record(rep2)["recorded"] is False
            finally:
                globals()["DISABLED"] = False
            # ...and the history is the ONLY write. This temp ledger lacks every declared gate row,
            # so the writing loader would have seeded them all into it on the first review.
            assert reg.read_bytes() == saved_ledger, "review() wrote the capability ledger it reads"

            # HELD OFF, NOT OVERDUE. Each row below is a month past a daily cadence, so judged
            # live it is overdue. `cap-gate` declares that its gate blocks execution; `cap-step`
            # is run only by a retired step of a fixture registry, linked by `capabilities`;
            # `cap-reason` reaches `deliberately_gated` through a gate_reason ALONE, which does not
            # say the path that fires is blocked, so it must stay overdue.
            def silent_row(cap_id: str, **fields: Any) -> dict:
                row = capabilities._blank_capability(cap_id)
                row.update(
                    status="wired",
                    last_invocation=now - 30 * 86400,
                    trigger_cadence="daily",
                    matcher={"kind": "transport", "name": "t"},
                )
                row.update(fields)
                return row

            gated = {
                "gate_evidence": "fixture",
                "evidence_threshold": "fixture",
                "expiry": now + 5 * 86400,
                "next_transition": "retired",
            }
            held_reg = pathlib.Path(td) / "held.json"
            capabilities.save(
                {
                    "cap-gate": silent_row(
                        "cap-gate",
                        status="canary",
                        gate_reason="fixture gate",
                        gate_blocks_execution=True,
                        **gated,
                    ),
                    "cap-reason": silent_row(
                        "cap-reason",
                        gate_reason="fixture reason",
                        outcome_links=["advice:fixture"],
                        **gated,
                    ),
                    "cap-step": silent_row("cap-step"),
                },
                held_reg,
            )
            step = {
                "key": "fixture-step",
                "success_stamp": ".last-fixture-step",
                "cadence_days": 0,
                "capabilities": ("cap-step",),
                "retired": {
                    "since": "2026-10-02",
                    "reason": "fixture",
                    "re_enable_env": {"ORCH_FIXTURE_ON": "1"},
                },
            }
            held_rep = review(now=later, path=held_reg, environ={}, registry=(step,))
            held_ids = {r["capability_id"]: r for r in held_rep["held_off"]}
            assert set(held_ids) == {"cap-gate", "cap-step"}, held_rep["held_off"]
            assert [r["capability_id"] for r in held_rep["overdue"]] == ["cap-reason"], held_rep
            assert held_rep["held_off_count"] == 2 and held_rep["overdue_count"] == 1, held_rep
            assert held_ids["cap-gate"]["holds"][0]["reason"] == "fixture gate"
            assert held_ids["cap-step"]["holds"][0]["step"] == "fixture-step"
            assert held_ids["cap-step"]["held_from"] == ["overdue"], held_ids["cap-step"]
            # Lift the retirement and the row is judged again, at once: re-enabled and silent is
            # late, the same verdict `inspect_cadence` gives a lifted step.
            lifted = review(
                now=later, path=held_reg, environ={"ORCH_FIXTURE_ON": "1"}, registry=(step,)
            )
            assert {r["capability_id"] for r in lifted["held_off"]} == {"cap-gate"}, lifted
            assert {r["capability_id"] for r in lifted["overdue"]} == {"cap-reason", "cap-step"}
        finally:
            globals()["HISTORY"] = saved_hist

    print(
        "capability_firing_monitor.py selftest: OK (cadence parsing incl. on-demand refusal, "
        "observers judged on running, regression needs history, only live rows judged and "
        "not-live rows named, kill switch blocks writes, review writes no ledger, a declared "
        "gate or retired step holds a silent row off and a gate_reason alone does not, a silent "
        "row's own history names a run without an invocation and a trial that is not a tick)"
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument(
        "--record",
        action="store_true",
        help="append this review to history (the weekly cadence step does this)",
    )
    args = ap.parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    rep = review()
    if args.record:
        rep["recorded"] = record(rep)
    print(json.dumps(rep, indent=2, sort_keys=True) if args.json else format_report(rep), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
