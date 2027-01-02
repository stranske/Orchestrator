#!/usr/bin/env python3
"""Executable capability activation lifecycle.

The feature registry describes reusable code. This ledger records the separate,
stronger claim that a capability is matched, invoked, consumed, and connected to
an outcome. Mutable state lives on local disk so launchd and the canonical source
tree share one truth.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import marshal
import math
import os
import re
import shlex
import sqlite3
import sys
import tempfile
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cadence_registry
import features as feature_registry
import feedback
import paths

ORCH = Path(__file__).resolve().parent
LOCAL_RUNTIME = Path(os.environ.get("ORCH_LOCAL_RUNTIME", Path.home() / ".codex" / "orchestrator"))
# Named once: verify.py points its children at a private copy through this variable, and a sandbox
# that moves ORCH_LOCAL_RUNTIME must drop it, because an explicit path wins over that default.
LEDGER_PATH_ENV = "ORCH_CAPABILITIES_PATH"
REG = Path(os.environ.get(LEDGER_PATH_ENV, LOCAL_RUNTIME / "capabilities.json"))
FEATURES_REG = Path(
    os.environ.get("ORCH_FEATURES_PATH", paths.runtime_state_path("experiments", "features.json"))
)
SCHEMA_VERSION = 1
GATED_TTL_DAYS = 90
# Kinds the COMPILER emits and `capability_targets` can bind/roll back at runtime. This set is a
# contract with capability_targets.TARGET_KINDS and must stay identical to it.
COMPILE_TARGET_KINDS = ("role", "workflow", "skill", "playbook", "gate")
# Kinds that exist in the LEDGER but have no runtime binding, because nothing compiles them.
# "module" (added 2026-08-09) covers hand-written lanes that were MIGRATED into the ledger —
# testgen_lane.py, adversarial.py, capacity.py/router.py. They have no compiled artifact, which is
# why 0 of 33 capabilities carried version lineage and routing was permanently unreachable; their
# artifact is their real source (see adopt_module_version). Naming the kind honestly is better than
# forcing them into a compiled kind they are not — and a `module` must never be handed to
# capability_targets, which has nothing to bind.
ADOPTION_ONLY_KINDS = ("module",)
TARGET_KINDS = COMPILE_TARGET_KINDS + ADOPTION_ONLY_KINDS
CAPABILITY_POLICY_VERSION = "capability-lifecycle/v2"
DEFAULT_PROMOTION_POLICY = {
    "min_independent_durable_reuse": 3,
    "max_failures": 0,
    "max_rework": 0,
    "max_evidence_age_days": 30,
}

# role-triage's `role_disagreement` criterion (owner decision 2026-12-08, "Count it from #1608"): met
# only when, at opener:start, at least `min_judged` flagged AND unflagged starts are judged and the
# flagged starts' success rate is lower by at least `min_gap`. 10 is the owner's floor. The gap is 10
# points because at that floor one flagged outcome moves the rate by 10 points, so a smaller gap can
# be one outcome's luck, and 10 points is the effect lane_hooks treats as worth acting on
# (MIN_UPLIFT). The window is 90 days, not the 30-day evidence age: flagged local starts arrive at a
# few a week, and a window shorter than the time to collect 10 judged ones would never fill. ONE
# copy: KNOWN_GATES declares it as role-triage's gate_criteria, and gate_readiness falls back to it
# for a ledger row not yet reconciled, so the check and its printed line read the same numbers.
ROLE_DISAGREEMENT_CRITERIA: dict[str, Any] = {
    "role_disagreement_min_judged": 10,
    "role_disagreement_min_gap": 0.10,
    "role_disagreement_window_days": 90,
}

CANONICAL_STATES = (
    "observed",
    "clustered",
    "generated",
    "validated",
    "wired",
    "shadow",
    "exercised",
    "canary",
    "active",
    "retired",
    "superseded",
)

TRANSITIONS = {
    "observed": {"clustered", "retired", "superseded"},
    "clustered": {"generated", "retired", "superseded"},
    "generated": {"validated", "retired", "superseded"},
    "validated": {"wired", "retired", "superseded"},
    "wired": {"shadow", "retired", "superseded"},
    "shadow": {"exercised", "canary", "retired", "superseded"},
    "exercised": {"canary", "retired", "superseded"},
    "canary": {"active", "shadow", "retired", "superseded"},
    "active": {"canary", "shadow", "retired", "superseded"},
    "retired": {"observed", "superseded"},
    "superseded": set(),
}

# The lifecycle states in which a ledger row is NOT a live capability. Nothing is expected to fire,
# so the row owes no reachability, heartbeat or admission obligation and the advisor never offers
# it. ONE definition: the activation audit decides which rows it audits from this, and the
# admission report reads that audit's rows for exactly the same live set, so the two filters are
# one decision and must not be two literals that can drift apart.
NOT_LIVE_STATES = frozenset({"retired", "superseded"})

# The report key under which an observer DECLARES the population its findings are drawn from. ONE
# name for producer and grader: `capability_propensity.tick_evidence` reads it from each report it
# grades and re-baselines when it changes, because a finding that disappears when the rule changes
# was not resolved by anything, and grading it would credit the observer with the edit.
FINDING_POPULATION_KEY = "finding_population"


def live_finding_population() -> dict[str, list[str]]:
    """The population a report declares when its findings name live rows only."""
    return {"excluded_statuses": sorted(NOT_LIVE_STATES)}


REQUIRED_FIELDS = (
    "schema_version",
    "capability_id",
    "status",
    "owner",
    "matcher",
    "entrypoint",
    "trigger_cadence",
    "flags_defaults",
    "output_artifact",
    "downstream_consumer",
    "learning_sink",
    "activation_evidence",
    "last_match",
    "last_invocation",
    "last_success",
    "outcome_links",
    "gate_reason",
    "gate_evidence",
    "evidence_threshold",
    "activation_deadline",
    "expiry",
    "next_transition",
    "kill_switch",
    "rollback",
    "predecessor",
    "successor",
    "event_history",
)

ACTIVE_PROBES = (
    "producer_probe",
    "consumer_probe",
    "outcome_probe",
    "rollback_probe",
)

EVENT_FIELDS = {
    "match": "last_match",
    "invocation": "last_invocation",
    "success": "last_success",
    "output": None,
    "consumer": None,
    "failure": None,
    "outcome": None,
    # AN AMENDMENT TO AN EARLIER OUTCOME, not an outcome of its own. A DISTINCT TYPE on purpose:
    # `capability_propensity.experiments()` dispatches on `match` / `invocation` / `outcome`, so a
    # reader that predates this type falls through every branch and ignores the event entirely —
    # which means an unsynced mirror or an older checkout reads the PRE-AMENDMENT truth instead of
    # misreading it. Tagging it `outcome` and telling the two apart by metadata was the first
    # attempt and it was unsafe in exactly one direction: an older reader computes
    # `useful if metadata["useful"] is True else not_useful`, and an amendment carries no `useful`
    # key, so every CORROBORATION would have been read as a REFUTATION.
    "outcome_amendment": None,
    "fixture_provenance_amendment": None,
    # A SECOND OFFER answering a recorded decline, carrying only declared facts the first offer
    # omitted. Distinct from `match` for the same forward-compatibility reason as
    # `outcome_amendment`: a reader that predates it has no branch for the type and ignores it, so
    # an unsynced mirror neither miscounts it as a fresh candidate (which would inflate the
    # denominator `DEMOTION_MIN_TRIALS` reads) nor mistakes it for a decline.
    "offer_amendment": None,
}

# The ref of every consult-trial event. `capability_advisor.experiment_id` mints it; the advisor's
# `match` (the offer) and `capability_propensity`'s `invocation` and verdicts are recorded under it;
# `split_invocations` and `capability_outcome_bridge` read it. Defined ONCE, here, because those
# writers and readers live in different modules: one holding its own copy of the literal would, the
# day the two spellings parted, silently count every trial as a tick firing, record offers no
# experiment can find, or stop joining lane verdicts to fleet runs.
ADVICE_REF_PREFIX = "advice:"
# A usefulness verdict recorded from a PRODUCTION run the advisor never offered: a real role or
# runner invocation (`role:<...>` / `run:<...>` ids) rather than a consult trial. Defined ONCE here,
# beside the advice prefix it is the alternative to, and aliased by `capability_propensity`, so the
# writer that stamps `source=production_run` on the verdict and the usage report that counts it
# cannot drift apart. Until 2026-10-05 the only way to credit such a run was a post-hoc consult,
# which fabricated an offer the advisor never made.
PRODUCTION_RUN_SOURCE = "production_run"
PRODUCTION_RUN_REF_PREFIXES: tuple[str, ...] = ("role:", "run:")


def split_invocations(cap: dict[str, Any]) -> dict[str, Any]:
    """A row's `invocation` events, split into consult trials and every other invocation.

    ONE split for every reader that must tell the two apart (`switch_review`'s ON-but-idle rule and
    `capability_firing_monitor.silence_evidence`), so no two readers can disagree about which
    invocation was a trial. A trial is an invocation under `ADVICE_REF_PREFIX`: an advised candidate
    was triggered, from any session, through the ungated `heartbeat`. The rest are NOT "ticks": the
    outcome bridge credits external CI runs the same way.

    Returns `trial` and `other`, the timestamps of each class in history order, and `newest`, the
    newest invocation event as `(timestamp, is_trial)`, the later-recorded on a tie, or None when the
    row has none. Read from `event_history` alone: a causal reconciliation sets `last_invocation`
    without any event, so the field cannot say which class moved it.
    """
    trial: list[int] = []
    other: list[int] = []
    newest: tuple[int, bool] | None = None
    for event in cap.get("event_history") or []:
        if event.get("type") != "invocation":
            continue
        stamp = int(event.get("timestamp") or 0)
        is_trial = str(event.get("ref") or "").startswith(ADVICE_REF_PREFIX)
        (trial if is_trial else other).append(stamp)
        if newest is None or stamp >= newest[0]:
            newest = (stamp, is_trial)
    return {"trial": trial, "other": other, "newest": newest}


KNOWN_GATES: dict[str, dict[str, Any]] = {
    "route-weights-export": {
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "The daily export is a deterministic routing rail; rail-exercise:routing can exercise "
            "the fixture export contract, while the live cadence remains shadow write-only."
        ),
        "status": "shadow",
        "entrypoint": "route_weights_export.py:main",
        "matcher": {"kind": "tick_phase", "name": "route-weights-export"},
        "trigger_cadence": "daily",
        "flags_defaults": {"ORCH_ROUTE_WEIGHTS_PUBLISH": "0"},
        "output_artifact": "$ORCH_STATE_DIR/route-weights-export.json",
        "downstream_consumer": "route_weights_export.py:publish_document hands the document to the Workflows config repository",
        "learning_sink": "feedback.py agent_switches rows (source='policy', delegation_source in route_weights/route_weights_exploration) and their PR durability outcomes",
        "gate_reason": (
            "remote publication requires ORCH_ROUTE_WEIGHTS_PUBLISH=1, which is ON since the owner's "
            "2026-09-21 decision (~/.bash_profile): the tick publishes hourly to exports/route-weights "
            "when the artifact changes, and the local router consumes the export live (comparative "
            "rank and tilt, 2026-11-27)"
        ),
        "gate_evidence": "latest-version, thresholded fixture export preserves reserve-seat separation",
        "evidence_threshold": "each public ranking row has n_obs >= min_observations",
        "kill_switch": "ORCH_DISABLE_STEPS=route-weights-export",
        "rollback": "disable the cadence step; consumer fails open to its own policy; leave exports/route-weights unmerged",
        "notes": (
            "dedup: checked feedback.py route-weights CLI/report, exploration_review.py, and "
            ".github/scripts/orchestrator_skill.py; local reports and skill-context export exist "
            "but no route-weights export/publish artifact is present. 2026-11-28: no longer a "
            "write-only shadow: published on cadence since 2026-09-21 and consumed by the hosted "
            "policy and the local router; value-chain row 'works' (outcome 93, success 81). Held by "
            "auto-renew on outcomes, not by hand renewal."
        ),
    },
    "comparative-tilt": {
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "Router pacing draw applies the LP comparative tilt automatically on local starts when "
            "ORCH_LOCAL_COMPARATIVE!=0 and route_enabled is true; rail-exercise:routing offers its "
            "read-only accounting and draw fixture."
        ),
        "status": "wired",
        "entrypoint": "router.py:_pacing_choice",
        "matcher": {"kind": "env", "name": "ORCH_LOCAL_COMPARATIVE", "equals": "1"},
        "trigger_cadence": "per local implement route decision",
        "flags_defaults": {"ORCH_LOCAL_COMPARATIVE": "1"},
        "output_artifact": "runs.routing_metadata.route_decision.comparative_tilt",
        "downstream_consumer": (
            "router.py:select_agent applies the tilted pacing draw; "
            "dispatcher.py:_routing_metadata stores route_decision on the run; "
            "value_chain_monitor.py:report counts its chain"
        ),
        "learning_sink": (
            "feedback.py runs (routing_metadata.route_decision.comparative_tilt) "
            "and outcomes.durability"
        ),
        "gate_reason": (
            "comparative tilt is wired on local pacing draws (ORCH_LOCAL_COMPARATIVE=1) "
            "and graded from Brain run records before promotion"
        ),
        "gate_evidence": (
            "tilted draws record pacing_decision.comparative_tilt with floor, shares, "
            "and per-candidate base/tilted tier weights on runs.routing_metadata.route_decision"
        ),
        "evidence_threshold": (
            "first 50 tilted runs shift LP-assigned share by at least half the intended shift "
            "and 30 resolved outcomes reach >= 95% durability"
        ),
        "kill_switch": "ORCH_LOCAL_COMPARATIVE=0",
        "rollback": (
            "set ORCH_LOCAL_COMPARATIVE=0 to disable comparative tilt and rank; "
            "pacing falls back to base posterior*pacing weights"
        ),
        "notes": (
            "dedup: checked router.py (_pacing_choice, route_decision_record), "
            "route-weights-export, and thompson-hybrid-routing; comparative tilt (#1503) "
            "and its decision record (#1508) are live, with no ledger row or value-chain "
            "monitor row measuring the tilt from runs and outcomes"
        ),
    },
    "research-usage-guard": {
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "Deterministic admission control for research followups, invoked by exp_abcd's "
            "followup path. Admission control selected by the admitted is no control, so no "
            "agent surface may offer it; its read surface is the anomaly report it emits."
        ),
        "status": "wired",
        "entrypoint": "research_usage_guard.py:main",
        "matcher": {"kind": "tick_phase", "name": "research-usage-guard"},
        "trigger_cadence": "daily local report plus every optional-research admission",
        "flags_defaults": {
            "ORCH_RESEARCH_ARM": "0",
            "ORCH_RESEARCH_USAGE_BYPASS": "0",
        },
        "output_artifact": "research-usage-report.json and research_usage_opportunities rows",
        "downstream_consumer": (
            "exp_abcd.py:followup consumes the opportunity decision before a follow-up; "
            "value_chain_monitor.py:_research_usage_guard_population via switch_review.py "
            "(revival #1941)"
        ),
        "learning_sink": "feedback research-usage opportunity ledger and observed review runs",
        "gate_reason": "optional research is fail-closed on missing provenance, anomaly, and budget",
        "gate_evidence": "pre-dispatch decision and terminal outcome share one opportunity id",
        "evidence_threshold": "seven days with zero missing-spec judge calls and budgets respected",
        "notes": "dedup: checked research scheduler, experiment followup, feedback telemetry, and "
        "capacity controls; no existing control bound immutable-input admission to a local budget",
    },
    "local-model-profile-trial": {
        # Findability, declared ON THE GATE ENTRY. A twin entry in the declarations
        # table is forbidden: reconciliation merges the two dicts and the twin CLOBBERS
        # the gate's own fields (measured: the canary status vanished from the summary
        # view the moment a twin existed).
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "read by the weekly review from the fleet's own runs (model_change_review), so no agent "
            "selects it; its lab-trial transport (model_profile_trial_bridge) stays quarantine-only. "
        ),
        "status": "shadow",
        # The lab task was replaced by a comparison on live work (owner decision 2026-12-23): 0 real
        # trials in 120 days, against hundreds of rated runs a month on every new main model.
        "entrypoint": "model_change_review.py",
        "matcher": {"kind": "observed_change", "name": "agent-main-model"},
        "trigger_cadence": "weekly, before the switch review; read when a main-model change has enough runs",
        "flags_defaults": {
            "assignment": "instrumentation",
            "learning_enabled": False,
            "promotion_allowed": False,
        },
        "output_artifact": "model-change-review.json",
        "downstream_consumer": "switch_review.py:main_model_lines; "
        "instrument_findings.py:model_change_findings",
        "learning_sink": "none; it informs the choice of a main model and switches nothing",
        "gate_reason": "advice only: a clear drop is one issue, and the choice is the owner's",
        "gate_evidence": "rated implement runs before and after each main-model change",
        "evidence_threshold": "each of the next 3 main-model changes gets a verdict and at least one "
        "is cited in a model decision by 2027-06-30, else it retires",
    },
    "completion-event-lineage": {
        # Findability, declared ON THE GATE ENTRY. A twin entry in the declarations
        # table is forbidden: reconciliation merges the two dicts and the twin CLOBBERS
        # the gate's own fields (measured: the canary status vanished from the summary
        # view the moment a twin existed).
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "feedback.record_completion_event is the Brain's lineage write path, invoked by the "
            "tick:learning pattern-miner cadence; no agent selects a lineage stamp. "
        ),
        "status": "canary",
        "entrypoint": "feedback.py:record_completion_event",
        "matcher": {"kind": "feedback_event", "name": "record_run"},
        "trigger_cadence": "every dispatch, attempt, outcome, and durability update",
        "flags_defaults": {"enabled": True, "max_event_bytes": 12288},
        "output_artifact": "feedback.completion_events + feedback.influence_edges",
        # 2026-12-13: the lineage's acting consumer is the capability edge writer, which anchors every
        # accepted edge on the run's accepted event and propagates outcomes over it (4,444 runs in
        # 90 d); the pattern miner's episode export accepted 0 of 4,862 events (no research subject).
        "downstream_consumer": (
            "feedback.py:_latest_completion_event_id; feedback.py:_propagate_outcome_lineage_in_conn; "
            "feedback.py:completion_event_episodes"
        ),
        "learning_sink": "feedback Brain completion-event tables",
        "gate_reason": "safe-envelope lineage is in a bounded canary before active promotion",
        "gate_evidence": "normal dispatch/outcome hooks and offline seven-phase fixtures are enabled",
        "evidence_threshold": "distinct durable subjects retain complete non-orphan lineage without redaction regressions",
    },
    "live-keepalive-supervisor": {
        "downstream_consumer": "keepalive_supervisor.py:close_verified_issues; redirect_shadow.py:record_redirect; periodic_report.py:format_human",
        "learning_sink": "feedback.outcomes via supervisor-close runs and capability influence edges",
        "notes": "dedup: supervisor CLI/cadence, trusted verifier_evidence parser, runtime_ac_gate merge recheck and feedback outcome store already exist. Extend those rails for opt-in post-merge closure; no second verifier, registry or event store. Improvement log and historical dormancy inventory checked for issue675. "
        "2026-12-07: activated at lane_hooks closer:stall (keepalive_supervisor_block); the closer's "
        "stalled-PR continuation is passed as lane_takeover, so the planner runs on PRs carrying "
        "keepalive-state (120 of 128 stalled PRs, 30 d) where keepalive's own needs-attention "
        "reached 3; escalated now reads redirect, not inspect (rail exercise arm-a red -> green).",
        "kill_switch": "ORCH_SUPERVISOR_CLOSE=0",
        "rollback": "Unset ORCH_SUPERVISOR_CLOSE; retain prior closure evidence, never reopen automatically.",
        # Findability, declared ON THE GATE ENTRY. A twin entry in the declarations
        # table is forbidden: reconciliation merges the two dicts and the twin CLOBBERS
        # the gate's own fields (measured: the canary status vanished from the summary
        # view the moment a twin existed).
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "the existing keepalive-stage2-plan cadence plans post-escalation recovery and, "
            "only with ORCH_SUPERVISOR_CLOSE=1, closes verified post-merge source issues. "
        ),
        "status": "wired",
        "entrypoint": "keepalive_supervisor.py",
        # The planner remains a cadence observer. Only a confirmed closure writes an
        # issue_closure outcome; planner invocations never fabricate delivery credit.
        "matcher": {"kind": "tick_phase", "name": "keepalive-stage2-plan"},
        "trigger_cadence": "existing keepalive-stage2-plan tick",
        "flags_defaults": {"live_supervisor_allowed": False, "ORCH_SUPERVISOR_CLOSE": "0"},
        "gate_reason": "redirect apply remains disabled; post-merge closure requires ORCH_SUPERVISOR_CLOSE=1",
        "gate_evidence": "only verified closure actions record outcomes",
        "evidence_threshold": "linked live role outcomes and disagreements satisfy the Stage 2 gate",
    },
    "thompson-hybrid-routing": {
        "downstream_consumer": "router.py:select_agent dispatches the sampled challenger",
        "status": "shadow",
        "entrypoint": "router.py",
        # RETIRED 2026-12-22 by owner decision (DECLARED_RETIREMENTS); from 2026-12-08 it took its
        # share of exploration draws under `balanced` (router._balanced_draw_mode). router.py
        # heartbeats this only when Thompson ACTUALLY chose a challenger, and
        # dispatcher._exercised_capability_ids tags a run only when its recorded arm is
        # thompson-hybrid. The gate fields are CLEARED explicitly, not deleted: reconciliation
        # copies declared fields, so a deleted key would leave the old ledger value in place.
        "matcher": {"kind": "env", "name": "ORCH_EXPLORATION_MODE", "equals": "thompson-hybrid"},
        "trigger_cadence": "per route decision",
        "flags_defaults": {"ORCH_EXPLORATION_MODE": "epsilon-greedy"},
        "gate_blocks_execution": False,
        "gate_reason": None,
        "gate_evidence": None,
        "evidence_threshold": (
            "exploration_review: 30 outcome-bearing exploration runs per arm across 3 task types"
        ),
    },
    "strategy-experiments": {
        # Owner decision 2026-12-06: the experiment producer fields the `pair` strategy arm itself
        # (experiment_producer.strategy_pair_arm) and the switch defaults ON in orchestrate.sh.
        # invocation = a producer launch with a pair arm (tick._record_producer_strategy); usable =
        # the pair's candidate scored by every neutral judge (exp_abcd._producer_strategy_verdict,
        # `success`); acted on = the pair's candidate delivered (synthesis_promotion._mirror_strategy_edge).
        "downstream_consumer": "exp_abcd.py:prepare_arms launches the strategy's planned arms",
        "status": "wired",
        "entrypoint": "strategy_experiment.py",
        "matcher": {"kind": "env", "name": "ORCH_STRATEGY_EXPERIMENT", "equals": "1"},
        "trigger_cadence": "per experiment-producer launch on an implement subject",
        "flags_defaults": {"ORCH_STRATEGY_EXPERIMENT": "1"},
        "gate_reason": "the producer's own launch gates (trial verdict, pacing, daily cap) bound it",
        "gate_evidence": "orchestrate.sh exports ORCH_STRATEGY_EXPERIMENT=1 by default; =0 turns it off",
        # A REAL kill switch, not the seeding default "restore documented default-off gate" (2026-12-06).
        # That default is stamped on every gate with no declared kill_switch, and
        # `_has_default_off_switch` reads it as "held by a default-off flag", so evidence
        # acquisition refused to feed this row although its switch defaults ON.
        "kill_switch": "ORCH_STRATEGY_EXPERIMENT=0",
        "evidence_threshold": "a delivered pair-arm candidate reaches a durable outcome",
        "usable_signal": "success",
    },
    "synthesis-promotion": {
        # Findability, declared ON THE GATE ENTRY. A twin entry in the declarations
        # table is forbidden: reconciliation merges the two dicts and the twin CLOBBERS
        # the gate's own fields (measured: the canary status vanished from the summary
        # view the moment a twin existed).
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "exp_abcd followup -> synthesis_promotion.reconcile, fired mechanically on "
            "experiment_phase=evaluated; offering it would invite a second delivery controller. "
        ),
        "status": "wired",
        "entrypoint": "exp_abcd.py:followup -> synthesis_promotion.py:reconcile",
        "matcher": {"kind": "experiment_phase", "equals": "evaluated"},
        "trigger_cadence": "bounded exp_abcd followup cadence",
        "flags_defaults": {
            "ORCH_FOLLOWUP_SHIP_GATE": "1",
            "direct_publication_allowed": False,
            "auto_merge_allowed": False,
        },
        # A REAL kill switch, not the seeding default "restore documented default-off gate" (2026-12-06).
        # That default is stamped on every gate with no declared kill_switch, and
        # `_has_default_off_switch` reads it as "held by a default-off flag", so evidence
        # acquisition refused to feed this row although its switch defaults ON.
        "kill_switch": "ORCH_FOLLOWUP_SHIP_GATE=0 (refuses live reconcile; on by default)",
        "output_artifact": "experiment synthesis-promotion.json plus one verified delivery candidate",
        "downstream_consumer": "synthesis_promotion.py:default_delivery_discovery links an external delivery; synthesis_promotion.py:default_mirror_outcome mirrors its measured outcome",
        "learning_sink": "feedback synthesis outcome, influence edges, and source-arm completion lineage",
        "gate_reason": "candidate publication and merge remain outside the experiment harness",
        "gate_evidence": "candidate_ready requires synth_verified and direct publication is structurally false",
        "evidence_threshold": "one externally delivered candidate reaches a joined durable outcome without duplicate transitions",
        "usable_signal": "success",
    },
    "range-lane-rollout": {
        "downstream_consumer": "range_lane_rollout.py:main delegates only on the triple-guarded apply branch",
        "status": "canary",
        "entrypoint": "range_lane_rollout.py",
        "matcher": {"kind": "env", "name": "ORCH_RANGE_LANE_ROLLOUT", "equals": "1"},
        # A REAL kill switch, not the seeding default "restore documented default-off gate" (2026-12-06).
        # That default is stamped on every gate with no declared kill_switch, and
        # `_has_default_off_switch` reads it as "held by a default-off flag", so evidence
        # acquisition refused to feed this row although its switch defaults ON.
        "kill_switch": "ORCH_RANGE_LANE_ROLLOUT=0",
        # Its heartbeats fire ONLY on the live-apply branch of range_lane_rollout.main. Since
        # 2026-12-06 (owner decision) that branch runs daily in the active tick: the July trial
        # window that forced the switch off is removed, so `gate_blocks_execution` is declared
        # False — a silent row is now a real finding (the monitor's job), not a declared hold. It
        # must be an explicit False: reconciliation copies only keys the declaration carries, so a
        # removed key would leave the live ledger's old True in place.
        # Population: opener-core's range-typed records beside the backlog; it dispatches only an
        # unstarted `ready` record, so a quiet day is `drainable 0` in range-rollout.json.
        "gate_blocks_execution": False,
        "trigger_cadence": "its situation (a fresh range-typed opener `ready` record, read every "
        "tick by range_lane_rollout.py --due) and daily; max one dispatch per 24 h",
        "notes": "2026-12-13 slot trigger, dedup: the handoff (opener `ready` records, router claim, "
        "triple guard) existed and was sound; only its trigger was wrong. Over 39.6 days the opener "
        "typed 31 issues range (all testgen) and started each in the round that judged it (median "
        "0 min); a range-typed record waited `ready` only when its cap was full (2 of 15 such waits, "
        "77-944 min), which a once-a-day run met by chance only (143 days idle). Activated the "
        "situation trigger in place; no new handoff. The contracts themselves already reach the "
        "opener's local starts through lane_hooks (opener:start), and the codemod campaign trial "
        "dispatches its range arm through this module.",
        "flags_defaults": {
            "module_default": {"ORCH_RANGE_LANE_ROLLOUT": "0"},
            "orchestrate_default": {"ORCH_RANGE_LANE_ROLLOUT": "0"},
        },
        "gate_reason": "live dispatch needs --apply --confirm-rollout and ORCH_RANGE_LANE_ROLLOUT=1, "
        "which orchestrate.sh no longer exports (retired 2026-12-23, DECLARED_RETIREMENTS)",
        "gate_evidence": "orchestrate.sh exports ORCH_RANGE_LANE_ROLLOUT=0 by default since "
        "2026-12-23; range_lane_rollout.main refuses --apply without it",
        "evidence_threshold": "a dispatched opener range item reaches a joined durable outcome",
    },
    "runtime-ac-checks": {
        "downstream_consumer": "merge_guard.py:evaluate_merge_gate consumes the runtime gate verdict",
        "notes": "dedup: runtime_ac authoring prompt, gate, ingest and weekly report already exist; "
        "extend those edges with unattended issue-derived shadow specs and coverage-free named "
        "checks. Shadow events never update outcomes or implicitly require a merge gate. "
        "2026-10-05 placement: the tick's copy of the closer gate is removed, because no closer "
        "item can be delegated (1,243 events for fleet PRs in 30 days, all skipped, 0 executed); "
        "the gate's executable seat is merge_guard's terminal merge, unchanged (PR labels or a "
        "spec). merge_guard's selftest no longer writes its o/r#5 and o/r#6 fixtures into the Brain "
        "it is pointed at: 3,702 such rows since 2026-08-21 were read by the flow monitor as live "
        "firing while real fleet executions were 0. Issue576 dedup: existing authoring, gate, "
        "ingest, weekly reader and panel exact-head provisioner are reused; wire the ingest "
        "to bounded disposable checkouts without a new capability, outcome store or merge gate. "
        "Issue585 dedup: extend durability_sweep and the same runtime runner/completion plane "
        "with merge-tip rechecks; no existing post-merge reexecution/reopen edge found. "
        "The dated reopen switch defaults OFF; no activation or provider verdict inferred. "
        "2026-12-12 restart (owner option A) dedup: the probe, the value-chain reader, the "
        "post-merge recheck and lane_hooks already exist; extended, nothing new. The renewal "
        "probe counted 'audited minus false' (the 12-11 'real 7' were 7 correct PASSes); it now "
        "counts a FAIL only when shown real: reproduced on main's tip after merge, or a confirmed "
        "head failure (reran, CI does not collect it) that a later head repaired "
        "(runtime_ac_gate.defect_audit). Demand is agent PRs whose issue names an executable "
        "check, not the runtime-ac label. A post-merge FAIL whose checks pass on main's tip is "
        "recorded superseded and never reopens. closer:pre-merge dedup: the shadow ingest (daily, "
        "6 of 191 merge heads), the post-merge recheck (after the merge) and break_premerge (records "
        "local_verify, never holds) exist; none runs the issue's checks on the head before it merges, "
        "so premerge_status extends the shadow runner to that head and lane_hooks draws the arm. "
        "2026-12-12 CI-collects evidence for the other 15 repos dedup: _head_ci_modules reads "
        "Orchestrator's declared shard list only; verify.read_junit parses this repo's own trusted "
        "junit keyed by module stem (lossy, no node identity); no reader of a fleet PR's CI artifacts "
        "existed. Extended _head_failure with ci_junit_collection (the junit Workflows' reusable "
        "Python CI publishes per python job, complete only when every test-running job is covered); "
        "unknown never confirms and is counted apart (ORCH_RUNTIME_AC_CI_JUNIT=0 restores the old "
        "behaviour). The pre-registered bar (56 per arm, one-sided exact Fisher) is unchanged. "
        "2026-12-13 job-log dedup: #1775's collector made any test job without a junit unknown "
        "(7 of 11 unknown heads of 30 read live); no reader of a job's own pytest report existed. "
        "ci_junit_collection now reads such a job's log, counted only when every pytest session in "
        "it is complete (header count = outcomes, summary, rootdir = checkout, sessions >= test "
        "steps); its files read as file_collected, never as proof of exclusion. gh reads retry a "
        "transient answer (2 of 30 heads). Live: complete heads 19 -> 23 of 30; Pension-Data and "
        "Travel-Plan-Permission now reach confirmed. Kill switch ORCH_RUNTIME_AC_CI_LOGS=0. "
        "2026-12-17 derived break (owner decision 'Consumer + derive checks') dedup: "
        "break_premerge already derives a deliberate break from a PR's changed test FUNCTIONS "
        "(pr_test_files, pr_test_nodes, _pr_tests_criterion) at the closer's guarded_merge; the "
        "keepalive shadow path did not, and recorded shadow_no_executable_check (62 PRs after the "
        "#1871 deploy, 32 changing tests and Python source). Extended, nothing new: the ingest "
        "reads the PR's file list and spends a slot only on a PR changing both "
        "(runtime_ac_gate.shadow_derived_slot); observe_shadow_spec adds break_premerge's "
        "criterion to its copy of the spec, measured against the merge base; a head with nothing "
        "to derive is indexed once (shadow_no_derivable_check). Kill switch "
        "ORCH_RUNTIME_AC_DERIVED_BREAK=0. "
        "2026-12-17 hollow consumer dedup: the closer's pre-merge hold consumes head_failure only "
        "(retired 2026-12-16, and it blocks); break_premerge.repair_block consumes hollow verdicts "
        "only at closer:repair; keepalive already takes work from visible PR-body checkboxes "
        "outside its managed block (Workflows GoalsAndPlumbing). Extended that route, nothing new: "
        "runtime_ac_hollow appends one marked checkbox per hollow break check to an open keepalive "
        "PR's live body; merge_guard counts no PR tasks, so nothing holds. Open PRs take shadow "
        "slots first (57 of 63 first FAILs had been seen after the merge). Pass number: "
        "runtime_ac_hollow.py --report, of the first 10 routed. Kill switch "
        "ORCH_RUNTIME_AC_HOLLOW_TASK=0. "
        "2026-12-19 owner decision (AskUserQuestion) 'Count once the test is fixed': a confirmed "
        "hollow test counts as a SUCCESS only after the PR's agent strengthens it, shown by a later "
        "head or the merge passing that break check. Dedup: renewal_conditions.runtime_ac_real_defect "
        "already counted it (defect_audit -> _confirmed_hollow_tests); the value-chain row did not "
        "(acted_on/outcome/success came from 2 October delivery edges onto keepalive runs). "
        "Extended, nothing new: runtime_ac_hollow.finding_state classifies each routed finding "
        "(strengthened / still_hollow / ungraded / waiting) on that same rule; report and the row's "
        "situation_chain (value_chain_monitor.runtime_ac_hollow_chain) both read it. acted_on = "
        "routed; success = strengthened; still hollow = terminal failure; a merge the recheck could "
        "not grade = excluded, never a failure. Live at the change: routed 0, real defects 0.",
        "status": "canary",
        "entrypoint": "runtime_ac_gate.py",
        "matcher": {"kind": "env", "name": "ORCH_RUN_RUNTIME_AC", "equals": "1"},
        "trigger_cadence": "required closer gate",
        "flags_defaults": {
            "orchestrate_default": {"ORCH_RUN_RUNTIME_AC": "1"},
            "command_execution_default": {"ORCH_RUNTIME_AC_ALLOW_COMMANDS": "0"},
            "pytest_node_admission_default": {"ORCH_RUNTIME_AC_PYTEST_NODES": "1"},
            "post_merge_commands_default": {"ORCH_RUNTIME_AC_POST_MERGE_COMMANDS": "1"},
            "post_merge_reopen_default": {"ORCH_RUNTIME_AC_REOPEN": "auto"},
            "shadow_budget_default": {"ORCH_RUNTIME_AC_SHADOW_BUDGET": "12"},
            "derived_break_default": {"ORCH_RUNTIME_AC_DERIVED_BREAK": "1"},
            "hollow_task_default": {"ORCH_RUNTIME_AC_HOLLOW_TASK": "1"},
        },
        "gate_reason": (
            "advisory canary is limited to explicit runtime-AC items; the keepalive ingest's "
            "command execution stays opt-in (ORCH_RUNTIME_AC_ALLOW_COMMANDS=0) except the "
            "machine-built pytest-node shape, admitted by default since 2026-12-10 "
            "(ORCH_RUNTIME_AC_PYTEST_NODES=0 is its kill switch; shadow checks run in the "
            "repository venv), while the post-merge recheck runs command checks by default "
            "(ORCH_RUNTIME_AC_POST_MERGE_COMMANDS=1, its own kill switch)"
        ),
        "gate_evidence": (
            "required closer must carry a runtime-AC label or spec; "
            "ORCH_RUNTIME_AC_REOPEN defaults auto: a FAIL reopens its issue once 10 post-merge "
            "rechecks have executed (runtime_ac_gate.reopen_policy), unless the failing checks pass on "
            "main's tip (superseded, comment only); =0 is the kill switch, =1 "
            "forces; rollback: ORCH_RUNTIME_AC_REOPEN=0; comments remain"
        ),
        "evidence_threshold": "joined gate artifacts and durable outcomes demonstrate useful discrimination",
    },
    "redirect-apply-bootstrap": {
        # Findability, declared ON THE GATE ENTRY. A twin entry in the declarations
        # table is forbidden: reconciliation merges the two dicts and the twin CLOBBERS
        # the gate's own fields (measured: the canary status vanished from the summary
        # view the moment a twin existed).
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "the daily redirect apply/link cadence step, at most one authorised plan per day; an "
            "agent hand-applying would bypass the self-gating that defines it. "
        ),
        "status": "canary",
        "entrypoint": "redirect_apply.py:apply_candidates",
        "matcher": {"kind": "evidence_gate", "name": "redirect_apply_bootstrap_eligible"},
        "trigger_cadence": "daily",
        "flags_defaults": {"ORCH_REDIRECT_APPLY_BOOTSTRAP": "0"},
        "output_artifact": "redirect_apply corpus events (kind=redirect_apply) + outcome links",
        "downstream_consumer": "redirect_plan.py:apply_plan",
        "learning_sink": "feedback role runs and linked outcomes",
        "kill_switch": "ORCH_REDIRECT_APPLY_BOOTSTRAP=0",
        "rollback": {"transition": "retired"},
        "gate_reason": "RETIRED 2026-11-28 by owner decision (DECLARED_RETIREMENTS): armed "
        "2026-08-21, it never authorised a plan and has had 0 current candidates since 2026-10-02; "
        "orchestrate.sh now exports ORCH_REDIRECT_APPLY_BOOTSTRAP=0",
        "gate_evidence": "ORCH_REDIRECT_APPLY_BOOTSTRAP defaults to 0 in orchestrate.sh; apply "
        "refuses a live pid, a foreign claim, an un-stamped plan, a repeat target",
        "evidence_threshold": "synced_role_outcomes reaches LINKED_OUTCOME_TARGET and "
        "linked_disagreements reaches DISAGREEMENT_OUTCOME_TARGET, at which "
        "point bootstrap_needed goes false and the capability self-disables",
        "notes": "dedup 2026-08-21: searched by concept for apply/supervised/autonomous/"
        "confirm_target/auto_apply across the tree before writing anything. "
        "redirect_plan.apply_plan EXISTS and is complete (exact confirm_target, "
        "prompt-written-first, pid-dead skip, non-fatal claim release, abort on delegate "
        "failure) but had ZERO callers — the only reference was this ledger's own "
        "downstream_consumer string, so the record asserted a consumer that did not "
        "exist. redirect_shadow.summarize already computes ready_for_supervised_apply; "
        "keepalive_supervisor already computes the deficits and writes the per-target "
        "redirect reports. Nothing was rebuilt: this adds the missing CALLER over those "
        "reports plus the automatic outcome linker. It exists because the gate is a "
        "STRUCTURAL DEADLOCK — synced_role_outcomes counts only accepted/applied advice "
        "(join_role_to_outcome returns synced=False when accepted=False, and historical "
        "links are deliberately synced=False/not_role_learning=True), so the gate that "
        "authorises applying requires 10 applied outcomes. Measured 2026-08-21: 143 "
        "proposals, 119 valid, 124 historical replays (that route EXHAUSTED), "
        "synced_role_outcomes=5 and linked_disagreements=0, the 5 created by hand. The "
        "owner-review design produced 5 links in ~2 months, which CLAUDE.md §3 forbids "
        "as a per-item approval queue.",
    },
    "role-redirect": {
        "status": "shadow",
        "entrypoint": "roles.py:run_redirect_agent",
        "matcher": {"kind": "role", "equals": "redirect"},
        "trigger_cadence": "redirect sweep and supervised CLI",
        "flags_defaults": {
            "apply": False,
            "ORCH_ROLE_SHADOW": "1",
            "ORCH_REDIRECT_SWEEP_RECORD_CORPUS": "0",
        },
        "output_artifact": "redirect plan and optional shadow-corpus row",
        "downstream_consumer": "redirect_plan.py:apply_plan",
        "learning_sink": "feedback role runs and linked outcomes",
        "gate_reason": "RETIRED 2026-11-28 by owner decision (DECLARED_RETIREMENTS): the sweep's "
        "role calls and corpus rows are off (ORCH_REDIRECT_SWEEP_RECORD_CORPUS=0); the watch sweep "
        "itself still runs as the stall-demand record",
        "gate_evidence": "roles.py refuses mutation and redirect_plan requires explicit apply confirmation",
        "evidence_threshold": "linked role outcomes demonstrate improvement over deterministic baseline",
    },
    "role-prompt": {
        "status": "wired",
        "entrypoint": "roles.py:run_prompt_agent",
        "matcher": {"kind": "role", "equals": "prompt"},
        "trigger_cadence": "none since 2026-11-28 (was: underspecified or high-risk local dispatch)",
        "flags_defaults": {"dispatch": False, "ORCH_ROLE_SHADOW": "1"},
        "output_artifact": "validated dispatch prompt",
        "downstream_consumer": "dispatcher.py:plan_dispatch consumes validated role-authored prompts",
        "learning_sink": "feedback role runs and linked outcomes",
        "gate_reason": "RETIRED 2026-11-28 by owner decision (DECLARED_RETIREMENTS): the dispatch "
        "seam selects no role (roles.DISPATCH_ROLES is empty); the batch CLI stays for hand use",
        "gate_evidence": "selector diagnostics distinguish no match from capacity/gate withholding",
        "evidence_threshold": "five linked outcomes, three durable, and at least one rejected counterfactual",
    },
    "role-decomposer": {
        "status": "shadow",
        "entrypoint": "roles.py:run_decomposer_agent",
        "matcher": {"kind": "role", "equals": "decomposer"},
        "trigger_cadence": "none since 2026-11-28 (was: task_type=epic or epic_lane dispatch)",
        "flags_defaults": {"dispatch": False, "ORCH_ROLE_SHADOW": "1"},
        "output_artifact": "validated subtask DAG and dispatch prompts",
        "downstream_consumer": "epic_lane.py:build_dispatch_prompts validates the role DAG before worker prompts",
        "learning_sink": "feedback role runs and linked outcomes",
        "gate_reason": "RETIRED 2026-11-28 by owner decision (DECLARED_RETIREMENTS): the dispatch "
        "seam no longer selects it (roles.DISPATCH_ROLES) and a redirect decompose verdict no "
        "longer calls it (redirect_plan._decomposition)",
        "gate_evidence": "roles.py does not dispatch generated subtasks",
        "evidence_threshold": "linked decomposition outcomes beat baseline task delivery",
    },
    "role-triage": {
        "status": "shadow",
        "entrypoint": "roles.py:run_triage_agent",
        "matcher": {"kind": "role", "equals": "triage"},
        "trigger_cadence": "one opener candidate snapshot per active cycle, independent of dispatch lane",
        "flags_defaults": {
            "dispatch": False,
            "ORCH_ROLE_SHADOW": "1",
            "ORCH_TRIAGE_SHADOW": "1",
            "ORCH_TRIAGE_CONSUME": "0",
        },
        "notes": "dedup: extends roles.run_triage_agent and activate_tick_triage; existing improvement log and dormancy inventory checked. triage_shadow adds the production read-only candidate caller, no new role or registry. Issue583 dedup: extend that same shadow with atomic ranking publication and completed-run consumption edges; existing improvement log and dormancy inventory checked; no second role or store. "
        "2026-12-07 dedup (lane_hooks opener:start): improvement-log search 'role-triage' "
        "(35 hits), "
        "capabilities inventory (exercised, deliberately_gated), roles.run_triage_agent and "
        "triage_shadow unchanged; no other reader of the corpus exists, so lane_hooks."
        "triage_verdict reads it through triage_shadow.corpus_path. Its per-issue scope verdict "
        "(needs_scope/skip/monitor) is active at opener:start; ordering stays behind "
        "ORCH_TRIAGE_CONSUME (opener ordering-bound in 72 of 2,261 non-freeze rounds, 30 d). The "
        "lifecycle gate's 11 failures are keepalive runs with fleet-verifier NON_PASS, adjudicated "
        "PASS, merged and durable; max_failures 0 has no drain for them (latched). "
        "2026-12-08 dedup (role_disagreement made countable): grep found the name only in ledger "
        "data, no evaluator; outcomes.backfill_triage_disagreements grades rejected counterfactual "
        "triage edges (2 ever, both unattributed), a different population; lane_hooks' opener "
        "outcome reader (closer disposition) and the opener's own rounds log are reused, so "
        "lane_hooks.triage_disagreement adds no store. 2026-12-09 dedup (reach): the hourly "
        "cycle (triage_shadow.discover_candidates) searched only priority-labelled issues; it "
        "now also adds up to OPENER_EXTRA_CAP unverdicted opener candidates read from the "
        "opener's rounds log, in the same one model call; no new caller, role or store. "
        "2026-12-10 dedup (reach, opener wait): grep 'triage_wait'/'pending' in src and "
        "opener-core, improvement-log 'verdict reach'/'triage_wait' (0 hits), open PRs: absent. "
        "34 of 36 unverdicted first local starts (2 d) were younger than 1 h, 25 first listed "
        "in the round that started them; the opener now holds such a start one round and fires "
        "triage_shadow.pending_pass (same role call, verdict-only rows, pass=opener-wait); no "
        "new role or store.",
        "output_artifact": "validated ranked backlog proposal",
        "downstream_consumer": "lane_hooks.py:triage_scope_block puts a flagged issue's scope "
        "verdict into the opener:start brief; triage_shadow.py:consume orders candidates only "
        "behind ORCH_TRIAGE_CONSUME; switch_review.py:format_report reports consumption",
        "learning_sink": "feedback role runs and linked outcomes",
        "gate_reason": "ranking is consumed only behind ORCH_TRIAGE_CONSUME; cannot claim, label or dispatch work",
        "gate_evidence": "tick records agreement/disagreement without changing deterministic routing",
        "evidence_threshold": "five linked outcomes, three durable, and triage's flags shown to "
        "predict worse outcomes at opener:start (role_disagreement: at least "
        f"{ROLE_DISAGREEMENT_CRITERIA['role_disagreement_min_judged']} judged flagged and "
        "unflagged starts, flagged success lower by at least "
        f"{round(ROLE_DISAGREEMENT_CRITERIA['role_disagreement_min_gap'] * 100)} points)",
        # Declared here, not typed into the live ledger: the threshold is reviewed in a diff, and
        # gate_readiness reads the reconciled row (owner decision 2026-12-08, "Count it from #1608").
        "gate_criteria": {
            "min_independent_durable_reuse": 3,
            "min_linked_outcomes": 5,
            "requires": ["role_disagreement"],
            **ROLE_DISAGREEMENT_CRITERIA,
        },
    },
    "role-adjudicator": {
        "status": "shadow",
        "entrypoint": "roles.py:run_adjudicator_agent",
        "matcher": {"kind": "role", "equals": "adjudicator"},
        "kill_switch": "ORCH_ADJUDICATOR_LIVE_SHADOW=0",
        "rollback": (
            "set ORCH_ADJUDICATOR_LIVE_SHADOW=0 (unsetting it restores the default, ON); the "
            "live_shadow_advice events and capability-program/adjudicator-live.json remain and are "
            "consumed by nothing"
        ),
        "trigger_cadence": (
            "bounded retrospective replay and closer recorded-verdict disagreement; daily live "
            "shadow on new disputes (adjudicator_live.py, at most ORCH_ADJUDICATOR_LIVE_LIMIT per "
            "run)"
        ),
        "flags_defaults": {
            "dispatch": False,
            "ORCH_ROLE_SHADOW": "1",
            "live_shadow_default": {"ORCH_ADJUDICATOR_LIVE_SHADOW": "1"},
            "live_limit_default": {"ORCH_ADJUDICATOR_LIVE_LIMIT": "3"},
        },
        "output_artifact": "validated blocker adjudication; capability-program/adjudicator-retro.json",
        "downstream_consumer": "switch_review.py:format_report consumes agreement and cost summaries",
        "notes": "dedup 2026-10-05: existing roles.run_adjudicator_agent and feedback.record_role_run reused; extend retrospective evidence and closer eligibility, no new capability or outcome store; 2026-10-07: collector and role case JSON already exist; extend immutable collected-byte input preparation with whole-packet budget, retain semantic admission floor; 2026-12-07 dedup (improvement-log adjudicat, adjudicator_live/adjudicator_retro, this row): no new capability; the live arm's 2026-11-22 retirement was recorded on a one-truth-class pool and latched dispatch (its drain), so a retirement the current policy rejects is voided, and qualification needs 10 grades per truth class judged by balanced accuracy; 2026-12-09 dedup (improvement-log adjudicat, partitioned_review, this row): no new capability; the qualified collector already bounds the prompt, so it is extended to drop COPIES (criterion x path duplicated every file's bytes) and, with a complete diff patch only, derivable bytes; partitioned_review was not reused because it replaces immutable bytes with model summaries; the live grade treats a scaffold-only merge (bootstrap marker only) as FAIL truth, 10 of 21 PASS-truth upheld disputes having been such merges; 2026-12-10 OWNER DECISION (Tim, ~19:45Z, relayed by the overnight main session): from the next adjudicator decision on, FAIL truth counts only failures visible at merge time (a runtime-AC FAIL right after the merge, or broke_later whose stated repair PR changes lines the reviewed merge wrote); attempt 5 decides bind/no-bind on the pre-registered rule (a, every durability FAIL), with (b) reported alongside; implemented as adjudicator_live truth_mode 'visible' in stranske/Orchestrator#1712, kill switch ORCH_ADJUDICATOR_TRUTH=acceptance; "
        "2026-12-11 OWNER DECISION (Tim, ~23:58Z, in the trial-5 session): redesign = fix the role's two rule errors (conceding a named defect then calling it out of scope; excusing a check that failed on the merged code) and grade FAIL only where the blocker named the defect (fix PR restates a substantive concern bullet, IDF overlap >= 16) or named a failing check/test that later failed (runtime-AC post-merge FAIL); diagnosis: of 23 missed truth-FAIL rows in trial 5, 13 had blockers that named no defect, ceiling 0.56 under (a) even with the prompt fixed; correction recorded with it: the 521-dispute pool holds ~22 such FAIL cases, all already in sample3, so a larger replay adds no FAIL rows; implemented as truth_mode 'named' (default) and roles.ADJUDICATOR_DEFECT_RULES, kill switch ORCH_ADJUDICATOR_TRUTH=visible; dedup 2026-12-11 (adjudicator_live truth modes, fail-truth study scripts): extends refresh_truth, no new capability; "
        "2026-12-12 OWNER DECISION (Tim, ~00:40Z, trial-6 session): 'Value test first' - an earlier 'stop' recommendation was withdrawn as deficient (count bar 20 set without its ceiling of 13 named FAILs in the sample; demand drop overstated: production disputes ~45/month since November, October's 434 was a verifier non-pass spike); the bar becomes value: a missed named defect costs a repair PR of median 2 / mean 2.48 agent sessions and lives on main median 1.9 h (23 repairs measured), named-FAIL base rate 25/521 = 0.048, so binding pays only if TPR/FPR >= 8.0; trial-5 decisions re-scored give TPR 5/11, FPR 10/38, ratio 1.7; attempt 6 reruns the 102 cases with the fixed prompt when codex or gemini capacity returns, stop rule 2026-12-14T00:00Z; "
        "2026-12-12 ATTEMPT 6 FINAL (real trial, the 102 trial-5 disputes, code frozen at #1731+#1734, label named, scored 11:29Z): uncertified 9, decided 70; upheld on graded truth-PASS 17/34 (FPR 0.50); upheld on graded named-FAIL 10/12 (TPR 0.83); TPR/FPR 1.67 vs the pre-registered 8.0 -> NOT BOUND, net-negative at measured costs. Against the trial-5 re-score (TPR 0.45, FPR 0.26) the two defect rules raised upholds on both classes (TPR-FPR 0.19 -> 0.33); binding would need FPR <= ~0.10 at this TPR. Status stays retired; "
        "2026-12-12 AUDIT + RE-SCORE (owner: 'Fix and re-score here'): of the 17 upheld-on-PASS, 5 were real defects later repaired (3 through a PR closing the SAME issue without naming the merge: #478/#457, #477/#474, #483/#473), 2 real unrepaired, 6 not defects; durability_sweep now links same-issue fix PRs that change lines the merge wrote, and a named repaired defect is FAIL over a passed recheck. Pool named FAILs 56/521 (was 25) -> K 3.35; attempt 6 re-scored TPR 18/21, FPR 14/31, ratio 1.90 -> NOT BOUND (fix-title only: 45/521, K 4.27, ratio 1.81 -> NOT BOUND). Post-merge alert use: DROPPED by the owner after the re-score "
        "(~1-2 never-repaired defects a month vs ~3 false alerts and ~45 role runs); the role stays "
        "retired with no planned use, code kept",
        "learning_sink": "feedback role runs and linked outcomes",
        "gate_reason": "adjudication remains advisory",
        "gate_evidence": "role cannot directly merge, close, or relabel",
        "evidence_threshold": "linked adjudications demonstrate calibrated value",
    },
}


def _now() -> int:
    return int(time.time())


def _blank_capability(capability_id: str) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "capability_id": capability_id,
        "status": "observed",
        "owner": None,
        "matcher": None,
        "entrypoint": None,
        "trigger_cadence": None,
        "flags_defaults": {},
        "output_artifact": None,
        "downstream_consumer": None,
        "learning_sink": None,
        "activation_evidence": {},
        "last_match": None,
        "last_invocation": None,
        "last_success": None,
        "outcome_links": [],
        "gate_reason": None,
        "gate_evidence": None,
        "evidence_threshold": None,
        "activation_deadline": None,
        "expiry": None,
        "next_transition": None,
        "kill_switch": None,
        "rollback": None,
        "predecessor": None,
        "successor": None,
        "target_kind": None,
        "capability_version_id": None,
        "artifact_hash": None,
        "lifecycle_policy_hash": None,
        "lifecycle_policy": {},
        "causal_evidence": {},
        "routing_prior": {"alpha": 1.0, "beta": 1.0, "observations": 0},
        "rollback_pending": None,
        "event_history": [],
    }


def _stable_hash(namespace: str, value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
        "utf-8"
    )
    return "sha256:" + hashlib.sha256(namespace.encode() + b"\0" + encoded).hexdigest()


def _transition_in_place(
    cap: dict[str, Any], new_state: str, *, reason: str, timestamp: int, evidence_ref: str
) -> None:
    old_state = cap["status"]
    if new_state == old_state:
        return
    if new_state not in TRANSITIONS.get(old_state, set()):
        raise ValueError(f"illegal capability transition: {old_state} -> {new_state}")
    cap["status"] = new_state
    cap.setdefault("event_history", []).append(
        {
            "timestamp": timestamp,
            "type": "transition",
            "from": old_state,
            "to": new_state,
            "reason": reason,
            "evidence_refs": [evidence_ref],
        }
    )


def compiled_version_identity(
    capability_id: str,
    *,
    artifact: dict[str, Any],
    lifecycle_policy: dict[str, Any],
) -> dict[str, Any]:
    """Return the one immutable identity shared by ledger and target adapters."""
    policy = {**DEFAULT_PROMOTION_POLICY, **dict(lifecycle_policy or {})}
    policy["policy_version"] = CAPABILITY_POLICY_VERSION
    artifact_hash = _stable_hash("capability-artifact", artifact)
    policy_hash = _stable_hash("capability-lifecycle-policy", policy)
    version_id = (
        "capability-version:"
        + _stable_hash(
            "capability-version",
            {"capability_id": capability_id, "artifact_hash": artifact_hash},
        ).split(":", 1)[1][:32]
    )
    return {
        "capability_id": capability_id,
        "capability_version_id": version_id,
        "artifact_hash": artifact_hash,
        "lifecycle_policy_hash": policy_hash,
        "lifecycle_policy": policy,
    }


def resolve_entrypoint_sources(entrypoint: str, *, root: Path | None = None) -> list[Path]:
    """Real source files behind an entrypoint declaration, or [] when none resolve.

    Handles the forms actually present in the ledger: `exp_abcd.py`, `adapters.py/dispatcher.py`,
    `dispatcher.offload`, `capability_compiler.py:run_reference_workflow`. Returns [] rather than
    guessing when a path does not exist — an artifact hash over a file we cannot read would be a
    fabrication, and the whole point of the hash is that it is the real content.
    """
    base = Path(root) if root else ORCH
    found: list[Path] = []
    for part in str(entrypoint or "").split("/"):
        part = part.split(":", 1)[0].strip()
        if not part:
            continue
        if not part.endswith(".py") and "." in part:
            part = part.split(".", 1)[0] + ".py"  # `dispatcher.offload` -> dispatcher.py
        if not part.endswith(".py"):
            continue
        candidate = base / part
        if candidate.is_file() and candidate not in found:
            found.append(candidate)
    return found


def adopt_module_version(
    capability_id: str,
    *,
    path: Path = REG,
    root: Path | None = None,
    lifecycle_policy: dict[str, Any] | None = None,
    timestamp: int | None = None,
) -> dict[str, Any]:
    """Establish immutable version lineage for a capability MIGRATED into the ledger.

    `register_compiled_version` cannot do this: it refuses any existing capability whose immutables
    differ from the proposal, and every migrated record holds (None, None, None), so every attempt
    raised. That left routing permanently unreachable — `capability_routing_decision` requires
    lineage, so 0 of 33 capabilities could ever be eligible no matter how much evidence accrued.

    Adoption is deliberately NOT a way around immutability:
      * lineage is established only when currently UNSET — going from nothing to something is not
        changing an immutable;
      * the artifact is the sha256 of the capability's REAL entrypoint source, so a code change
        produces a different version id, and evidence stays attached to the version that earned it;
      * if lineage is already set and the source has since changed, this REPORTS drift and changes
        nothing — resolving that is a new-version decision, not a silent rewrite;
      * an unresolvable entrypoint refuses adoption rather than hashing a placeholder.

    Adoption does not activate anything. Routing also requires status=='active', which still has to
    be earned through the normal evidence path — this removes the structural blocker, not the gate.
    """
    now = _now() if timestamp is None else int(timestamp)
    with _locked(path):
        capabilities = _read_ledger_unlocked(path)["capabilities"]
        cap = capabilities.get(capability_id)
        if cap is None:
            raise ValueError(f"unknown capability: {capability_id}")
        sources = resolve_entrypoint_sources(cap.get("entrypoint") or "", root=root)
        if not sources:
            return {
                "capability_id": capability_id,
                "adopted": False,
                "reason": f"entrypoint does not resolve to readable source: {cap.get('entrypoint')!r}",
            }
        artifact = {
            "target_kind": "module",
            "entrypoint": cap.get("entrypoint"),
            "sources": [
                {"path": str(src.name), "sha256": hashlib.sha256(src.read_bytes()).hexdigest()}
                for src in sources
            ],
        }
        identity = compiled_version_identity(
            capability_id,
            artifact=artifact,
            lifecycle_policy=lifecycle_policy or cap.get("lifecycle_policy") or {},
        )
        current = (
            cap.get("capability_version_id"),
            cap.get("artifact_hash"),
            cap.get("lifecycle_policy_hash"),
        )
        proposed = (
            identity["capability_version_id"],
            identity["artifact_hash"],
            identity["lifecycle_policy_hash"],
        )
        if any(current):
            if current == proposed:
                return {
                    "capability_id": capability_id,
                    "adopted": False,
                    "reason": "already current",
                    "capability_version_id": current[0],
                }
            return {
                "capability_id": capability_id,
                "adopted": False,
                "reason": "version_drift",
                "detail": "source changed since lineage was established; this is a new-version "
                "decision, not an in-place rewrite",
                "current_version_id": current[0],
                "source_version_id": proposed[0],
            }
        cap["target_kind"] = "module"
        cap["capability_version_id"] = identity["capability_version_id"]
        cap["artifact_hash"] = identity["artifact_hash"]
        cap["lifecycle_policy_hash"] = identity["lifecycle_policy_hash"]
        cap["lifecycle_policy"] = identity["lifecycle_policy"]
        cap.setdefault("event_history", []).append(
            {
                "timestamp": now,
                "type": "module_version_adopted",
                "capability_version_id": identity["capability_version_id"],
                "sources": [s["path"] for s in artifact["sources"]],
            }
        )
        validate_capability(cap, now=now)
        _write_ledger_unlocked(path, capabilities)
        return {
            "capability_id": capability_id,
            "adopted": True,
            "capability_version_id": identity["capability_version_id"],
            "sources": [s["path"] for s in artifact["sources"]],
        }


def adopt_all_module_versions(*, path: Path = REG, root: Path | None = None) -> dict[str, Any]:
    """Adopt lineage for every capability that lacks it. Idempotent; reports refusals by reason."""
    results = [
        adopt_module_version(cid, path=path, root=root)
        for cid in sorted(_read_ledger_unlocked(path)["capabilities"])
    ]
    return {
        "adopted": [r["capability_id"] for r in results if r.get("adopted")],
        "skipped": {r["capability_id"]: r.get("reason") for r in results if not r.get("adopted")},
        "results": results,
    }


def register_compiled_version(
    capability_id: str,
    *,
    target_kind: str,
    artifact: dict[str, Any],
    lifecycle_policy: dict[str, Any],
    record: dict[str, Any],
    path: Path = REG,
) -> dict[str, Any]:
    """Register one immutable compiled version without profile/provider identity."""
    if target_kind not in TARGET_KINDS:
        raise ValueError(f"unsupported capability target_kind: {target_kind}")
    identity = compiled_version_identity(
        capability_id, artifact=artifact, lifecycle_policy=lifecycle_policy
    )
    artifact_hash = identity["artifact_hash"]
    policy = identity["lifecycle_policy"]
    policy_hash = identity["lifecycle_policy_hash"]
    version_id = identity["capability_version_id"]
    with _locked(path):
        capabilities = _read_ledger_unlocked(path)["capabilities"] if path.exists() else {}
        existing = capabilities.get(capability_id)
        if existing:
            immutable = (
                existing.get("capability_version_id"),
                existing.get("artifact_hash"),
                existing.get("lifecycle_policy_hash"),
            )
            proposed = (version_id, artifact_hash, policy_hash)
            if immutable != proposed:
                raise ValueError(f"immutable compiled capability changed: {capability_id}")
            return json.loads(json.dumps(existing))
        cap = {
            **_blank_capability(capability_id),
            **record,
            "capability_id": capability_id,
            "target_kind": target_kind,
            "capability_version_id": version_id,
            "artifact_hash": artifact_hash,
            "lifecycle_policy_hash": policy_hash,
            "lifecycle_policy": policy,
        }
        cap.setdefault("event_history", []).append(
            {
                "timestamp": _now(),
                "type": "compiled_version_registered",
                "capability_version_id": version_id,
                "artifact_hash": artifact_hash,
                "lifecycle_policy_hash": policy_hash,
            }
        )
        validate_capability(cap)
        capabilities[capability_id] = cap
        _write_ledger_unlocked(path, capabilities)
        return json.loads(json.dumps(cap))


def _causal_readiness(cap: dict[str, Any], rows: list[dict], now: int) -> dict[str, Any]:
    policy = {**DEFAULT_PROMOTION_POLICY, **(cap.get("lifecycle_policy") or {})}
    accepted = [row for row in rows if row["accepted_consumption"]]
    # A durable subject is a `success` tally, the same classification the prior counts. Reading
    # `durable_success` directly also counted an advisory role run holding a copy of its acting
    # run's outcome (keyed `triage:N-items`, a subject of its own) and a learning-excluded row.
    durable_subjects = sorted(
        {row["subject_id"] for row in accepted if row.get("tally_class") == "success"}
    )
    terminal = [row for row in accepted if row["terminal_outcome"]]
    # Count from feedback's tally_class — the single classification both this readiness view and
    # reconcile_causal_lifecycle's routing prior consume, so the gate's number and the prior's
    # number cannot drift apart. "Every terminal non-success is a failure" was the defect this
    # replaced: lifecycle churn nothing ever adjudicated trained as incapability (§2).
    failures = sum(1 for row in terminal if row.get("tally_class") == "failure")
    churn_unattributed = sum(
        1 for row in terminal if row.get("tally_class") == "churn_unattributed"
    )
    advisory_self_edges = sum(1 for row in accepted if row.get("tally_class") == "advisory_self")
    learning_excluded = sum(1 for row in terminal if row.get("tally_class") == "learning_excluded")
    role_association_edges = sum(
        1 for row in accepted if row.get("tally_class") == "role_association"
    )
    # Rework and evidence age read the SCORED rows only, the ones the prior counts: an excluded or
    # role-run row must neither block promotion with its rework nor refresh stale evidence.
    scored = [row for row in terminal if row.get("tally_class") in ("success", "failure")]
    rework = sum(1 for row in scored if row["rework"])
    latest = max((int(row["observed_ts"] or 0) for row in scored), default=0)
    max_age = int(policy["max_evidence_age_days"]) * 86400
    criteria = {
        "independent_durable_reuse": len(durable_subjects)
        >= int(policy["min_independent_durable_reuse"]),
        "failures": failures <= int(policy["max_failures"]),
        "rework": rework <= int(policy["max_rework"]),
        "evidence_age": bool(latest and now - latest <= max_age),
    }
    return {
        "ready": all(criteria.values()),
        "criteria": criteria,
        "durable_subjects": durable_subjects,
        "accepted_consumptions": len(accepted),
        "terminal_outcomes": len(terminal),
        # The terminal rows the prior counts (`success` or `failure`); a gate's
        # `min_linked_outcomes` reads this, never the raw terminal count.
        "scored_outcomes": len(scored),
        "failures": failures,
        # Excluded-but-VISIBLE: a gate that cannot say what it declined to count is the silent
        # no-op class again. These two numbers are what the old "failures" over-counted.
        "churn_unattributed": churn_unattributed,
        "advisory_self_edges": advisory_self_edges,
        # §2's classes, never a success or a failure: counted here so the set-aside is a number.
        "learning_excluded": learning_excluded,
        "role_association_edges": role_association_edges,
        "rework": rework,
        "latest_evidence_ts": latest,
    }


def _matches_trigger(cap: dict[str, Any], trigger: dict[str, Any]) -> tuple[bool, list[str]]:
    """Does this capability's declared matcher select this trigger?

    FAILS CLOSED (fixed 2026-08-09). The previous version looped over matcher keys and only
    recorded a mismatch for the six keys it recognised, so any OTHER shape — `{"kind": "role", ...}`,
    `{"field": "task_type", ...}`, an absent matcher entirely — produced no reasons and therefore
    "matched". Nine of fourteen declared matchers used those shapes, so they matched EVERY trigger.
    That was inert in production only because `capability_routing_decision` separately requires
    status=='active' and immutable lineage, neither of which any capability has yet; the moment one
    did, capabilities would have been credited with work they never touched.

    Every path now returns an explicit reason, and a shape this function cannot evaluate is a
    NON-match rather than a silent pass — the same rule applied everywhere else in this file:
    silence must never read as a pass.
    """
    matcher = cap.get("matcher") or {}
    if not matcher:
        # Nothing declared means nothing can route here. Reporting that as "matches everything"
        # is what made unwired capabilities look universally eligible.
        return False, ["no_matcher_declared"]

    trigger_values = {
        "repo": str(trigger.get("repository") or ""),
        "repository": str(trigger.get("repository") or ""),
        "task_type": str(trigger.get("task_type") or ""),
        "task_types": str(trigger.get("task_type") or ""),
        "lane": str(trigger.get("lane") or ""),
        "lanes": str(trigger.get("lane") or ""),
        "role": str(trigger.get("role") or ""),
    }
    reasons: list[str] = []

    # Shape A: {"field": <trigger field>, "operator": "in", "value": [...]} — the only shape that
    # can be replayed against recorded run history, and the one used by work-routed lanes.
    if "field" in matcher:
        field = str(matcher.get("field") or "")
        values = matcher.get("value")
        values = values if isinstance(values, list) else [values]
        actual = trigger_values.get(field)
        if actual is None:
            return False, [f"unknown_matcher_field:{field}"]
        if actual not in {str(v) for v in values}:
            return False, [f"{field}_mismatch"]
        return True, []

    # Shape B: {"kind": <k>, "equals"|"name": <expected>} — a typed trigger.
    #
    # GENERALISED 2026-08-09. This used to understand only `env` and `role` and refuse everything
    # else by name, which left four kinds (feedback_event, evidence_gate, supervised_trial,
    # experiment_phase) permanently unmatched — one capability stranded behind each. Rather than
    # add a branch per kind, a kind now matches against a SAME-NAMED field the caller supplies in
    # the trigger. Adding a new trigger kind is then a caller-side change, not an edit here.
    #
    # Still fails closed: a trigger that does not carry the field is a NON-match with a named
    # reason, never a silent pass. `env` keeps its own branch because it is the one kind whose
    # value lives in the process environment rather than in the trigger, and whose `name` is the
    # variable rather than the expected value.
    if "kind" in matcher:
        kind = str(matcher.get("kind") or "").lower()
        if not kind:
            return False, ["empty_matcher_kind"]
        if kind == "env":
            name, want = str(matcher.get("name") or ""), str(matcher.get("equals"))
            actual = os.environ.get(name)
            return (actual == want), ([] if actual == want else [f"env_mismatch:{name}"])
        expected = matcher.get("equals", matcher.get("name"))
        if expected is None:
            return False, [f"matcher_kind_missing_expected_value:{kind}"]
        actual = trigger.get(kind) if kind not in trigger_values else trigger_values[kind]
        if actual in (None, ""):
            # The orchestrator did not supply this context, so we cannot claim a match.
            return False, [f"{kind}_not_in_trigger"]
        return (str(actual) == str(expected)), (
            [] if str(actual) == str(expected) else [f"{kind}_mismatch"]
        )

    # Shape C (legacy): bare {key: value} over the recognised trigger fields.
    for key, expected in matcher.items():
        if key not in trigger_values:
            return False, [f"unknown_matcher_key:{key}"]
        values = expected if isinstance(expected, list) else [expected]
        if trigger_values[key] not in {str(value) for value in values}:
            reasons.append(f"{key}_mismatch")
    return not reasons, reasons


def capability_expired(cap: Mapping[str, Any], now: int | None = None) -> bool:
    """Whether a row's ledger ``expiry`` has been reached at ``now`` (read-only).

    Uses the same boundary as ``_expire_in_place`` (``now >= expiry``) but never
    mutates the row, so raw ``load(create=False)`` readers can refuse expired
    rows before any sweep retires them. A present but unparseable ``expiry``
    fails closed (treated as expired); only a missing expiry is not expired.
    """
    expiry = cap.get("expiry")
    if expiry is None:
        return False
    current = int(time.time()) if now is None else int(now)
    try:
        return current >= int(expiry)
    except (TypeError, ValueError, OverflowError):
        return True


def capability_routing_decision(
    trigger: dict[str, Any],
    *,
    capabilities_by_id: dict[str, dict[str, Any]],
    seed: int,
    now: int | None = None,
) -> dict[str, Any]:
    """Select active versions deterministically, independent of execution profile."""
    eligible, rejected = [], {}
    for capability_id, cap in sorted(capabilities_by_id.items()):
        matched, reasons = _matches_trigger(cap, trigger)
        if not matched:
            rejected[capability_id] = reasons
            continue
        if cap.get("rollback_pending"):
            rejected[capability_id] = ["rollback_pending"]
            continue
        if capability_expired(cap, now):
            rejected[capability_id] = ["expired"]
            continue
        if cap.get("status") != "active":
            rejected[capability_id] = [f"status:{cap.get('status')}"]
            continue
        if not all(
            cap.get(field)
            for field in ("capability_version_id", "artifact_hash", "lifecycle_policy_hash")
        ):
            rejected[capability_id] = ["immutable_lineage_missing"]
            continue
        eligible.append(cap)
    eligible.sort(
        key=lambda cap: (
            -float((cap.get("routing_prior") or {}).get("posterior") or 0.0),
            cap["capability_id"],
            cap["capability_version_id"],
        )
    )
    selected = eligible[0] if eligible else None
    body = {
        "policy_version": CAPABILITY_POLICY_VERSION,
        "seed": int(seed),
        "eligible_capability_ids": [cap["capability_id"] for cap in eligible],
        "eligible_capability_version_ids": [cap["capability_version_id"] for cap in eligible],
        "rejection_reasons": rejected,
        "selected_capability_id": selected["capability_id"] if selected else None,
        "selected_capability_version_id": (selected["capability_version_id"] if selected else None),
        "propensity": 1.0 if selected else 0.0,
        "fallback": None if selected else "baseline",
    }
    body["decision_id"] = (
        "capability-decision:"
        + _stable_hash("capability-routing-decision", {"trigger": trigger, **body}).split(":", 1)[
            1
        ][:24]
    )
    return body


def reconcile_causal_lifecycle(
    capability_id: str,
    *,
    path: Path = REG,
    timestamp: int | None = None,
) -> dict[str, Any]:
    """Reconcile readiness and priors from exact Brain joins, idempotently.

    A regression marks rollback pending and makes the version ineligible for
    routing; it does not pretend a target-specific rollback has executed.
    """
    now = _now() if timestamp is None else int(timestamp)
    with _locked(path):
        capabilities = _read_ledger_unlocked(path)["capabilities"]
        cap = capabilities.get(capability_id)
        if cap is None:
            raise ValueError(f"unknown capability: {capability_id}")
        version_id = str(cap.get("capability_version_id") or "")
        if not version_id or not cap.get("artifact_hash") or not cap.get("lifecycle_policy_hash"):
            raise ValueError(f"capability lacks immutable version lineage: {capability_id}")
        rows = feedback.capability_causal_evidence(capability_id, version_id)
        readiness = _causal_readiness(cap, rows, now)
        accepted = [row for row in rows if row["accepted_consumption"]]
        terminal = [row for row in accepted if row["terminal_outcome"]]
        successes = sum(1 for row in terminal if row.get("tally_class") == "success")
        failures = sum(1 for row in terminal if row.get("tally_class") == "failure")
        evidence_hash = _stable_hash(
            "capability-causal-evidence",
            [
                {
                    "edge_id": row["edge_id"],
                    "subject_id": row["subject_id"],
                    "target_run_id": row["target_run_id"],
                    "accepted_consumption": row["accepted_consumption"],
                    "outcome_verdict": row["outcome_verdict"],
                    "durability": row["durability"],
                    "profile_attempt_ids": row["profile_attempt_ids"],
                }
                for row in rows
            ],
        )
        previous_hash = (cap.get("causal_evidence") or {}).get("evidence_hash")
        cap["causal_evidence"] = {
            "evidence_hash": evidence_hash,
            "row_count": len(rows),
            "readiness": readiness,
            "reconciled_at": now,
        }
        tallied = successes + failures
        cap["routing_prior"] = {
            "alpha": 1.0 + successes,
            "beta": 1.0 + failures,
            "observations": tallied,
            "posterior": (1.0 + successes) / (2.0 + tallied),
            "evidence_hash": evidence_hash,
        }
        if rows:
            cap["last_match"] = max(int(row["observed_ts"] or 0) for row in rows)
        if accepted:
            cap["last_invocation"] = max(int(row["observed_ts"] or 0) for row in accepted)
            cap.setdefault("activation_evidence", {})["consumer_probe"] = {
                "passed": True,
                "checked_at": now,
                "ref": accepted[-1]["target_event_id"],
            }
            cap.setdefault("activation_evidence", {})["producer_probe"] = {
                "passed": True,
                "checked_at": now,
                "ref": accepted[-1]["source_event_id"],
            }
        durable = [row for row in terminal if row["durable_success"]]
        if durable:
            cap["last_success"] = max(int(row["observed_ts"] or 0) for row in durable)
            cap.setdefault("activation_evidence", {})["outcome_probe"] = {
                "passed": True,
                "checked_at": now,
                "ref": durable[-1]["target_run_id"],
            }
        cap["outcome_links"] = sorted({row["target_run_id"] for row in terminal})
        # Only an attributable failure holds a capability back: never a learning-excluded row,
        # and never a role run holding a copy of its acting run's outcome.
        regressions = [
            row for row in terminal if row["regression"] and row.get("tally_class") == "failure"
        ]
        if regressions:
            cap["rollback_pending"] = {
                "reason": "joined capability outcome regressed",
                "evidence_ref": regressions[-1]["edge_id"],
                "detected_at": now,
                "predecessor": cap.get("predecessor"),
            }
        elif (cap.get("rollback_pending") or {}).get(
            "reason"
        ) == "joined capability outcome regressed":
            # The same review that SETS this flag clears it when its own evidence class
            # drains. Without this branch it is a one-way latch: the only other clear path
            # (execute_capability_rollback) requires a routable predecessor, and the flag
            # rejects the capability from routing decisions and derates it in the advisor
            # while it stands — measured on role-triage, whose pending was set by 96
            # unmerged-churn rows later reclassified as churn_unattributed. Cleared WITH a
            # named event, never silently, and only for the reason THIS function writes —
            # a pending recorded by other machinery is not ours to drain.
            cap["rollback_pending"] = None
            cap.setdefault("event_history", []).append(
                {
                    "timestamp": now,
                    "type": "rollback_pending_cleared",
                    "reason": (
                        "regression evidence drained under attributable-failure " "reclassification"
                    ),
                    "evidence_hash": evidence_hash,
                }
            )
        if cap.get("predecessor"):
            cap.setdefault("activation_evidence", {})["rollback_probe"] = {
                "passed": True,
                "checked_at": now,
                "ref": cap["predecessor"],
            }
        if not regressions:
            if cap.get("status") == "wired" and terminal:
                _transition_in_place(
                    cap,
                    "shadow",
                    reason="version-exact producer/consumer edge observed",
                    timestamp=now,
                    evidence_ref=evidence_hash,
                )
            if cap.get("status") == "shadow" and terminal:
                _transition_in_place(
                    cap,
                    "exercised",
                    reason="joined consumed outcome observed",
                    timestamp=now,
                    evidence_ref=evidence_hash,
                )
            if cap.get("status") == "canary" and readiness["ready"]:
                _transition_in_place(
                    cap,
                    "active",
                    reason="causal promotion thresholds satisfied",
                    timestamp=now,
                    evidence_ref=evidence_hash,
                )
                cap["next_transition"] = None
        if previous_hash != evidence_hash:
            cap.setdefault("event_history", []).append(
                {
                    "timestamp": now,
                    "type": "causal_reconcile",
                    "evidence_hash": evidence_hash,
                    "observations": successes + failures,
                    "successes": successes,
                    "failures": failures,
                    # What the tally deliberately did NOT count, so a drained or churn-heavy
                    # window is legible in the event log rather than silently absorbed.
                    "churn_unattributed": readiness.get("churn_unattributed", 0),
                    "advisory_self_edges": readiness.get("advisory_self_edges", 0),
                    "learning_excluded": readiness.get("learning_excluded", 0),
                    "role_association_edges": readiness.get("role_association_edges", 0),
                    "status": cap.get("status"),
                }
            )
        validate_capability(cap, now=now)
        _write_ledger_unlocked(path, capabilities)
        return {
            "capability_id": capability_id,
            "capability_version_id": version_id,
            "status": cap["status"],
            "readiness": readiness,
            "routing_prior": cap["routing_prior"],
            "rollback_pending": cap.get("rollback_pending"),
            "changed": previous_hash != evidence_hash,
        }


@contextmanager
def _locked(path: Path, *, shared: bool = False) -> Iterator[None]:
    """Hold the ledger's lock: EXCLUSIVE for anything that writes, SHARED for a pure read.

    Writers read, modify and replace the file under the exclusive lock, so no two writers interleave
    and no reader sees the ledger while a write is in progress. A reader that writes nothing takes
    the SHARED lock: it still waits for a writer to finish, and a writer waits for it, but readers no
    longer wait for one another. Until 2026-10-02 every read took the exclusive lock, so each
    reader on the machine queued behind every other reader as well as behind the tick.

    Exclusive is the DEFAULT on purpose: a call site that forgets the flag gets the old, safe
    behaviour. Only a block that never writes may pass `shared=True`, and
    `tests/test_ledger_shared_read_lock.py` fails any block that writes the ledger under it.

    A writer waits until no reader holds the lock, and flock queues nobody fairly: a reader that
    arrives while a writer waits can still get in, so a writer is delayed for as long as reads
    overlap with no gap between them. Gaps come fast because each shared holder keeps the lock for
    one `read_bytes()` (a few ms) and calls nothing inside it, so it can never nest a second lock.
    Measured 2026-10-02 against eight processes reading the 18 MB ledger back to back, a writer
    waited 0.006 ms at the median and 17 ms at worst over 40 tries.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with lock_path.open("a+") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _read_ledger_unlocked(path: Path) -> dict[str, Any]:
    return _checked_ledger(json.loads(path.read_text()))


# A LEDGER NESTED INSIDE A SECOND LEDGER (2026-12-12). Between 00:03:46Z and 00:08:06Z something
# passed a whole payload where its rows belong, and the live file became
# {capabilities: {capabilities: {57 rows}, schema_version, updated_at}, ...}. Every reader then saw
# three "rows" named capabilities / schema_version / updated_at: the value-chain report failed, the
# switch review raised every OFF switch, and every lane hook counted 0 assignments where there were
# 51, which reads as "no data" rather than "cannot read". The writer was not found. So both ends
# now hold: the writer refuses such a payload, and a reader unwraps one with a warning naming it
# (motion, not silence), after which the next write stores it flat again.
_PAYLOAD_KEYS = frozenset({"schema_version", "updated_at", "capabilities"})


def _is_wrapped_payload(rows: Any) -> bool:
    """True when `rows` is a whole ledger payload rather than a mapping of capability rows."""
    return (
        isinstance(rows, dict)
        and set(rows) <= _PAYLOAD_KEYS
        and isinstance(rows.get("capabilities"), dict)
        and "schema_version" in rows
        and not isinstance(rows["schema_version"], dict)
    )


def _checked_ledger(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"capability ledger is not a JSON object: {type(payload).__name__}")
    if payload.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"unsupported capability ledger schema: {payload.get('schema_version')}")
    if not isinstance(payload.get("capabilities"), dict):
        raise ValueError("capability ledger missing capabilities object")
    depth = 0
    while _is_wrapped_payload(payload["capabilities"]):
        depth += 1
        payload = {**payload, "capabilities": payload["capabilities"]["capabilities"]}
    if depth:
        logging.getLogger(__name__).warning(
            "capability ledger is wrapped %d level(s) deep (a whole payload saved as its rows); "
            "reading the %d inner rows; the next write stores them flat",
            depth,
            len(payload["capabilities"]),
        )
    return payload


# A READ CACHE FOR `load`, KEYED BY CONTENT. Measured 2026-10-02 inside one verify run: the
# admission gate loaded the ledger 307 times and the advisor selftest 578 times, and every load
# parsed the same 18 MB file and then copied the result through a second JSON round trip. That is
# about 0.2 s a load, and the file did not change once. This cache keeps, per path, the bytes it
# last parsed and a marshal image of the result.
#
# A HIT IS EQUAL BYTES, never an equal mtime, size or inode. All three can repeat across an atomic
# replace: Linux reuses a freed inode, a coarse filesystem clock gives two rewrites the same mtime,
# and a rewrite that changes one timestamp digit keeps the size. Equal bytes parse to an equal
# value by construction, so the cache cannot serve a stale ledger. Reading the bytes costs ~2 ms.
#
# EVERY CALLER STILL GETS ITS OWN COPY, so a caller that mutates its result reaches neither the
# cache nor any other caller. marshal stores exactly the JSON value types and is the fastest
# stdlib copy: 11 ms to store and 29 ms to copy out an 18 MB ledger, against 77 ms to parse it and
# 128 ms for the round trip `load` used to make. The schema check runs on every return.
_READ_CACHE: OrderedDict[str, tuple[bytes, bytes]] = OrderedDict()
_READ_CACHE_PATHS = 4


def _parse_ledger_cached(path: Path, raw: bytes) -> dict[str, Any]:
    """`raw` (the bytes just read from `path`) as a fresh, private ledger payload."""
    key = os.path.abspath(path)
    hit = _READ_CACHE.get(key)
    if hit is not None and hit[0] == raw:
        _READ_CACHE.move_to_end(key)
        return _checked_ledger(marshal.loads(hit[1]))
    payload = _checked_ledger(json.loads(raw))
    _READ_CACHE[key] = (raw, marshal.dumps(payload))
    _READ_CACHE.move_to_end(key)
    while len(_READ_CACHE) > _READ_CACHE_PATHS:
        _READ_CACHE.popitem(last=False)
    return payload


def _write_ledger_unlocked(path: Path, capabilities: dict[str, dict[str, Any]]) -> None:
    if _is_wrapped_payload(capabilities):
        raise ValueError(
            "refusing to write a whole capability ledger payload as its rows: pass "
            "payload['capabilities'] (see _is_wrapped_payload; the 2026-12-12 double wrap)"
        )
    payload = {
        "schema_version": SCHEMA_VERSION,
        "updated_at": _now(),
        "capabilities": capabilities,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    finally:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _feature_snapshot(path: Path) -> tuple[dict, dict]:
    value = feature_registry.load(path, create=False)
    # Hash the parsed snapshot actually consumed; do not reread a possibly newer file.
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return value, {
        "source_path": str(path),
        "source_json_digest": hashlib.sha256(encoded).hexdigest(),
        "source_kind": "registry_or_builtin_defaults",
    }


def migrate_features_to_capabilities(
    features_path: Path = FEATURES_REG,
    caps_path: Path = REG,
    *,
    now: int | None = None,
) -> dict[str, Any]:
    """Conservatively migrate feature names without inferring activation."""
    ts = _now() if now is None else now
    features, source_evidence = _feature_snapshot(features_path)
    capabilities: dict[str, dict[str, Any]] = {}
    for name, feature in features.items():
        cap = _blank_capability(name)
        cap["status"] = "generated" if feature.get("maturity") == "hardened" else "observed"
        cap["entrypoint"] = feature.get("module")
        cap["event_history"].append(
            {
                "timestamp": ts,
                "type": "migrated",
                "source": "experiments/features.json",
                **source_evidence,
                "legacy_maturity": feature.get("maturity"),
                "activation_inferred": False,
            }
        )
        capabilities[name] = cap

    expiry = ts + GATED_TTL_DAYS * 86400
    for name, gate in KNOWN_GATES.items():
        cap = capabilities.setdefault(name, _blank_capability(name))
        cap.update(gate)
        cap["expiry"] = expiry
        cap["next_transition"] = "retired"
        cap["activation_deadline"] = expiry
        cap["kill_switch"] = "restore documented default-off gate"
        cap["rollback"] = {"transition": "retired", "reason": "gate evidence expired or regressed"}
        cap["event_history"].append(
            {
                "timestamp": ts,
                "type": "gate_registered",
                "source": "2026-07-08 dormancy inventory",
                "activation_inferred": False,
            }
        )

    with _locked(caps_path):
        if caps_path.exists():
            raise FileExistsError(f"refusing to overwrite existing capability ledger: {caps_path}")
        _write_ledger_unlocked(caps_path, capabilities)
    return {
        "schema_version": SCHEMA_VERSION,
        "updated_at": ts,
        "capabilities": capabilities,
    }


# What the expiry timeout writes on the transition it makes. `expiry_retirement` reads it back to tell
# a TIMEOUT from a decision, which is the line `renew` may cross and must never cross the other way.
# The STRUCTURED `cause` is the discriminator: the reason is prose, and `transition` accepts any prose,
# so a deliberate retirement worded like the timeout must not read as one. The reason stays the same
# words for the events the timeout wrote before it carried a `cause`.
EXPIRY_RETIREMENT_REASON = "expiry reached; safe default"
EXPIRY_CAUSE = "expiry"
RENEWAL_EVENT = "renewed"


def invoked_after_retirement(cap: dict[str, Any]) -> dict[str, Any] | None:
    """Evidence of invocations after the latest retirement, read without changing the row.

    History order establishes lifecycle order (including events in the same second). A renewal
    or transition back to a live state cancels an earlier retirement. Backdated invocations,
    fixture invocations and completion events never establish post-retirement execution.
    """
    if cap.get("status") != "retired":
        return None
    # Only an ABSENT key means "no history". A stored non-list (null, 0, "", {}) is corrupt, and
    # coercing it to [] would report a measured zero; raising lets both readers say unmeasured.
    history = cap.get("event_history", [])
    if not isinstance(history, list):
        raise ValueError(
            f"retired capability event_history must be a list, got {type(history).__name__}"
        )
    for index in range(len(history) - 1, -1, -1):
        event = history[index]
        if event.get("type") == RENEWAL_EVENT:
            return None
        if event.get("type") != "transition":
            continue
        target = event.get("to")
        if target in CANONICAL_STATES and target not in NOT_LIVE_STATES:
            return None
        if target != "retired":
            continue
        retired_at = int(event["timestamp"])
        invocations = [
            later
            for later in history[index + 1 :]
            if later.get("type") == "invocation"
            and int(later["timestamp"]) >= retired_at
            and (later.get("metadata") or {}).get("source") != "fixture"
        ]
        if invocations:
            return {
                "retirement": event,
                "invocations": invocations,
                "kill_switch": cap.get("kill_switch"),
            }
        return None
    return None


def _expire_in_place(capabilities: dict[str, dict[str, Any]], now: int) -> list[str]:
    retired: list[str] = []
    for name, cap in capabilities.items():
        expiry = cap.get("expiry")
        if cap.get("status") not in NOT_LIVE_STATES and expiry is not None and now >= int(expiry):
            event = {
                "timestamp": now,
                "type": "transition",
                "from": cap["status"],
                "to": "retired",
                "reason": EXPIRY_RETIREMENT_REASON,
                "cause": EXPIRY_CAUSE,
            }
            # The timeout clears `next_transition`; the event keeps what it cleared, so a renewal
            # can put back exactly what the timeout removed instead of guessing.
            if cap.get("next_transition"):
                event["next_transition_was"] = cap["next_transition"]
            # THE STOP RULE SAYS WHAT IT STOPPED. A hold that waited for a completion condition and
            # reached its date instead records that the condition never arrived, so the timeout is
            # never a silent verdict (see RENEWAL CONDITIONS below).
            held = pending_condition(cap)
            if held is not None and held["decision"] is None and held["passed"] is None:
                event["condition_never_arrived"] = {
                    "probe": held["condition"].get("probe"),
                    "measure": held["condition"].get("measure"),
                    "held_since": held["held_since"],
                }
            cap["status"] = "retired"
            cap["next_transition"] = None
            cap.setdefault("event_history", []).append(event)
            retired.append(name)
    return retired


# ---------------------------------------------------------------------------
# RENEWAL: the expiry's drain, and never an automatic one.
#
# Every row carrying an `expiry` is retired by the timeout above when it passes, and until this
# existed nothing could move an expiry once registration had set it. So the expiry had exactly one
# possible outcome, and it arrived by timeout: `transition(id, "observed")` out of `retired` was
# re-retired by the next load because the expiry was still in the past, and a gate row could not even
# get that far, because the timeout clears `next_transition` and a live gated row must carry one. The
# only way back was hand-editing the ledger JSON. ADDING_CAPABILITIES.md says a bounded window ends by
# DECISION, not by timeout, and that "hold" is a decision when it is written down; this is how "hold"
# gets written down. KNOWN_GATES rows seeded by one bootstrap share one timeout, so they reach it on
# the same day, and until now with no way to say that any of them should stay.
#
# A renewal is a recorded decision: it refuses without a reason AND an evidence ref, and it writes a
# `renewed` event carrying both, the expiry it replaced, and the row's own activity at the time, so a
# later reader can judge what the hold was based on. It extends to `now + GATED_TTL_DAYS`, never
# `old + GATED_TTL_DAYS`, so renewals cannot stack: no row may stand more than one TTL past the last
# time someone looked at it with evidence in hand. Nothing calls it on a schedule; switch_review's
# weekly sweep only names the rows it could hold, with the command.
#
# Latched-gate answers. (1) What decrements the gate (a row's approaching or passed expiry)? `renew`,
# a named call that moves the expiry. (2) Can it run while the gate is CLOSED? Yes: a row RETIRED by
# its expiry is renewed back to the status the timeout interrupted. That is the case the drain exists
# for, since a renewal path that only worked before expiry would close for good the first time
# nobody looked in time. (3) One population both ways: `renewal_blocker` is the single predicate
# `renew` enforces and the switch-review notice counts, and `expiry_retirement` the single test for
# "retired by a timeout" that both read. (4) Drained, the notice prints the next expiry beyond its
# window, or that no live row carries an expiry, distinctly from a ledger it could not read.
# ---------------------------------------------------------------------------

# What `renew_command` prints in place of the two values only the renewer can supply. `renew`
# refuses them verbatim: a notice's command pasted unedited must not become an evidence-free renewal.
RENEW_REASON_PLACEHOLDER = "<why it still earns its place>"
RENEW_EVIDENCE_PLACEHOLDER = "<PR, run id, report or ledger event that shows it>"


def utc_date(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(int(ts)))


# A test the owner gave a stop date of its own (2026-12-23). Every hold used to end GATED_TTL_DAYS after
# its renewal, so a test decided to run to 2027-06-30 would have been retired by its row's timeout in
# March, unread. A condition may now name its `stop`, and the hold runs exactly to the end of that day.
# Bounded, so a hold can never become an open-ended one.
MAX_HOLD_DAYS = 220


def condition_stop(condition: Mapping[str, Any] | None) -> int | None:
    """The end of the UTC day a condition names as its `stop`, or None when it names none."""
    if not condition or not condition.get("stop"):
        return None
    try:
        day = datetime.strptime(str(condition["stop"]), "%Y-%m-%d").replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise ValueError(
            f"a condition's stop is a YYYY-MM-DD date, got {condition['stop']!r}"
        ) from exc
    return int(day.timestamp()) + 86400


def _is_expiry_timeout(event: dict[str, Any]) -> bool:
    if event.get("to") != "retired":
        return False
    if "cause" in event:
        return event["cause"] == EXPIRY_CAUSE
    # Written before the timeout carried a `cause`, which is every expiry retirement the running
    # mirror makes until it is synced. Those events are told apart by their SHAPE as well as their
    # words: the timeout never wrote `evidence_refs`, and every decision path (`transition`,
    # `_transition_in_place`) always writes that key, so a decision worded like the timeout is still
    # a decision.
    return event.get("reason") == EXPIRY_RETIREMENT_REASON and "evidence_refs" not in event


def expiry_retirement(cap: dict[str, Any]) -> dict[str, Any] | None:
    """The event that retired this row, when and only when the retirement was its expiry TIMEOUT.

    The ledger records a timeout and a decision the same way, as a `transition` to `retired`, and
    `_is_expiry_timeout` tells them apart. The row's LATEST transition is the one that counts,
    because a timeout later confirmed by a deliberate retirement is a decision now.
    """
    if cap.get("status") != "retired":
        return None
    for event in reversed(cap.get("event_history") or []):
        if event.get("type") != "transition":
            continue
        return event if _is_expiry_timeout(event) else None
    return None


def artifact_lifecycle(cap: dict[str, Any]) -> str | None:
    """What owns this row's expiry when the LEDGER does not, or None when the ledger does.

    A compiled or generated artifact (a workflow plan, skill package, generated role, playbook)
    carries its own `lifecycle.expires_at`, and the ledger row's `expiry` is a copy of it. The
    artifact enforces that date itself at run time (`roles.run_generated_shadow_role`,
    `capability_compiler.record_playbook_invocation`), so a ledger renewal would revive a row whose
    target stays expired. Each such registration names its artifact in `activation_evidence`, the
    one place a row records anything beside the four activation probes. So any non-probe key there
    identifies an artifact, and a compiler added later is covered without being listed here. A
    compiled `target_kind` is the second mark, because a `gate` target records no artifact key.
    """
    if cap.get("target_kind") in COMPILE_TARGET_KINDS:
        return f"compiled {cap['target_kind']} target"
    keys = sorted(key for key in cap.get("activation_evidence") or {} if key not in ACTIVE_PROBES)
    return f"artifact {', '.join(keys)}" if keys else None


FIX_REF_PATTERN = re.compile(
    r"(?:[\w.-]+/[\w.-]+#\d+|https://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/\d+)"
)


def names_a_fix(refs: list[str] | None) -> bool:
    """A dated fix ref is an issue or PR (`owner/repo#N` or its GitHub URL), not a run id or prose."""
    return any(FIX_REF_PATTERN.search(str(ref or "")) for ref in refs or [])


def _covers_renewal_window(expiry: int | None, *, now: int) -> bool:
    return expiry is not None and int(expiry) >= now + GATED_TTL_DAYS * 86400


def renewal_blocker(
    cap: dict[str, Any],
    *,
    now: int,
    acting: int | None = None,
    evidence_refs: list[str] | None = None,
    stop: int | None = None,
) -> str | None:
    """Why `renew` would refuse this row, or None when it would renew it. `stop` is the hold's own stop
    date (`condition_stop`): with one, a row that carries no expiry can be given that one.

    `acting` is the value-chain monitor's `acted_on` for this row over its rolling window (None
    when unmeasured, which never blocks). ACTING IS THE RENEWAL CURRENCY (owner decision
    2026-10-17, M1 restated): a row that is invoked but has not acted in the trailing window
    renews only with a dated fix ref for the first break the weekly row names; otherwise the
    expiry retires it, the zero-attention default. Measured when decided: 9 of 48 rows acting in
    the rolling window, 16 of 21 expiries on 2027-01-02, and no renewal had ever consulted acting.
    """
    expiry = cap.get("expiry")
    if stop is not None and not now < stop <= now + MAX_HOLD_DAYS * 86400:
        return (
            f"its stop {utc_date(stop - 1)} is not within the next {MAX_HOLD_DAYS} days, the longest "
            "a hold may run"
        )
    if expiry is None and stop is None:
        return "it carries no expiry, so no timeout will retire it and there is nothing to renew"
    owner = artifact_lifecycle(cap)
    if owner:
        return (
            f"its expiry copies its {owner}'s own lifecycle, which the target enforces at run "
            "time; renewing the ledger row would leave the target expired, so compile and "
            "register a new version instead"
        )
    status = cap.get("status")
    if status == "superseded":
        return "it is superseded, which is terminal"
    if cap.get("successor"):
        return f"its successor {cap['successor']} carries its lineage now; renew that row instead"
    if status == "retired" and expiry_retirement(cap) is None:
        return (
            "it was retired by a decision, not by its expiry. A renewal undoes a timeout and never "
            "a decision; `transition` is the way back from one"
        )
    if stop is None and expiry is not None and _covers_renewal_window(expiry, now=now):
        return (
            f"it already runs to {utc_date(int(expiry))}, at or past a fresh "
            f"{GATED_TTL_DAYS}-day window, so a renewal would not extend it"
        )
    if acting == 0 and cap.get("last_invocation") and not names_a_fix(evidence_refs):
        return (
            "it is invoked but nothing acted on its output in the trailing window (value-chain "
            "monitor acted_on 0): a renewal needs a dated fix ref (owner/repo#N or a GitHub "
            "issue/PR URL) for the first break the weekly row names, or the expiry retires it"
        )
    return None


def acting_in_trailing_window(capability_id: str, *, now: int | None = None) -> int | None:
    """The monitor's rolling `acted_on` for one row; None when the Brain cannot be read."""
    try:
        import value_chain_monitor as monitor

        index, _reason = monitor.acted_on_index(
            feedback.DB_PATH, _now() if now is None else int(now), [capability_id]
        )
    except Exception:  # noqa: BLE001 — unmeasured is a word, never a zero
        return None
    if index is None:
        return None
    val = index.get(capability_id, 0)
    return None if val is None else int(val)


def renew_command(capability_id: str) -> str:
    """The command that renews one row, resolving this tree's own module path."""
    return " ".join(
        [
            "python3",
            shlex.quote(str(ORCH / "capabilities.py")),
            "renew",
            "--name",
            shlex.quote(capability_id),
            "--reason",
            shlex.quote(RENEW_REASON_PLACEHOLDER),
            "--evidence-ref",
            shlex.quote(RENEW_EVIDENCE_PLACEHOLDER),
            "--condition",
            shlex.quote(RENEW_CONDITION_PLACEHOLDER),
        ]
    )


# ---------------------------------------------------------------------------
# RENEWAL CONDITIONS: a hold ends when its measure completes; its date is only the stop rule.
#
# The owner's standing rule (2026-11-03, restated 2026-12-06 about #575's "1-2-2027" date): a next
# step is triggered by a criterion, and a date appears only as the stop rule that reports "the
# condition never arrived". `renew` broke it. Every hold ran `now + GATED_TTL_DAYS` and recorded
# nothing about what it waited for, so the 13 KNOWN_GATES rows renewed on 2026-10-04 all waited for
# 2027-01-02, including rows whose measure completed in October and November.
#
# A renewal now names its COMPLETION CONDITION: a probe registered in `renewal_conditions.PROBES`
# (the named query), the measure it decides, where the measure was decided, and what a failing
# settlement does (`on_fail`: retire, the pre-committed verdict, or report). The expiry stays as
# the stop rule. `renewal_conditions.settle` is the periodic reader: it runs each pending row's
# probe and acts at the first read where the condition completes, whatever the date. A pass keeps
# the row through `renew` (a fresh window from now, under every rule `renewal_blocker` enforces).
# An early pass stays pending while the existing hold covers that entire window: its first reading is
# saved as one `condition_passed` event bound to the hold, and no later reading retracts it. A
# failing settlement with `on_fail: retire` retires it as a DECISION with `cause: "condition"`; a
# decision recorded after the hold settles it as `decided`. Every settlement is one
# `condition_settled` event, so nothing is settled twice.
#
# Latched-gate answers. (1) What decrements the held count? `settle_condition`, called by the
# reader. (2) Can it run while the gate is closed? Yes: probes read the row's own evidence sources,
# never its status, and a row its stop rule retired keeps its condition pending, so a pass still
# revives it through `renew`. (3) One population: `pending_condition` is the single predicate the
# reader counts and acts on. (4) Drained, the reader prints `completed but still held 0`; an
# unreadable ledger prints NOT MEASURED, and a probe that cannot read its source says `unmeasured`.
# ---------------------------------------------------------------------------

RENEW_CONDITION_PLACEHOLDER = "<the probe and threshold that settles it>"
CONDITION_ATTACHED_EVENT = "condition_attached"
CONDITION_PASSED_EVENT = "condition_passed"
CONDITION_SETTLED_EVENT = "condition_settled"
CONDITION_CAUSE = "condition"
CONDITION_VERDICTS = ("pass", "fail", "decided")
CONDITION_ON_FAIL = ("retire", "report")


def validate_condition(condition: Any, *, require_probe: bool = True) -> dict[str, Any]:
    """A completion condition in its stored shape, or ValueError naming what is missing.

    `probe` names a registered probe (`renewal_conditions.PROBES`), `measure` is the decided measure
    in words, `source` is where it was decided. `params` are the probe's thresholds, `on_fail` what a
    failing settlement does, `depends_on` a row whose decision can make the condition unreachable.
    """
    if not isinstance(condition, Mapping) or condition == RENEW_CONDITION_PLACEHOLDER:
        raise ValueError(
            "a renewal needs a completion condition (a registered probe, the measure it decides, "
            "and its source): a date alone is only a stop rule"
        )
    probe = condition.get("probe")
    measure = str(condition.get("measure") or "").strip()
    source = str(condition.get("source") or "").strip()
    if not measure or measure == RENEW_CONDITION_PLACEHOLDER:
        raise ValueError("a completion condition needs the measure it decides, in words")
    if not source:
        raise ValueError("a completion condition needs the source where its measure was decided")
    on_fail = condition.get("on_fail", "report")
    if on_fail not in CONDITION_ON_FAIL:
        raise ValueError(f"on_fail must be one of {CONDITION_ON_FAIL}, got {on_fail!r}")
    params = condition.get("params") or {}
    if not isinstance(params, Mapping):
        raise ValueError("a completion condition's params must be an object")
    if require_probe or probe is not None:
        import renewal_conditions

        if not isinstance(probe, str) or probe not in renewal_conditions.PROBES:
            raise ValueError(
                f"unknown completion probe {probe!r}; registered: "
                f"{', '.join(sorted(renewal_conditions.PROBES))}"
            )
    out: dict[str, Any] = {
        "probe": probe,
        "measure": measure,
        "source": source,
        "on_fail": on_fail,
        "params": dict(params),
    }
    if condition_stop(condition) is not None:
        out["stop"] = str(condition["stop"])
    if condition.get("depends_on"):
        out["depends_on"] = str(condition["depends_on"])
    return out


def _renewal_event_id(index: int, event: Mapping[str, Any]) -> str:
    """Stable identity of one `renewed` event in `event_history`, for exact-hold binding."""
    return _stable_hash("renewal-event", {"index": index, "event": event})


def _latest_renewal(cap: Mapping[str, Any]) -> tuple[int, dict[str, Any], str] | None:
    """The newest `renewed` event in `event_history` as `(index, event, renewal_id)`, or None."""
    history = cap.get("event_history") or []
    for index in range(len(history) - 1, -1, -1):
        event = history[index]
        if event.get("type") == RENEWAL_EVENT:
            return index, event, _renewal_event_id(index, event)
    return None


def pending_condition(cap: dict[str, Any]) -> dict[str, Any] | None:
    """The completion condition the row's current hold waits for, or None.

    THE ONE PREDICATE the reader counts and acts on. The hold is the newest `renewed` event; its
    condition is the one it carries, or the one a later `condition_attached` event gave it (holds made
    before renewals carried one). A later renewal with no condition replaced the hold, and a
    `condition_settled` event closed it: both mean None. A retirement by DECISION after the renewal is
    returned as `decision`, which the reader settles as `decided`. A retirement by the expiry timeout
    is not a decision, so the condition stays pending. `held_since` is the renewal's time: evidence
    from that moment on counts toward the condition, whenever the condition was attached. `passed` is
    the `condition_passed` event saved for this hold while its renewal waits, or None.
    """
    decision: dict[str, Any] | None = None
    attached: dict[str, Any] | None = None
    revived = False
    # A settlement closes the hold it NAMES. A passing settlement renews the row, and its `renewed`
    # event is written BEFORE the `condition_settled` that closes the previous hold, so read newest
    # first a bare "settled -> None" also closed the new hold, and nothing could ever attach a
    # condition to it (2026-12-12: runtime-ac-checks' hold renewed on a miscount could not be
    # reopened). A settlement without a renewal_id (none is written so) still closes any hold.
    settled_ids: set[str] = set()
    passed: dict[str, dict[str, Any]] = {}
    history = cap.get("event_history") or []
    for index in range(len(history) - 1, -1, -1):
        event = history[index]
        kind = event.get("type")
        if kind == CONDITION_SETTLED_EVENT:
            if not event.get("renewal_id"):
                return None
            settled_ids.add(str(event["renewal_id"]))
            continue
        if kind == CONDITION_PASSED_EVENT:
            passed[str(event.get("renewal_id"))] = event
            continue
        if kind == CONDITION_ATTACHED_EVENT:
            if attached is None and not (
                event.get("renewal_id") and str(event["renewal_id"]) in settled_ids
            ):
                attached = event
            continue
        if kind == "transition" and decision is None and not revived:
            if event.get("to") not in NOT_LIVE_STATES:
                revived = True  # a later revival undoes any older retirement
            elif not _is_expiry_timeout(event):
                decision = event
            continue
        if kind == RENEWAL_EVENT:
            renewal_id = _renewal_event_id(index, event)
            if renewal_id in settled_ids:
                return None
            if attached is not None and attached.get("renewal_id") not in (None, renewal_id):
                attached = None  # attached to another hold, which this renewal replaced
            condition = event.get("condition") or (attached or {}).get("condition")
            if not isinstance(condition, Mapping):
                return None
            return {
                "condition": dict(condition),
                "held_since": int(event["timestamp"]),
                "stop_rule": event.get("expiry"),
                "decision": decision,
                "renewal_id": renewal_id,
                "passed": passed.get(renewal_id),
            }
    return None


def _renew_in_place(
    cap: dict[str, Any],
    *,
    reason: str,
    refs: list[str],
    ts: int,
    acting: int | None,
    condition: dict[str, Any] | None,
) -> dict[str, Any]:
    """The renewal itself, on a row already read under the ledger lock. Caller validates and writes."""
    previous_expiry = None if cap.get("expiry") is None else int(cap["expiry"])
    stop = condition_stop(condition)
    expiry = ts + GATED_TTL_DAYS * 86400 if stop is None else stop
    event: dict[str, Any] = {
        "timestamp": ts,
        "type": RENEWAL_EVENT,
        "reason": reason,
        "evidence_refs": refs,
        "previous_expiry": previous_expiry,
        "expiry": expiry,
        "ttl_days": GATED_TTL_DAYS if stop is None else math.ceil((stop - ts) / 86400),
        # The row's own activity when the hold was decided, so the record shows what it rested
        # on without anyone having to reconstruct it from the history later.
        "observed": {
            "last_match": cap.get("last_match"),
            "last_invocation": cap.get("last_invocation"),
            "last_success": cap.get("last_success"),
            "outcome_links": len(cap.get("outcome_links") or []),
            "acting_trailing_window": acting,
        },
    }
    if condition is not None:
        # What the hold waits for. The expiry above is only its stop rule.
        event["condition"] = condition
        event["stop_rule"] = expiry
    # An activation deadline seeded WITH the expiry moves with it; one set on its own is a
    # separate commitment, and a renewal is not a decision about that.
    if previous_expiry is not None and cap.get("activation_deadline") == previous_expiry:
        event["previous_activation_deadline"] = cap["activation_deadline"]
        cap["activation_deadline"] = expiry
    cap["expiry"] = expiry
    retirement = expiry_retirement(cap)
    if retirement is not None:
        restored = retirement.get("from")
        if restored not in CANONICAL_STATES or restored in NOT_LIVE_STATES:
            restored = "observed"
        cap["status"] = restored
        # A row with an expiry retires at it unless renewed, so `retired` is a true next
        # transition whenever the timeout recorded nothing more specific.
        cap["next_transition"] = retirement.get("next_transition_was") or "retired"
        event["revived_from"] = "retired"
        cap.setdefault("event_history", []).append(
            {
                "timestamp": ts,
                "type": "transition",
                "from": "retired",
                "to": restored,
                "reason": f"renewed after its expiry retired it: {reason}",
                "evidence_refs": refs,
            }
        )
    cap.setdefault("event_history", []).append(event)
    return {
        "renewed": True,
        "status": cap["status"],
        "revived_from": event.get("revived_from"),
        "previous_expiry": previous_expiry,
        "expiry": expiry,
        "expires_on": utc_date(expiry),
        "evidence_refs": refs,
    }


def renew(
    capability_id: str,
    *,
    reason: str,
    evidence_refs: list[str] | None,
    path: Path = REG,
    timestamp: int | None = None,
    acting: int | None = None,
    condition: Mapping[str, Any] | None = None,
    from_outcomes: bool = False,
) -> dict[str, Any]:
    """Hold a row past its expiry for one more GATED_TTL_DAYS (or to the `stop` its condition names), as
    a recorded, evidenced decision.

    `condition` is the completion condition the hold waits for (`validate_condition`); the CLI
    requires one, so a hand renewal always names the criterion that ends it and the new expiry is
    only its stop rule. `auto_renew_on_outcomes` passes none: its criterion is the delivered outcome
    it renews on, read again at every expiry. With `from_outcomes`, defer to any unresolved
    decision hold under the same lock that writes the renewal.

    `acting` is the monitor's rolling `acted_on` for the row (the CLI reads it; None is
    unmeasured and never blocks): see `renewal_blocker`.

    Refuses, writing nothing, without a reason and at least one evidence ref, with a condition that
    does not validate, and for any row `renewal_blocker` names. A row retired BY ITS EXPIRY comes back
    to the status the timeout interrupted, with the `next_transition` the timeout cleared. That
    bypasses TRANSITIONS (`retired` may otherwise only become `observed`) on purpose: the timeout was
    not a lifecycle decision, so undoing it restores the state no decision changed, and only a
    timeout qualifies.
    """
    reason = str(reason or "").strip()
    refs = list(dict.fromkeys(str(ref or "").strip() for ref in evidence_refs or []))
    refs = [ref for ref in refs if ref]
    if not reason or reason == RENEW_REASON_PLACEHOLDER:
        raise ValueError("a renewal needs a reason: why the capability still earns its place")
    if not refs or RENEW_EVIDENCE_PLACEHOLDER in refs:
        raise ValueError(
            "a renewal needs at least one evidence ref (a PR, run id, report or ledger event): "
            "an extension without evidence is the automatic one the expiry exists to prevent"
        )
    stored = None if condition is None else validate_condition(condition)
    ts = _now() if timestamp is None else int(timestamp)
    with _locked(path):
        capabilities = _read_ledger_unlocked(path)["capabilities"]
        cap = capabilities.get(capability_id)
        if cap is None:
            raise ValueError(f"unknown capability: {capability_id}")
        if from_outcomes:
            from renewal_conditions import migration_due

            if pending_condition(cap) is not None or migration_due(capability_id, cap) is not None:
                raise ValueError(f"{capability_id}: deferred to unresolved renewal condition")
        blocker = renewal_blocker(
            cap, now=ts, acting=acting, evidence_refs=refs, stop=condition_stop(stored)
        )
        if blocker:
            raise ValueError(f"cannot renew {capability_id}: {blocker}")
        done = _renew_in_place(
            cap, reason=reason, refs=refs, ts=ts, acting=acting, condition=stored
        )
        validate_capability(cap, now=ts)
        _write_ledger_unlocked(path, capabilities)
        return {"capability_id": capability_id, **done}


def attach_condition(
    capability_id: str,
    condition: Mapping[str, Any],
    *,
    source: str,
    path: Path = REG,
    timestamp: int | None = None,
    expected_renewal_id: str | None = None,
) -> bool:
    """Give the row's CURRENT hold its completion condition, once. False when there is nothing to do.

    For holds made before renewals carried a condition (the 13 of 2026-10-04). It changes no
    status and no expiry: the expiry it finds becomes the hold's stop rule. It refuses a row whose
    hold already has a condition, has settled, or is not a renewal (there is nothing to attach to).
    When `expected_renewal_id` is given, attachment is bound to that exact `renewed` event under
    the ledger lock so a concurrent renewal replacement never inherits an older hold's condition.
    """
    stored = validate_condition(condition, require_probe=condition.get("probe") is not None)
    ts = _now() if timestamp is None else int(timestamp)
    with _locked(path):
        capabilities = _read_ledger_unlocked(path)["capabilities"]
        cap = capabilities.get(capability_id)
        if cap is None:
            raise ValueError(f"unknown capability: {capability_id}")
        history = cap.get("event_history") or []
        settled_ids: set[str] = set()
        for index in range(len(history) - 1, -1, -1):
            event = history[index]
            kind = event.get("type")
            if kind == CONDITION_ATTACHED_EVENT:
                return False
            if kind == CONDITION_SETTLED_EVENT:
                # A settlement closes only the hold it names (see `pending_condition`).
                if not event.get("renewal_id"):
                    return False
                settled_ids.add(str(event["renewal_id"]))
                continue
            if kind == RENEWAL_EVENT:
                if event.get("condition"):
                    return False
                renewal_id = _renewal_event_id(index, event)
                if renewal_id in settled_ids:
                    return False
                if expected_renewal_id is not None and renewal_id != expected_renewal_id:
                    return False
                stop_rule = event.get("expiry")
                break
        else:
            return False
        cap.setdefault("event_history", []).append(
            {
                "timestamp": ts,
                "type": CONDITION_ATTACHED_EVENT,
                "condition": stored,
                "stop_rule": stop_rule if stop_rule is not None else cap.get("expiry"),
                "renewal_id": renewal_id,
                "source": source,
            }
        )
        _write_ledger_unlocked(path, capabilities)
        return True


def settle_condition(
    capability_id: str,
    *,
    verdict: str,
    reading: str,
    path: Path = REG,
    timestamp: int | None = None,
    acting: int | None = None,
    expected_renewal_id: str | None = None,
) -> dict[str, Any]:
    """Act on the row's pending completion condition, once, and record what was done.

    `pass` keeps the row through the renewal path. The hold stays pending until a fresh window
    would extend the current expiry, with the first passing reading saved once against it; any later
    `pass` or `fail` acts on that saved reading. Every `renewal_blocker` rule still applies at renewal:
    a refused renewal settles the condition and keeps the row to its current expiry, and says why.
    `fail` retires the row as a decision (`cause: "condition"`) when the condition's `on_fail` is
    `retire` (including confirming a prior expiry timeout as a decision so timeout revival is
    closed), and otherwise records the failing settlement and changes nothing. `decided` records
    that a decision made after the hold already settled it. Idempotent: a row with no pending
    condition is returned unchanged with `settled: False`. When `expected_renewal_id` is given,
    settlement is bound to that exact `renewed` event under the ledger lock so a reading taken
    against a replaced hold is discarded without mutating the newer hold.
    """
    if verdict not in CONDITION_VERDICTS:
        raise ValueError(f"verdict must be one of {CONDITION_VERDICTS}, got {verdict!r}")
    reading = str(reading or "").strip()
    if not reading:
        raise ValueError("a settlement needs the probe's reading as its evidence")
    ts = _now() if timestamp is None else int(timestamp)
    with _locked(path):
        capabilities = _read_ledger_unlocked(path)["capabilities"]
        cap = capabilities.get(capability_id)
        if cap is None:
            raise ValueError(f"unknown capability: {capability_id}")
        held = pending_condition(cap)
        if held is None:
            if expected_renewal_id is not None:
                latest = _latest_renewal(cap)
                if latest is None or latest[2] != expected_renewal_id:
                    return {
                        "capability_id": capability_id,
                        "settled": False,
                        "action": None,
                        "stale": True,
                        "detail": "renewal changed before settlement; reading discarded",
                    }
            return {"capability_id": capability_id, "settled": False, "action": None}
        if expected_renewal_id is not None and held["renewal_id"] != expected_renewal_id:
            return {
                "capability_id": capability_id,
                "settled": False,
                "action": None,
                "stale": True,
                "detail": "renewal changed before settlement; reading discarded",
            }
        condition = held["condition"]
        passed = held["passed"]
        if passed is not None and held["decision"] is None and verdict != "decided":
            verdict, reading = "pass", str(passed["reading"])
        evidence = f"renewal-condition:{capability_id} {condition.get('probe')}: {reading}"
        detail: str | None = None
        if verdict == "decided" or held["decision"] is not None:
            verdict, action = "decided", "decided"
            detail = str((held["decision"] or {}).get("reason") or "")[:300] or None
        elif verdict == "pass":
            expiry = cap.get("expiry")
            if _covers_renewal_window(expiry, now=ts):
                if passed is None:
                    cap.setdefault("event_history", []).append(
                        {
                            "timestamp": ts,
                            "type": CONDITION_PASSED_EVENT,
                            "probe": condition.get("probe"),
                            "measure": condition.get("measure"),
                            "reading": reading,
                            "renewal_id": held["renewal_id"],
                        }
                    )
                    validate_capability(cap, now=ts)
                    _write_ledger_unlocked(path, capabilities)
                return {
                    "capability_id": capability_id,
                    "settled": False,
                    "verdict": verdict,
                    "action": "renewal_pending",
                    "detail": "a fresh renewal window would leave the current expiry in place",
                    "expiry": expiry,
                }
            blocker = renewal_blocker(cap, now=ts, acting=acting, evidence_refs=[evidence])
            if blocker:
                action, detail = "kept_to_expiry", f"renewal refused: {blocker}"
            else:
                _renew_in_place(
                    cap,
                    reason=f"completion condition passed: {condition.get('measure')}",
                    refs=[evidence],
                    ts=ts,
                    acting=acting,
                    condition=None,
                )
                action = "renewed"
        elif condition.get("on_fail") == "retire" and (
            cap.get("status") not in NOT_LIVE_STATES or expiry_retirement(cap) is not None
        ):
            prior_status = cap["status"]
            cap.setdefault("event_history", []).append(
                {
                    "timestamp": ts,
                    "type": "transition",
                    "from": prior_status,
                    "to": "retired",
                    "reason": f"completion condition settled failing: {condition.get('measure')}",
                    "cause": CONDITION_CAUSE,
                    "evidence_refs": [evidence],
                }
            )
            cap["status"] = "retired"
            cap["next_transition"] = None
            action = "retired"
            if prior_status == "retired":
                detail = "confirmed after expiry timeout"
        else:
            action = "reported"
            if cap.get("status") in NOT_LIVE_STATES:
                detail = f"already {cap['status']}"
        cap.setdefault("event_history", []).append(
            {
                "timestamp": ts,
                "type": CONDITION_SETTLED_EVENT,
                "verdict": verdict,
                "probe": condition.get("probe"),
                "measure": condition.get("measure"),
                "reading": reading,
                "action": action,
                "detail": detail,
                "held_since": held["held_since"],
                "stop_rule": held["stop_rule"],
                "renewal_id": held["renewal_id"],
            }
        )
        validate_capability(cap, now=ts)
        _write_ledger_unlocked(path, capabilities)
        return {
            "capability_id": capability_id,
            "settled": True,
            "verdict": verdict,
            "action": action,
            "detail": detail,
            "status": cap["status"],
            "expiry": cap.get("expiry"),
        }


AUTO_RENEW_SWITCH = "ORCH_CAPABILITY_AUTO_RENEW"
AUTO_RENEW_REASON = "auto-renewed on outcomes (owner decision 2026-11-28)"


def outcome_evidence_ref(row: Mapping[str, Any]) -> str:
    """The value-chain monitor row quoted as the renewal's evidence: what it rests on, in its own words."""
    return (
        f"value-chain-monitor:{row.get('capability')} demand {row.get('situation_count')}; "
        f"invocation {row.get('invocation_count')}; usable {row.get('usable')}; "
        f"acted_on {row.get('acted_on')}; outcome {row.get('outcome')}; "
        f"success {row.get('outcome_success')}; first_break {row.get('first_break')}"
    )


def auto_renew_on_outcomes(
    value_chain_rows: Sequence[Mapping[str, Any]],
    *,
    now: int,
    horizon_days: int,
    path: Path = REG,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Renew every row that DELIVERS, through `renew`, so a producing capability never needs a hand renewal
    (owner decision 2026-11-28, "Auto-renew on outcomes").

    Every ledger row carries an expiry by design (GATED_TTL_DAYS from registration or renewal), and the
    expiry is the moment a row must show it still earns its place. The evidence the owner chose is the
    value-chain monitor's `outcome_success` over its trailing window: a row with success > 0 is held for
    another GATED_TTL_DAYS with the monitor row quoted as its evidence ref. A row whose success is NOT
    MEASURED (None, never 0) is held on its use in the same window instead, and is named in the line
    either way (#2282). A row with no outcome is left alone and expires on schedule, so this widens nothing for rows that do not deliver. Due means: live
    and within `horizon_days` of its expiry, or already retired BY its expiry (renew restores it).

    Gate contract (latched-gate check): what clears an expiring row is its own outcomes, which the monitor
    reads whether the row is live or retired-by-expiry (`value_chain_monitor.report(include_expired=True)`),
    so retirement never hides the evidence that would bring it back; the population measured (outcomes in
    the monitor's window) is the one renewal acts on; fully drained prints `renewed 0; refused 0; ...;
    delivering inside the notice window 0`. Kill switch: ORCH_CAPABILITY_AUTO_RENEW=0 (FYI-only again).
    """
    env = os.environ if env is None else env
    out: dict[str, Any] = {
        "enabled": str(env.get(AUTO_RENEW_SWITCH, "1")).strip().lower()
        not in {"0", "false", "no", "off"},
        "horizon_days": horizon_days,
        "renewed": [],
        "refused": [],
        "no_outcome": [],
        "not_measured": [],
    }
    rows = {str(r.get("capability")): r for r in value_chain_rows if r.get("capability")}
    ledger = load_declared(path)
    for cid, cap in sorted(ledger.items()):
        expiry = cap.get("expiry")
        if expiry is None:
            continue
        live = cap.get("status") not in NOT_LIVE_STATES
        lapsed = cap.get("status") == "retired" and expiry_retirement(cap) is not None
        if not ((live and int(expiry) - now <= horizon_days * 86400) or lapsed):
            continue
        row = rows.get(cid)
        success = row.get("outcome_success") if row else None
        acted = (row or {}).get("acted_on")
        if row is not None and success is None:
            # Not measured is not a failure (#2282): its own record of being used decides, acts where
            # they are measured and usable runs where they cannot be.
            used, unit = (
                (acted, "acts") if type(acted) is int else (row.get("usable"), "usable runs")
            )
            used = used if type(used) is int else 0
            out["not_measured"].append({"capability_id": cid, "used": used, "unit": unit})
            why = f"success is not measured for it; {used} {unit} in the monitor's trailing window"
        else:
            used = 0
            why = f"value-chain success {success} > 0 in the monitor's trailing window"
        if not used and (type(success) is not int or success <= 0):
            out["no_outcome"].append(
                {
                    "capability_id": cid,
                    "success": success,
                    "first_break": (row or {}).get("first_break", "no monitor row"),
                    "expires_on": utc_date(int(expiry)),
                }
            )
            continue
        if not out["enabled"]:
            out["refused"].append({"capability_id": cid, "reason": f"{AUTO_RENEW_SWITCH}=0"})
            continue
        try:
            done = renew(
                cid,
                reason=f"{AUTO_RENEW_REASON}: {why}",
                evidence_refs=[outcome_evidence_ref(row or {})],
                path=path,
                timestamp=now,
                from_outcomes=True,
                acting=acted if type(acted) is int else None,
            )
        except Exception as exc:  # noqa: BLE001 — one row's failure must not drop earlier renewals
            # `renew` writes the ledger before returning, so rows already renewed stay renewed; a later
            # row's refusal (ValueError) or failure (e.g. OSError) is reported for that row alone.
            kind = "" if isinstance(exc, ValueError) else f"{type(exc).__name__}: "
            out["refused"].append({"capability_id": cid, "reason": f"{kind}{exc}"[:300]})
            continue
        out["renewed"].append({**done, "success": success})
    out["delivering_inside_window"] = len(out["refused"])
    out["line"] = (
        f"auto-renew on outcomes: renewed {len(out['renewed'])}; refused {len(out['refused'])}; "
        f"no outcome {len(out['no_outcome'])} (expire on schedule); delivering inside the "
        f"{horizon_days}d notice window and not renewed {out['delivering_inside_window']}"
        + (
            "; success not measured for "
            + ", ".join(f"{r['capability_id']} ({r['used']} {r['unit']})" for r in unmeasured)
            if (unmeasured := out["not_measured"])
            else ""
        )
        + ("" if out["enabled"] else f" ({AUTO_RENEW_SWITCH}=0)")
    )
    return out


# The fields a DECLARATION owns. Reconciliation rewrites these from code on every load, so a value
# typed into a live ledger cannot survive — which is the point: the declaration is reviewed in a diff
# or it is not reviewed at all. Everything else on a capability row is measured state (invocations,
# outcomes, event history) and is owned by the ledger, never overwritten from here.
#
# `kill_switch_category` / `control_point` / `kill_switch_rationale` joined on 2026-08-22. They had
# been applied straight to the running instance's ledger, which made them machine-local: green where
# someone typed them, absent on a fresh checkout, and invisible to review.
#
# `status` is the one field NOT rewritten on every load. It is listed so a KNOWN_DECLARATIONS row may
# declare one, but a lifecycle state is owned by the ledger: a declared status is a FLOOR, and
# `_reconcile_known_declarations` never moves a row that a lifecycle transition carried past it.
DECLARATION_FIELDS: tuple[str, ...] = (
    "status",
    "entrypoint",
    "external_caller",
    "external_heartbeat_max_age_seconds",
    "matcher",
    "trigger_cadence",
    "flags_defaults",
    "output_artifact",
    "downstream_consumer",
    "consumer_missing",
    "learning_sink",
    "gate_reason",
    "gate_evidence",
    "evidence_threshold",
    "usable_signal",
    # Dedup-before-develop evidence is part of the reviewed declaration, not machine-local prose.
    "notes",
    "kill_switch",
    "rollback",
    "gate_blocks_execution",
    "kill_switch_category",
    "control_point",
    "kill_switch_rationale",
    "verdict_exempt",
    # The findability exemption, carried here for the same reason as the kill-switch categories: a
    # declaration typed into the running instance's JSON is machine-local and invisible to review.
    # `capability_admission.req_findable` reads these two, and both are required together.
    "findability_category",
    "findability_rationale",
    # A gate's machine-checkable threshold, for the rows that declare one (role-triage since
    # 2026-12-08). A row whose declaration carries no `gate_criteria` keeps its ledger value.
    "gate_criteria",
)


# Declaration-owned fields for capabilities that are NOT gates. `KNOWN_GATES` seeds gate machinery
# — a status, a GATED_TTL_DAYS expiry, `next_transition: retired` — so putting a non-gate capability
# there would assert an expiry it does not have. This table carries ONLY declaration-owned fields and
# is consumed by the SAME `_reconcile_known_declarations` loop: one mechanism, two sources, not a
# second inventory.
#
# WHY IT EXISTS. `kill_switch_category` / `control_point` / `kill_switch_rationale` were applied
# straight to the running instance's ledger, so they were machine-local: green where applied, absent
# on a fresh checkout, and invisible to code review. That is the same class as every other
# declaration this module reconciles, and the fix is the same — declare it in code and let
# reconciliation seed it. Adding a capability here means its declaration is reviewed with the diff
# rather than typed into a live JSON file nobody diffs.
#
# AN ENTRY THAT DECLARES A `status` IS A COMPLETE REGISTRATION (2026-10-06), and every writing load
# seeds it when the ledger lacks it, exactly as it seeds a missing `KNOWN_GATES` row: the declared
# fields over a blank row, at the declared status, never `active` (see `_seed_declared_rows`). An
# entry without a status is an OVERLAY on a row registered some other way, and is never seeded.
# Until this date such a row was registered only by whatever caller its module wrote: for
# `value-chain-monitor` the weekly switch review, run from the live mirror. The pre-sync verdict
# judged a copy of the live ledger, which lacked the row, so the new row's recurrence fixture made
# one more test skip than the exec mirror's ceiling allows, and the sync that would have deployed the
# registering caller was refused on every attempt. `rail-exercise-cadence` had no registering caller
# at all, so a fresh machine never got its row.
KNOWN_DECLARATIONS: dict[str, dict[str, Any]] = {
    "closer-core": {
        "status": "wired",
        "entrypoint": str(Path.home() / ".codex/closer-core/closer_core.py"),
        "external_caller": {
            "path": str(
                Path.home() / ".codex/automations/reviewed-repo-automation-controller/controller.py"
            ),
            "function": "start_closer_core",
        },
        "external_heartbeat_max_age_seconds": 86400,
        "matcher": {"kind": "tick_phase", "equals": "closer-core"},
        "trigger_cadence": "Luna controller start_closer_core(), once per 15-minute tick",
        "output_artifact": "~/.codex/orchestrator/closer-core/rounds.jsonl",
        "downstream_consumer": "value_chain_monitor.py:report via switch_review.py",
        "learning_sink": "feedback.py runs and durable issue_closure outcomes",
        "kill_switch": "remove the closer-core hook from the external controller",
        "rollback": {"restore": "rebuild/controller.py.before-closer-core"},
        "findability_category": "exercise_bound",
        "findability_rationale": "The external controller invokes the core; rail-exercise:brain offers its read-only accounting fixture.",
        "notes": (
            "dedup: the external thin core already closes merged-PR source issues; "
            "the existing closer construction remains idle. This declaration adds accounting, "
            "not activation. Read demand and target dispositions from its existing round journal "
            "and accepted outcomes from the Brain; no additional event store or advisor surface. "
            "Caller: ~/.codex/automations/reviewed-repo-automation-controller/"
            "controller.py:start_closer_core(). Heartbeat source: "
            "~/.codex/orchestrator/closer-core/rounds.jsonl, one JSON line per round. "
            "The caller is declared explicitly; recent runtime invocation events prove heartbeat."
        ),
    },
    "local-loop": {
        "status": "wired",
        "entrypoint": "local_loop.py:main tick --apply",
        "external_caller": {
            "path": str(
                Path.home() / ".codex/automations/reviewed-repo-automation-controller/controller.py"
            ),
            "function": "start_local_loop",
        },
        "external_heartbeat_max_age_seconds": 86400,
        "matcher": {"kind": "tick_phase", "equals": "local-loop"},
        "trigger_cadence": "Luna controller start_local_loop(), once per 15-minute pass",
        "output_artifact": "~/.codex/orchestrator/local-loop/<repo>__<n>.json and ticks.jsonl",
        "downstream_consumer": "closer-core merges the PR the loop finished; value_chain_monitor.py:report via switch_review.py",
        "learning_sink": "feedback.py keepalive:<repo>#<n>:<agent> runs and their durability outcomes",
        "kill_switch": "touch ~/.codex/handoff/local-loop-off (dry run: no GitHub writes, no agents)",
        "rollback": {"restore": "remove start_local_loop() from the external controller pass"},
        "findability_category": "exercise_bound",
        "findability_rationale": "The external controller invokes the loop every pass; rail-exercise:brain offers its read-only value-chain fixture.",
        "notes": (
            "dedup: accounting for the existing loop (stranske/Orchestrator#1237, owner decision "
            "2026-11-08), not a new mechanism. Situations: PRs labelled agents:local-loop created in "
            "the window, from GitHub. Invocation and usable: the loop's own state files. Acted on, "
            "outcome and success: the Brain's keepalive runs for the PRs it finished, by the one "
            "outcome classifier. Before this row the loop was visible only to named pass queries "
            "with stop rules (Nov 12, Nov 30); after them nothing would have noticed it go quiet."
        ),
    },
    "opener-core": {
        "status": "wired",
        "entrypoint": str(Path.home() / ".codex/opener-core/opener_core.py"),
        "external_caller": {
            "path": str(
                Path.home() / ".codex/automations/reviewed-repo-automation-controller/controller.py"
            ),
            "function": "start_opener_core",
        },
        "external_heartbeat_max_age_seconds": 86400,
        "matcher": {"kind": "tick_phase", "equals": "opener-core"},
        "trigger_cadence": "Luna controller start_opener_core(), once per 15-minute pass",
        "output_artifact": "~/.codex/orchestrator/opener-core/rounds.jsonl",
        "downstream_consumer": "closer-core takes over the linked PR; value_chain_monitor.py:report via switch_review.py",
        "learning_sink": "closer-core's issue_closure Brain outcomes for the issues it started",
        "kill_switch": "remove ~/.codex/handoff/old-opener-suspended (the core then runs dry, no GitHub writes)",
        "rollback": {"restore": "remove start_opener_core() from the external controller pass"},
        "findability_category": "exercise_bound",
        "findability_rationale": "The external controller invokes the core every pass; rail-exercise:readiness offers its read-only value-chain fixture.",
        "notes": (
            "dedup: accounting for the existing opener lane core (owner decision 2026-11-04), not a "
            "new mechanism; no monitor row read it before 2026-11-09. Situations: the issues its "
            "rounds considered plus those it started. Invocation: issues started. Usable: started "
            "issues with a linked PR. Acted on: those the closer-core rounds carried. Outcome and "
            "success: closer-core's versioned issue_closure Brain rows for them (durable PASS). "
            "Reads only the two round journals and the Brain. Heartbeat source: "
            "opener_core.record_heartbeat, one `invocation` per applied round (added 2026-12-04, "
            "as closer_core.record_heartbeat does)."
        ),
    },
    "sync-core": {
        "status": "wired",
        "entrypoint": str(Path.home() / ".codex/sync-core/sync_core.py"),
        "external_caller": {
            "path": str(
                Path.home() / ".codex/automations/reviewed-repo-automation-controller/controller.py"
            ),
            "function": "start_sync_core",
        },
        "external_heartbeat_max_age_seconds": 86400,
        "matcher": {"kind": "tick_phase", "equals": "sync-core"},
        "trigger_cadence": "Luna controller start_sync_core(), once per discovery pass",
        "output_artifact": "~/.codex/orchestrator/sync-core/rounds.jsonl",
        "downstream_consumer": "Maint 71 merges ready sync PRs; owners take filed hand-offs; value_chain_monitor.py:report via switch_review.py",
        "learning_sink": "its own round journal: delivered dispositions verify merged blobs on main",
        "kill_switch": "remove ~/.codex/handoff/old-maintenance-suspended (the core then runs as a read-only shadow)",
        "rollback": {"restore": "remove start_sync_core() from the external controller pass"},
        "findability_category": "exercise_bound",
        "findability_rationale": "The external controller invokes the core every pass; rail-exercise:gates offers its read-only value-chain fixture.",
        "notes": (
            "dedup: accounting for the existing sync lane core (owner decision 2026-11-02), not a "
            "new mechanism; no monitor row read it before 2026-11-09. Situations: generated sync PRs "
            "its rounds observed (not-a-sync-pr excluded). Acted on: a hand-off filed, a refresh "
            "dispatched, or ready-for-maint71. Outcome: an acted-on PR merged; success: delivered, "
            "its blobs verified on main. Reads only its round journal. Heartbeat source: "
            "sync_core.record_heartbeat, one `invocation` per applied round (added 2026-12-04, as "
            "closer_core.record_heartbeat does)."
        ),
    },
    "testgen-lane": {
        "downstream_consumer": "testgen_gate.py:main consumes candidate tests for the acceptance gate",
        # 2026-12-23 (owner decision): graded on the gate's saved result (Brain `testgen_gate_runs`), read
        # by value_chain_monitor._testgen_population; the dispatcher names the gate's command in every
        # local test-writing brief.
        "notes": (
            "Audit/dedup 2026-10-04 (issue #432): the existing coverage-autopilot already "
            "dispatches testgen work through dispatcher.delegate; no new lane is needed. "
            "The Brain's 90-day window recorded 44 testgen runs, 32 PASS outcomes, and "
            "26 durable results, while the lane ledger recorded only 3 invocations, all "
            "via capability_propensity. The delegate path lacked a lane invocation "
            "heartbeat and an exercised capability tag, leaving real work and its "
            "outcomes uncredited. Credit started delegates through the existing "
            "invocation and versioned Brain influence-edge paths."
        ),
    },
    "review-outcomes": {
        "status": "wired",
        "entrypoint": "review_outcomes.py:run",
        "matcher": {"kind": "tick_phase", "equals": "review-outcomes"},
        "trigger_cadence": "hourly tick, after durability_sweep.py",
        "output_artifact": "outcomes rows on lane-judge review runs (notes 'review outcome (...)')",
        "downstream_consumer": (
            "feedback.py relearn folds the grades into the `review` route weights; "
            "roles.py:route_role reads that bucket for the adjudicator role the lane judges use "
            "(ROLE_WEIGHTS_FROM_ROUTE_AS), and the judge run keeps the pick's learned bucket in "
            "runs.routing_metadata.route_decision"
        ),
        "learning_sink": "feedback.py outcomes.adjudicated_verdict on task_type='review' runs",
        "kill_switch": "ORCH_DISABLE_STEPS=review-outcomes",
        "rollback": {"restore": "review_outcomes.py restore"},
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "The hourly tick grades lane-judge decisions automatically; `review_outcomes.py probe` "
            "prints the per-family chain and both pass numbers read-only."
        ),
        "notes": (
            "dedup: grades the closer and opener judges' decisions by what became of the merge or "
            "issue they judged (Orchestrator#1505, #1513, #1515, #1524). Value-chain row added "
            "2026-11-28 when the acted-on step was found broken: route_role read the "
            "`role:adjudicator` bucket (seeded priors, 0 observations) instead of `review`, so no "
            "grade had reached a judge pick. Demand: lane-judge runs; acted_on: judge picks drawn "
            "from graded review weights (review_outcomes.value_chain)."
        ),
    },
    "value-chain-monitor": {
        "status": "wired",
        "entrypoint": "switch_review.py:review value_chain_monitor.py:report",
        "matcher": {"kind": "tick_phase", "equals": "switch-review"},
        "trigger_cadence": "weekly switch-review",
        "flags_defaults": {"ORCH_VALUE_CHAIN_MONITOR": "1"},
        "output_artifact": "switch-review.json:value_chain",
        "downstream_consumer": "switch_review.py:format_report",
        "learning_sink": "capability_propensity exact-deliverable verdicts and existing feedback influence edges",
        "kill_switch": "ORCH_VALUE_CHAIN_MONITOR=0",
        "rollback": {"disable": "ORCH_VALUE_CHAIN_MONITOR=0"},
        "findability_category": "exercise_bound",
        "findability_rationale": "Read-only demand versus invocation report is exercised on rail-exercise:audit; also offered on tick.",
        "notes": "dedup: propensity funnel, firing monitor and activation audit exist; extend switch_review with independently measured situation_count, first broken step and dependency-aware silence. No second ledger or inventory.",
    },
    "rail-exercise-cadence": {
        # No declared status: retired by owner decision 2026-12-20 (DECLARED_RETIREMENTS), and a
        # declaration that named a live status would contradict the decision on every load.
        "entrypoint": "rail_exercise.py:main",
        "matcher": {"kind": "tick_phase", "name": "rail-exercise"},
        "trigger_cadence": "weekly shadow cadence",
        "output_artifact": "rail-exercise-report.json",
        "downstream_consumer": "periodic_report.py:_rail_exercise_summary reads the cadence artifact",
        "learning_sink": "capability ledger via capability_propensity",
        "kill_switch": "ORCH_DISABLE_STEPS=rail-exercise",
        "rollback": "disable rail-exercise cadence step and remove its report artifact",
        "findability_category": "exercise_bound",
        "findability_rationale": "read-only or dry-run contracts exercise deterministic rails against committed fixtures",
        "notes": "dedup: PR #191/#197 supplied contracts but no scheduled runner; capability_activation_audit audits activation evidence, not contract behavior. "
        "Fixture provenance extends the existing propensity/event/usage paths; historical contract verdicts receive append-only corrections, not a parallel store.",
    },
    "agy-runtime-isolation": {
        "downstream_consumer": "dispatcher.py:_exercised_capability_ids; adapters.py:build_command",
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "adapters.build_command adds --add-dir on every gemini dispatch and the dispatcher tags it; this capability IS the confinement, and selection pressure must never reach a confinement property."
        ),
        "kill_switch_category": "safety_guard",
        "kill_switch_rationale": (
            "This capability IS the confinement: adapters.build_command adds an absolute "
            "`--add-dir <cwd>` so gemini writes only inside the target worktree (without it AGY "
            "falls back to an internal dir). Turning it OFF is strictly more dangerous than leaving "
            "it ON, so a kill switch would be an anti-feature rather than a control."
        ),
    },
    "windowed-capacity-policy": {
        "downstream_consumer": "router.py:select_agent; range_lane_rollout.py:build_rollout; "
        "rate_incidents.py:record_lane_round",
        "kill_switch_category": "compute_only",
        "control_point": "ORCH_DISABLE_STEPS",
        "kill_switch_rationale": (
            "Computes seat state; takes no action. Disabling it would not stop a dispatch — it would "
            "blind the router and make selection WORSE, the opposite of what a kill switch is for. "
            "The real control is at the consumers that act: the tick steps, each honouring "
            "ORCH_DISABLE_STEPS, plus ORCH_OFFLOAD_DISABLED on the transport."
        ),
    },
    "capability-propensity": {
        "downstream_consumer": "capability_advisor.py:advise ranks the offered candidates",
        "verdict_exempt": "observer",
        "notes": "Dedup #584: existing propensity report and selection exemption; report comparison is not a delivery verdict.",
    },
    "redirect-policy": {
        "downstream_consumer": "redirect_plan.py:plan consumes the policy decision",
        "verdict_exempt": "observer",
        "kill_switch_category": "compute_only",
        "control_point": "ORCH_DISABLE_STEPS",
        "kill_switch_rationale": (
            "Produces an advisory wait/collect/inspect/redirect/decompose DECISION and nothing else. "
            "Every mutating step downstream is separately gated. The control is at the sweep that "
            "invokes it, ORCH_DISABLE_STEPS=redirect-sweep."
        ),
    },
    # THE FORMER FINDABILITY EXEMPTION, ENDED 2026-09-02. These rails are INVOKED by a rail rather
    # than OFFERED for their job, and their rationales still say so — that part is unchanged and
    # still true. What changed is the owner's directive that every capability gets a chance to be
    # exercised and every internal rail is offerable in code: a capability nobody can be offered can
    # never be triggered under a consult, so it can never earn a verdict, and fifteen rows sat in
    # the docket as "excluded and counted" for the whole campaign. `exercise_bound` means: bound on
    # a `rail-exercise:<phase>` surface (capability_advisor.SURFACE_BINDINGS), where the binding
    # reason IS the exercise — a read-only or dry-run run of the rail's own code against a fixture
    # or its own artifact, scored by a pre-committed check. The live path stays with the rail.
    # Declared here rather than in a live ledger for the same reason the kill-switch categories
    # moved: a machine-local declaration is green where it was typed, absent on a fresh checkout,
    # and invisible to review.
    "capability-admission-gate": {
        # The tenth part applied to the gate itself (2026-10-14): the consumer that ACTS on the
        # admission report is verify.py's gate runner, which fails the run on a blocking row, and
        # format_report, which prints it. Declared here, as `file.py:symbol`, so the gate can
        # resolve its own consumer in the tree; the live row's prose had named a suite file.
        "downstream_consumer": (
            "verify.py:run_gates fails the verify run on a blocking row; capability_admission.py:format_report prints it"
        ),
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "verify.py runs this gate on every PR unconditionally, as one of its five gates. No "
            "agent ever chooses it, so binding it to a surface could not change how often it runs; "
            "the thing that would change its reach is a CI-side consult, which does not exist."
        ),
    },
    "docs-drift-fix-agent": {
        "consumer_missing": True,
        "downstream_consumer": "External Workflows repair issues have no local acting consumer or handover rail.",
        "notes": "Dedup #599: external docs-drift implementation is not in this tree; invocation ingestion does not consume or deliver its repair output. "
        "2026-12-07 concept-first: no per-PR docs-drift check exists in the fleet (Gate's docs "
        "guard runs other tests; 0 in closer rounds), so closer:repair does not fit. Its own "
        "situation is Maint 87's weekly plan: Trend_Model_Project 48,48,48,48,45,46 findings in 6 "
        "batches (docs/ci/WORKFLOWS.md) since 11-02, unrepaired; Workflows 1-2 for 3 weeks; 14 "
        "other consumers 0. apply is off on schedule, one manual dispatch (2026-08-21), 0 repair "
        "issues ever filed. First break: usable -> acted on. Activating it means filing on "
        "schedule (Workflows source + template), an owner decision on a deliberate default. "
        "2026-12-09: that decision was taken 2026-12-08 (Workflows #5805: the schedule applies in "
        "stranske/Workflows only); first filed repair issue Workflows #5808 -> PR #5810. Its value "
        "chain is now measured in its own situation (value_chain_monitor.docs_drift_chain: Maint 87 "
        "runs -> issues filed -> linked PR -> merged -> closed), which also gives it an "
        "own-situation row in lane_hooks.coverage.",
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "its entrypoint is a Workflows GitHub Actions workflow that fires per PR in another "
            "repository; invocations arrive here through "
            "capability_outcome_bridge.ingest_external_ci_invocations. There is no local reasoning "
            "context to offer it to, so no surface can make it more findable."
        ),
    },
    # ELEVEN INTERNAL RAILS AND ONE QUARANTINED TRANSPORT, declared 2026-08-29 from the hard-tail
    # assessment (each rationale names the rail that invokes it). Declared HERE, not only in a live
    # ledger, because a declaration typed into one machine's capabilities.json is green where it
    # was typed, absent on a fresh checkout, and invisible in a diff — the drift guard in
    # test_capability_admission exists to force exactly this placement.
    "evidence-acquisition": {
        # 2026-12-06 (owner decision: pass it candidates from the tick, wire a reader for its routed
        # output, turn ORCH_EVIDENCE_ACQUISITION on). The consumer was a print (`render_tick_line`);
        # it is now the rail that ACTS on `routed`.
        "downstream_consumer": (
            "range_lane_rollout.py:build_rollout reads the plan's routed targets "
            "(evidence_acquisition.routed_for), dispatches them first and tags the run "
            "evidence-acquisition"
        ),
        "kill_switch": (
            "ORCH_EVIDENCE_ACQUISITION=0 = plan only, routes nothing (the default since the "
            "2026-12-23 retirement; orchestrate.sh exports it)"
        ),
        "rollback": (
            "export ORCH_EVIDENCE_ACQUISITION=0 (or change its orchestrate.sh default); the lane "
            "reverts to writing a plan artifact and routes nothing"
        ),
        "flags_defaults": {"ORCH_EVIDENCE_ACQUISITION": "0"},
        "notes": (
            "dedup 2026-08-22, searched by concept: acquisition_hunger, feed, unblock, evidence "
            "lane, enablement queue. VERDICT: the DECISION exists and is NOT rebuilt -- "
            "capabilities.unblock() already returns feed=True for exactly one case and this lane "
            "obeys it; research_scheduler.acquisition_hunger is the shape mirrored, not duplicated "
            "(it acquires research SUBJECTS; this routes matching work at evidence-starved "
            "CAPABILITIES). The matcher describes how the lane is INVOKED (tick_phase), not the "
            "work it nominates. 2026-08-29: findability declared exercise_bound. DEDUP 2026-12-06 "
            "(wiring): improvement log item 0 row C and the closed list say BUILT/SHADOW; no "
            "consumer of `routed` existed anywhere in src/ (only render_tick_line printed the "
            "plan) and main() passed no candidates. Not rebuilt: candidates are read through "
            "range_lane_rollout._load_backlog_payload (its own loader, only when a capability is "
            "feedable), acceptance uses range_lane_rollout._filter_backlog, and attribution rides "
            "the existing capability_ids -> feedback.record_run influence edge. No new event log. "
            "Live replay 2026-12-06 on a ledger copy, after #1595 turned ORCH_RANGE_LANE_ROLLOUT "
            "on and drew the range population from opener-core: short 9 / held 9 / feedable 0; "
            "range-lane-rollout reads matched_not_invoked (its own population had nothing "
            "drainable), which unblock() does not feed. Candidates now include opener-core's "
            "startable range records (load_tick_candidates)."
        ),
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "evidence_acquisition.py only OBEYS capabilities.unblock() — re-deriving the decision at "
            "a surface would create a second opinion; it runs as an orchestrate.sh shadow cadence "
            "step. "
        ),
    },
    "feature-reflection-cli": {
        "downstream_consumer": "periodic_report.py:format_human consumes the feature registry summary",
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "its agent-facing half is already offered as feature-scan (same entrypoint module); this "
            "row is the features.py registry machinery fed by the daily tick step and read in "
            "periodic_report. "
        ),
    },
    "issue-readiness": {
        "downstream_consumer": "backlog.py:_is_ready consumes the status label behind the existing dispatch flag",
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "orchestrate.sh invokes issue_readiness.py on cadence, feeding backlog._is_ready via the "
            "status:ready label; agents consume its labels, and a manual invocation would race the "
            "cadence. "
        ),
        # DERIVED FROM THE CADENCE ROW, never typed. `gate_reason` is declaration-owned, but this
        # row did not declare it, so reconciliation never touched it: the live ledger kept prose
        # written into it on 2026-08-21 ("ARMED ... the assessment and the label write both run")
        # for seventeen days after the step was retired by default. Declared, the next reconciling
        # load replaces that text, and lifting the retirement in cadence_registry changes it again.
        # `gate_blocks_execution` is deliberately NOT declared; see `classify_liveness`.
        "gate_reason": cadence_registry.declared_gate_reason("issue-readiness"),
    },
    "capability:reference-sync-hygiene-test-gate": {
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "The retained reference workflow exercises compiler and ledger contracts on fixtures."
        ),
    },
    "research-scheduler": {
        "downstream_consumer": (
            "tick.py:research_tick launches the planned experiments; feedback.py:relearn_quality "
            "learns from their evaluated arms"
        ),
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "tick.research_tick consumes its planning functions behind ORCH_RESEARCH_ARM; an agent "
            "wanting an experiment invokes exp_abcd directly, not the scheduler. "
        ),
    },
    "feedback-store": {
        "downstream_consumer": "router.py:learned_ranks; periodic_report.py:build_report",
        "findability_category": "exercise_bound",
        "findability_rationale": (
            "the learning store's spine: every dispatch, outcome and learning-cadence step writes it. Substrate cannot be task-selected."
        ),
        "kill_switch_category": "compute_only",
        "control_point": "ORCH_DISABLE_STEPS",
        "kill_switch_rationale": (
            "The Brain's append-only write path — it RECORDS what other capabilities did and takes "
            "no action of its own. A switch that stops it does not stop any work; it destroys the "
            "telemetry for work that happens anyway, which is strictly worse than the failure it "
            "would be reached for. Controls belong at the producers."
        ),
    },
    "abcd-experiment": {
        "downstream_consumer": "synthesis_promotion.py:ensure_evaluated_state; objective_anchor.py:anchor_experiment",
    },
    "adversarial-review": {
        "downstream_consumer": "adversarial.py:file_followup consumes the panel verdict after merge",
    },
    "capability-activation-audit": {
        "downstream_consumer": (
            "verify.py:run_gates fails verification when the activation audit exits nonzero"
        ),
    },
    "capability-firing-monitor": {
        "downstream_consumer": "switch_review.py:firing_regressions consumes persisted findings",
    },
    "codemod-campaign": {
        "downstream_consumer": "codemod_lane.py:build_delegation_prompt hands the validated campaign to the worker",
    },
    # OWNER DECISION 2026-12-06: the row reads the delivery that happens. The concept (a repo below
    # its coverage target buys test-writing) is delivered fleet-wide by the coverage autopilot, a
    # launchd timer outside this tree; the in-tree trigger (src/coverage_testgen_trigger.py, still
    # run as a weekly dry-run cadence step behind ORCH_COVERAGE_TESTGEN, which stays off) was wired
    # for this repo only and nothing read its output. The value chain is read by
    # value_chain_monitor._coverage_autopilot_rounds / _coverage_autopilot_outcomes.
    "coverage-testgen-trigger": {
        "entrypoint": str(Path.home() / ".codex/bin/coverage-autopilot.py"),
        "external_caller": {
            "path": str(Path.home() / ".codex/bin/coverage-autopilot.py"),
            "function": "main",
        },
        # Two days, not one: the heartbeat is observed by the DAILY capability outcome bridge
        # (capability_outcome_bridge.ingest_coverage_autopilot_invocations), not written by the
        # autopilot itself, so a one-day window would read the bridge's cadence as dormancy.
        "external_heartbeat_max_age_seconds": 2 * 86400,
        "trigger_cadence": (
            "every 20 minutes: launchd com.stranske.coverage-autopilot -> coverage-autopilot-run.sh "
            "-> coverage-autopilot.py reconcile"
        ),
        "output_artifact": (
            "~/.codex/orchestrator/coverage_autopilot.log (round journal) and "
            "coverage_autopilot_state.json"
        ),
        "downstream_consumer": (
            "value_chain_monitor.py:report via switch_review.py; the testgen agent dispatched "
            "through dispatcher.py:delegate opens the round PR and the fleet lanes merge it"
        ),
        "learning_sink": (
            "feedback.py testgen runs the autopilot dispatches (dispatcher.py delegate --task-type "
            "testgen) and their merged/durability outcomes; units covered per merged round, booked "
            "by the autopilot from the merged PR's own CI coverage payload"
        ),
        "kill_switch": (
            "launchctl bootout gui/$(id -u)/com.stranske.coverage-autopilot (no new rounds; "
            "bootstrap the plist to resume); touch ~/.codex/orchestrator/coverage_fleet_watch.off "
            "stops only the fleet watch. ORCH_COVERAGE_TESTGEN stays off and gates only the "
            "in-tree trigger's dry run"
        ),
        "rollback": {
            "restore": (
                "revert the PR that added this declaration, then put the row's prior values back: "
                "entrypoint src/coverage_testgen_trigger.py, kill_switch ORCH_COVERAGE_TESTGEN, "
                "downstream_consumer testgen_lane.py:ranked_sources; testgen_gate.py:main, and drop "
                "external_caller / external_heartbeat_max_age_seconds"
            )
        },
        "notes": (
            "dedup (CLAUDE.md §0, 2026-12-06, owner decision to point this row at the coverage "
            "autopilot): checked the row (in-tree trigger src/coverage_testgen_trigger.py, wired for "
            "stranske/Orchestrator only, its JSON read by nothing, ORCH_COVERAGE_TESTGEN off), "
            "testgen-lane (credits the same autopilot delegates through influence edges; a "
            "different capability, the lane prompt), the capability inventory and the improvement "
            "log. The concept already exists and delivers outside the tree: "
            "~/.codex/bin/coverage-autopilot.py reconcile opens coverage round issues for repos "
            "below target and dispatches testgen agents (lane_stats at decision: 148 PRs merged, 140 "
            "rounds measured, 13,596 units covered, 16 of 16 repos at target). So this is "
            "accounting for the existing delivery, not a new mechanism. Situations: repos the "
            "autopilot's coverage reading put below target in the window. Invocation: round issues "
            "opened. Usable: rounds an agent was dispatched onto. Acted on, outcome, success: the "
            "latest testgen Brain run per round, by the one outcome classifier (durable PASS). "
            "Heartbeat source: the daily capability outcome bridge "
            "(ingest_coverage_autopilot_invocations) credits one `invocation` per 6-hour bucket "
            "of completed autopilot reconcile passes read from its log, as "
            "ingest_external_ci_invocations does for CI-run capabilities; the live autopilot is "
            "not edited. The old trigger module and its rail-exercise contracts stay as they "
            "are; the weekly cadence step still runs its dry run."
        ),
    },
    "cross-repo-coordination": {
        "downstream_consumer": "cross_repo_lane.py:build_dry_run_plan hands the validated plan to source and consumer workers",
    },
    "deliberate-break-verifier": {
        "downstream_consumer": (
            "runtime_ac.py:evaluate_results consumes deliberate-break JSON; "
            "local_verify.py:record_verdict records the run verdict; "
            "break_premerge.py:repair_block names a PR head's hollow tests in the closer:repair brief "
            "(restart 2026-12-12)"
        ),
    },
    "epic-decomposition": {
        "downstream_consumer": "epic_lane.py:build_dispatch_prompts hands validated DAG tasks to workers",
    },
    "feature-scan": {
        # Owner decision 2026-12-23: checks each new module on the pull request that adds it, in place of
        # the tick's daily list (0 of its findings were ever acted on). Retire it if none of the next 15
        # new modules changes course because of it (value_chain_monitor.new_module_chain prints both).
        "entrypoint": "feature_scan.py:check_new_modules",
        "matcher": {"kind": "ci_workflow", "name": "new-module-check"},
        "trigger_cadence": "every pull request that touches src/*.py (new-module-check.yml)",
        "output_artifact": "check annotations on the pull request",
        "kill_switch": "disable the New module check workflow in the repository's Actions page",
        "rollback": "delete .github/workflows/new-module-check.yml; it writes nothing",
        # The admission preflight's dedup step also reads the scan (owner decision 2026-12-10); --apply
        # stays held.
        "downstream_consumer": (
            "value_chain_monitor.py:new_module_chain reads each failure back and counts the modules "
            "that changed course; capability_admission.py:existing_structures names matching unlogged "
            "structures to the builder in every --preflight (read-only; feature_scan.py:apply_scan "
            "writes the registry only on --apply, held since 2026-08-21)"
        ),
    },
    "frontend-verifier": {
        "downstream_consumer": (
            "runtime_ac.py:_completed_result consumes frontend verifier exit status and JSON; "
            "runtime_ac.py:evaluate_results fails the runtime gate on failed checks"
        ),
    },
    "partitioned-review": {
        "downstream_consumer": "partitioned_review.py:synthesize_results validates and combines partition outputs",
    },
    "redirect-plan": {
        "downstream_consumer": "redirect_apply.py:apply_candidates consumes the recovery plan",
    },
    "repo-playbook": {
        "downstream_consumer": "dispatcher.py:build_prompt; capability_advisor.py:advise",
        # The declaration's notes overwrite the live ledger's on reconcile, so they carry the live
        # notes (to 2026-08-23) verbatim, then the 2026-12-12 restart.
        "notes": (
            "dedup 2026-08-21 (RETROACTIVE \u2014 searched at audit time, not before the build). Concept sea"
            "rch: repo knowledge, playbook, gotcha, definition of done, convention, prompt injection, A"
            "GENTS.md. DISTINCT; nearest neighbour capability_compiler.py, which COMPILES candidate pla"
            "ybook rules into this registry \u2014 an upstream producer.\n\nKILL SWITCH \u2014 2026-08-21, delibera"
            "tely left undeclared rather than invented. Prompt-time injection with no persisted state \u2014"
            " removing a registry entry stops it on the next dispatch, but there is no flag. The admiss"
            "ion gate's complaint ('nothing can stop it without a code change') is literally true, and "
            "the honest resolutions are to ADD a real flag (as `offload` got `ORCH_OFFLOAD_DISABLED` on"
            " this date) or to declare a second exemption category. Both are decisions, not bookkeeping"
            " edits, so the red is left standing and visible.\n\ndedup 2026-08-23 (repo-playbook correctn"
            "ess + audit-notes ingestion): searched by concept FIRST. (a) contraindicat/not_recommended"
            "/discourag/denylist/blocklist -> ZERO hits anywhere in the tree, so per-repo contraindicat"
            "ions are genuinely new, not a revival. (b) audit-notes ingestion -> FOUND EXISTING and did"
            " NOT rebuild: repo_knowledge.suggest_from_docs already accepts an arbitrary root plus an e"
            "xplicit --repo and DOC_ROOT_FILES contains README.md, so it CAN read an out-of-tree Code/A"
            "udits/<repo>/README.md; verified by running it before writing anything. Its two real defec"
            "ts for that source were EXTENDED, not replaced: it split wrapped markdown bullets at the p"
            "hysical newline (candidates starting mid-sentence) and had no section scoping (round-histo"
            "ry prose arrived as durable repo knowledge). Added _doc_blocks + sections=, and made a nam"
            "ed section imply the signal filter, because the highest-value note in the real README carr"
            "ies no must/should/never token. (c) base branch -> FOUND EXISTING at provision.BASE_BRANCH"
            "_OVERRIDES, so the SEED now reads that constant instead of repeating the branch name; a ma"
            "tching pair of literals would drift. WHAT WAS WRONG, measured live during a repo-audit run"
            ": the seeded summary said Trend 'cuts from phase-3, not the default branch' while phase-3 "
            "IS that repo's default branch, so a reader went looking for a `main` that does not exist; "
            "and every seeded gotcha carried a task_types list that hid it from review/audit consults ("
            "308 chars for review vs 627 for implement). Both fixed. Seeded invariants now carry NO sco"
            "pe at all, scope_audit() reports scoped-vs-invariant-scoped in one place, and the selftest"
            " fails if a SEED invariant is re-scoped. A v1->v2 registry migration was required because "
            "the SEED is only ever written when the registry file is ABSENT, so a code-only fix would h"
            "ave left every running instance still reading the wrong line.\n\n2026-12-12 OWNER DECISION ("
            "Tim, AskUserQuestion, option A 'Keep, mine rules', from the concept-first assessment capab"
            "ility-assessment-repo-playbook.md): keep injection on (no flag change); no lane-hook arm o"
            "n stranske/Workflows, whose AGENTS.md already carries the orch-playbook block so a hold ar"
            "m is no control (lane_hooks.PLAYBOOK_ARMLESS_REPOS, #1751); the value-chain row counts inv"
            "ocations from the dispatcher's per-run record routing_metadata.repo_playbook, not the tick"
            "-gated heartbeat (#1751; 2026-12-12 15:40Z: 22 covered dispatches since the record began, "
            "14 injected, 7 hold arms, 0 non-held without the block). Content source restarts as failur"
            "e-mined, signature-scored rules with no human approval. dedup 2026-12-12 (concept search: "
            "mine, recurring failure, signature, autofix, suggest_from, cluster, pattern_miner, capabil"
            "ity_compiler): repo_knowledge.suggest_from_pr_comments/_review_payload/_snapshot cluster c"
            "omment TEXT but have no caller and no per-PR recurrence count; pattern_miner mines success"
            "ful completion episodes and emits no playbooks; capability_compiler.compile_playbook_capab"
            "ility needs durable-SUCCESS subjects. None reads failure signatures, so playbook_miner.py "
            "is new and reuses repo_knowledge's similarity, signal and cluster helpers; it writes only "
            "candidates ($ORCH_STATE_DIR/playbook-miner/candidates.json) with provenance, counterexampl"
            "es, a 60-day TTL and a tombstone, and never edits the registry. GATE 0 (pre-registered 202"
            "6-12-12 in CHECKPOINT-restart-playbook.md before any output: >=5 convention-class signatur"
            "es each on >=3 distinct agent PRs spanning >=3 days, 90 days, 16 repos): PASS, 23 counted "
            "(autofix 9, CI lint/format/type 14) in 9 repos, 11 meeting the 30-day admission rule; 750 "
            "agent PRs of 1,948 PRs in the 10 repos read; Workflows, Orchestrator, Doc-Lineage, Ready, "
            "trip-planner and Deliverable-Render unread (the first full read drained the account's Grap"
            "hQL budget, so the miner now stops at PLAYBOOK_MINER_BUDGET_FLOOR); signatures are per rep"
            "o, so unread repos can only add. Review-thread (484) and closer-reason (32) clusters: 0 re"
            "curred. Next: the signature-scored replay trial PBM-1 (pending-readings 2026-12-10)."
            "\n\n2026-12-12 PBM-1 PASSED (48 replayed pairs format-clean 35 vs 17, sign test p<.0001); "
            "its pre-registered next step, AUTOMATIC ADMISSION, is built. dedup (concept search: admit, "
            "managed rule, install_managed_rule, canary, compile_playbook, synthesis_promotion): "
            "repo_knowledge.install_managed_rule/remove_managed_rule write registry items for the "
            "compiler's durable-SUCCESS canaries (path refs, AGENTS.md export, one ledger row per rule) "
            "- wrong evidence class for failure-mined rules, and an AGENTS.md export would put the rules "
            "in the checkout of the hold arm too; synthesis_promotion maps delivery phases only. So the "
            "gate is EXTENDED in playbook_miner (admitted_rules: counted Gate 0 signature, >=3 agent PRs "
            "in the 30 days before mining, unexpired, compiler text screens, not tombstoned), evaluated "
            "at read time from the candidate file, rendered by repo_knowledge.context_for and recorded "
            "on the run by dispatcher (routing_metadata.repo_playbook.mined {arm, rules}). No registry "
            "write, no second store. Kill switch ORCH_PLAYBOOK_MINED_RULES=0; per-rule rollback "
            "`playbook_miner.py tombstone <rule_id> --reason`; expiry: 60 days after the signature last "
            "recurred, or every mined rule withdrawn when PBM-P1 freezes with no uplift. Production "
            "measure PBM-P1 (pre-registered 2026-12-12T23:07Z, CHECKPOINT-playbook-admission.md): 20% "
            "deterministic per-target hold arm omits the mined section only; outcome first pushed sha "
            "format/lint clean; read `playbook_miner.py production-read` at 160 invoke and 40 hold "
            "judged, one-sided exact Fisher p<.05 (power 0.87 at clean base 0.70 for +20 pts); stop "
            "2027-06-30 prints 'condition never arrived'."
        ),
    },
    "stall-watcher": {
        "downstream_consumer": "redirect_policy.py:decide consumes the classified stall",
    },
    "switch-review": {
        "downstream_consumer": "switch_review.py:raise_questions; switch_review.py:format_report",
    },
}

# Existing-ledger overlays reconcile only rows that are already present.  Unlike
# KNOWN_GATES and status-bearing KNOWN_DECLARATIONS entries, they never seed a
# capability or supply lifecycle credit on a fresh runtime.
KNOWN_EXISTING_DECLARATIONS: dict[str, dict[str, Any]] = {
    "offload": {
        "downstream_consumer": (
            "roles.py:run_prompt_agent; roles.py:run_adjudicator_agent consume backend output; "
            "feedback.py:record_role_run binds the consuming role to its backend run"
        ),
        "notes": (
            "source599 declaration drain: offload already exists in the live ledger; "
            "its role consumers and run binding already exist. Reconcile only the consumer "
            "declaration; do not register a capability, promote lifecycle or grant acting credit. "
            "Issue671 dedup: dispatcher.delegate, advisory offload and Brain feedback already "
            "exist; extend that dispatch path with terminal-writer exact-head review and "
            "bounded same-agent repair, not a second role, model registry or capability. "
            "Concept search, dormancy inventory and improvement-log review found no existing "
            "bounded post-delegate review/redispatch consumer. No activation credit claimed."
        ),
    },
}


# Reviewed production retirements apply to existing rows and preserve their history.
DECLARED_RETIREMENTS = {
    "capability:reference-sync-hygiene-test-gate": {
        "reason": (
            "The Health 69 artifact bridge repeatedly rejected producer changes and had "
            "no acting consumer. Sync-core classifies generated sync PRs."
        ),
        "evidence_ref": "github-actions:stranske/Workflows:45245061934:1",
    },
    # Owner decisions of 2026-11-28, from the concept-first briefs of that day. Restore (NOT a full
    # revert, which would also remove `_reseed_revived_gate`): delete the row's entry here, re-arm its
    # switch, then revive it with a recorded
    # `capabilities.py transition --name <id> --to observed --reason ... --evidence-ref ...`. For a
    # gate row that re-seeds the expiry and `next_transition` a live gate needs; none of these rows
    # can be renewed, by hand or on a timer. Steps: ARCHITECTURE.md, RedirectAgent note.
    "role-redirect": {
        "reason": (
            "Owner decision 2026-11-28: in 90 days the role was called on 1 of 26 real stalls "
            "(589 of its 591 runs judged lanes that were not stalled), produced 0 usable proposals "
            "on a real stall and was acted on 0 times; closer-core and opener-core already "
            "re-brief and rotate stalled agents. The watch sweep stays as the demand record."
        ),
        "evidence_ref": "owner-decision:2026-11-28:role-redirect",
    },
    "redirect-apply-bootstrap": {
        "reason": (
            "Owner decision 2026-11-28 (its expiry had retired it on 2026-11-19): it never "
            "authorised a plan (591 of 591 apply records refused) and has had 0 current "
            "candidates since 2026-10-02. orchestrate.sh no longer arms it."
        ),
        "evidence_ref": "owner-decision:2026-11-28:redirect-apply-bootstrap",
    },
    "role-decomposer": {
        "reason": (
            "Owner decision 2026-11-28: its dispatch matcher needs task_type=epic, which no lane "
            "produces (0 matches in 2,003 selector events, ~30 no-op events a day); 0 lane "
            "invocations and 0 acted on. Issue size moves first-pass success ~10 points only at "
            "9+ tasks, and closer-core's reactive split delivered 14 of 14 of those chains."
        ),
        "evidence_ref": "owner-decision:2026-11-28:role-decomposer",
    },
    "role-prompt": {
        "reason": (
            "Owner decision 2026-11-28, by the pre-committed replay test: on the 31 hard cases the "
            "role's bodies passed the fleet validator first try 8/31 (18/31 with its JSON parser "
            "fixed) against a bar of 22/31, and lost 656 facts against the opener's 314. The "
            "uploader allows whitespace changes only and rejected all 8 role bodies on 11-21; the "
            "dispatch hook never matched an opener start."
        ),
        "evidence_ref": "owner-decision:2026-11-28:role-prompt",
    },
    # Owner decision 2026-12-13 (AskUserQuestion, concept-first brief): one code path credited two
    # rows; the registry write it stood for (`feature_scan --apply`) is held since 2026-08-21, nothing
    # else writes the registry, and its dedup role is delivered by feature-scan -> admission preflight
    # (#1715). Restore: delete this entry, restore the feature_scan/features heartbeats, transition.
    "feature-reflection-cli": {
        "reason": (
            "Owner decision 2026-12-13: folded into feature-scan. Value chain demand 113; "
            "invocation 79 (feature_scan's own heartbeat, shared); usable 0 by construction "
            "(apply_scan held since 2026-08-21); the dedup lead reaches builders through "
            "feature-scan -> capability_admission --preflight (#1715); registry maturity has no "
            "deciding reader."
        ),
        "evidence_ref": "owner-decision:2026-12-13:feature-reflection-cli",
    },
    # Owner decisions 2026-12-20 (AskUserQuestion, value-chain briefs from the 2026-12-20 capability
    # review): both rows had been retired only by their expiry ("expiry reached; safe default").
    # Restore: delete the entry, lift the cadence row's `retired` field, then an evidenced transition.
    "issue-readiness": {
        "reason": (
            "Owner decision 2026-12-20: confirmed the expiry retirement (2026-11-10). It labels "
            "issues for this tool's own dispatch lane, off (ORCH_DISPATCH_LANE) since 2026-09-03; "
            "its cadence step has been retired since 2026-09-15 and last ran 2026-10-17, so demand "
            "in its own situation is 0. Fleet readiness is opener-core's judge (631 starts in 90 d)."
        ),
        "evidence_ref": "owner-decision:2026-12-20:issue-readiness",
    },
    "rail-exercise-cadence": {
        "reason": (
            "Owner decision 2026-12-20: the 49 hermetic rail contracts moved into CI "
            "(tests/test_rail_contracts.py), so a broken contract fails the PR that broke it; the "
            "weekly tick step is retired. Its weekly run failed 9 weeks in a row (2026-10-17 to "
            "2026-12-13, 4-5 contracts red) with nothing acting on it, while CI ran 1 of the 49."
        ),
        "evidence_ref": "owner-decision:2026-12-20:rail-exercise-cadence",
    },
    # Owner decision 2026-12-22 (AskUserQuestion, "Replay offline first": keep it if it wins by 3+
    # points with the 95% range above zero, otherwise random picks and retire). Restore: delete this
    # entry, set ORCH_EXPLORATION_MODE=balanced here and in the lane controller, then an evidenced
    # transition.
    "thompson-hybrid-routing": {
        "reason": (
            "Owner decision 2026-12-22, by the pre-agreed replay rule: scoring the 63 real "
            "exploration picks since 2026-12-07 on 596 graded local runs, thompson-hybrid's picks "
            "are worth 60.5% durable against epsilon-greedy's 62.3%, -1.8 points (95% range -8.7 "
            "to +5.7), against a bar of +3 with the range above zero. With every seat assumed free "
            "the router's own draw code gives +5.8 (-5.0 to +17.6), also short of the bar. The live "
            "trial had 9 and 5 graded draws against a bar of 100 an arm."
        ),
        "evidence_ref": "owner-decision:2026-12-22:thompson-hybrid-routing",
    },
    # Owner decision 2026-12-23 (AskUserQuestion, "Retire both"). range_lane_rollout.py stays as the
    # library campaign_trial launches codemod campaigns through; those runs credit codemod-campaign.
    # Restore: delete the entry, set the row's switch to 1 in orchestrate.sh (that also lifts the
    # cadence row's `retired`), then an evidenced transition.
    "range-lane-rollout": {
        "reason": (
            "Owner decision 2026-12-23: its own slot launched 0 jobs in 90 days and 220 checks since "
            "2026-12-13 found nothing. Of 69 issues that waited since 2026-11-22 none is recorded as "
            "range-typed (6 untyped), the median wait was 21 minutes, and the wait was for an agent "
            "seat this slot shares. Its one launch was the codemod-campaign trial's."
        ),
        "evidence_ref": "owner-decision:2026-12-23:range-lane-rollout",
    },
    "evidence-acquisition": {
        "reason": (
            "Owner decision 2026-12-23: it routed 0 work ever. Something was feedable on 6 days "
            "(2026-12-07 to 12-12) and never matched; its only consumer was range-lane-rollout, "
            "retired with it."
        ),
        "evidence_ref": "owner-decision:2026-12-23:evidence-acquisition",
    },
    # Owner decision 2026-12-23 (AskUserQuestion). ONLY the ordering of offers is retired: the scores,
    # their reports, `trigger`/`useful`/`decline` and the binding detection keep running and are no
    # longer credited here. Restore: delete the entry (`capability_propensity.ordering_retired` reads
    # it), then an evidenced transition. Worth restoring when some step must pick only SOME offers.
    "capability-propensity": {
        "reason": (
            "Owner decision 2026-12-23: the order it sets has no reader. Of 139 consults that "
            "recorded an order since 2026-12-21, 137 were lane hooks or the tick, which evaluate "
            "every offer; it moved the first entry in 30 of 137, 3 of those were then triggered "
            "(as they would have been at any rank) and 0 reached an outcome."
        ),
        "evidence_ref": "owner-decision:2026-12-23:capability-propensity",
    },
    # Owner decision 2026-12-23 (AskUserQuestion). epic_lane.py and lane_hooks.epic_block stay.
    # Restore: delete the entry, bind it again at `opener:start` (capability_advisor.SURFACE_BINDINGS),
    # then an evidenced transition. Its per-case bar (lane_hooks.PER_CASE_BAR) is read only when bound.
    "epic-decomposition": {
        "reason": (
            "Owner decision 2026-12-23: 24 epic-sized issues in 90 days, 17 of them coverage "
            "rounds, and 1 since its hook went live on 2026-12-06. They land without it: all 24 "
            "closed, 20 through a merged PR, and all 13 with a closer verdict were met, against "
            "670 of 874 other issues. Its one plan was followed and its PR closed unmerged."
        ),
        "evidence_ref": "owner-decision:2026-12-23:epic-decomposition",
    },
    # Owner decision 2026-12-30 (AskUserQuestion). `runtime_ac_gate.retired` reads this entry, and every
    # automatic run of an issue's named tests asks it: the merge gate, the pre-merge check, the keepalive
    # shadow runs and the post-merge recheck. NOT retired: `recheck_merged` itself, which
    # deliberate-break-verifier (break_premerge) and the supervisor's closure check call directly.
    # Restore: delete the entry, set ORCH_RUN_RUNTIME_AC back to 1 in orchestrate.sh, bind it again at
    # `closer:repair` and `closer:salvage` (capability_advisor.SURFACE_BINDINGS), then an evidenced transition.
    "runtime-ac-checks": {
        "reason": (
            "Owner decision 2026-12-30: demand 1290; usable 117; acted_on 2; success 1 (review of "
            "2026-12-27). Its repair hint did not help: 145 of 165 repairs succeeded with it and 51 "
            "of 54 without. The pre-merge check had already been switched off on 2026-12-16."
        ),
        "evidence_ref": "owner-decision:2026-12-30:runtime-ac-checks",
    },
    # Owner decision 2026-12-25 (AskUserQuestion). Only the planner is retired: experiment_producer keeps
    # using research_scheduler's capacity and starved-cell helpers. Restore: delete the entry
    # (`tick.research_planner_retired` reads it), bind it again at `tick:experiments`, then an
    # evidenced transition. Bring it back to the owner if mechanical/muse or review/muse is still
    # below PRIOR_STRENGTH observations on 2027-01-31.
    "research-scheduler": {
        "reason": (
            "Owner decision 2026-12-25: experiment_producer replaced it on 2026-10-18 and launched "
            "all 43 experiments of the last 60 days, which this row was credited with. It planned "
            "only while the producer was switched off. Of the 4 routed cells short of evidence, "
            "ordinary work took mechanical/muse to 7 of 8 and review/muse to 6 of 8, and the "
            "producer already seats a starved agent first."
        ),
        "evidence_ref": "owner-decision:2026-12-25:research-scheduler",
    },
}


def _status_set_by_transition(cap: dict[str, Any]) -> bool:
    """Whether a lifecycle TRANSITION, rather than a declaration, set this row's current status.

    The row's LATEST status-setting event decides. A `transition` is a lifecycle decision recorded
    with its evidence: the causal reconciler's promotions, `transition()`, `start_canary`, the
    expiry timeout. Registration (`gate_registered`, `migrated`) and reconciliation moving `status`
    (`declaration_reconciled`, with `from`/`to` or with `status` among its `changed_fields`) are
    the declaration's own placements. A status no event explains, typed into the ledger by hand,
    is nobody's decision, so nothing protects it from the declaration.
    """
    for event in reversed(cap.get("event_history") or []):
        kind = event.get("type")
        if kind == "transition":
            return event.get("to") == cap.get("status")
        if kind in ("gate_registered", "migrated", DECLARED_ROW_EVENT):
            return False
        if kind == "declaration_reconciled" and (
            "to" in event or "status" in (event.get("changed_fields") or [])
        ):
            return False
    return False


def _status_rank(status: Any) -> int:
    """A status's place on the lifecycle ladder; an unknown status ranks below every real one."""
    return CANONICAL_STATES.index(status) if status in CANONICAL_STATES else -1


def _reconcile_known_declarations(capabilities: dict[str, dict[str, Any]], now: int) -> bool:
    """Refresh contract fields when code declarations evolve.

    The ledger must preserve accumulated evidence, but leaving old matcher,
    gate, or consumer text in place makes a newly wired feature look dormant.
    Reconciliation therefore updates declaration-owned fields and records the
    change without inventing match, invocation or outcome evidence. A reviewed
    retirement declaration can retire a live row. Ordinary declaration fields
    preserve active, retired, superseded and lifecycle-evidenced status.
    """
    changed = False
    # `status` IS DECLARATION-OWNED BUT LIFECYCLE-GUARDED, so this loop skips it and the block below
    # owns it. PR #207 (2026-09-03) put `status` into DECLARATION_FIELDS so a KNOWN_DECLARATIONS row
    # could declare one, and from then this loop rewrote the status of every declared row on every
    # load. A retirement was undone by the next writing load, every `load_declared` reader saw the
    # retired row as live, an expired row was re-retired in the same call (two events and a full
    # rewrite per load), and the guard below was dead code.
    declaration_fields = tuple(field for field in DECLARATION_FIELDS if field != "status")
    # Gates, seedable declarations, and existing-row overlays share reconciliation.  The overlay
    # table deliberately stays out of fresh-ledger seeding below.
    for name, gate in {
        **KNOWN_GATES,
        **KNOWN_DECLARATIONS,
        **KNOWN_EXISTING_DECLARATIONS,
    }.items():
        cap = capabilities.get(name)
        if cap is None:
            continue
        changed_fields = []
        # Replacing a reviewed-absent consumer must also remove its old diagnostic. Only a
        # declaration that owns the consumer may clear it; explicit True/False values still win.
        if (
            "downstream_consumer" in gate
            and "consumer_missing" not in gate
            and "consumer_missing" in cap
        ):
            cap.pop("consumer_missing")
            changed_fields.append("consumer_missing")
        for field in declaration_fields:
            if field in gate and cap.get(field) != gate[field]:
                cap[field] = json.loads(json.dumps(gate[field]))
                changed_fields.append(field)
        # A DECLARED STATUS IS A FLOOR, NOT THE ROW'S STATUS. A live row BELOW it is lifted to it:
        # registration seeding a row, a declaration raised in code (`redirect-apply-bootstrap`
        # armed to `canary` on 2026-08-21), a row revived out of `retired`. A row ABOVE it belongs
        # to whatever put it there. A lifecycle transition is measured or decided evidence, so its
        # status stands. A status only a declaration placed follows the declaration down, as
        # `live-keepalive-supervisor` did when its declaration was corrected to `wired` (2026-07-10).
        #
        # Until this rule, every live non-active row was moved TO its declared status, and the
        # causal reconciler's promotions are moves past it. `role-triage` went shadow -> exercised
        # ("joined consumed outcome observed") 26 times from 2026-09-01 to 09-25 and the next writing
        # load reset it to `shadow` each time: two events and a full ledger rewrite a day, no
        # declared row could ever read `exercised`, and `capability_lifecycle.start_canary`, which
        # accepts only `exercised`, could never be reached from one.
        #
        # A transition that takes a row BELOW its declaration is lifted back on the next load. To
        # hold a row below its declared status, lower the declaration: like every other field here,
        # it is reviewed in a diff.
        declared_status = gate.get("status")
        status = cap.get("status")
        below = _status_rank(status) < _status_rank(declared_status)
        if (
            declared_status
            and status != declared_status
            and status not in {"active", *NOT_LIVE_STATES}
            and (below or not _status_set_by_transition(cap))
        ):
            cap["status"] = declared_status
            changed_fields.append("status")
            cap.setdefault("event_history", []).append(
                {
                    "timestamp": now,
                    "type": "declaration_reconciled",
                    "from": status,
                    "to": declared_status,
                    "reason": (
                        "below the declared status"
                        if below
                        else "placed by a declaration, not a lifecycle transition"
                    ),
                    "activation_inferred": False,
                }
            )
        if changed_fields:
            cap.setdefault("event_history", []).append(
                {
                    "timestamp": now,
                    "type": "declaration_reconciled",
                    "changed_fields": sorted(set(changed_fields)),
                    "activation_inferred": False,
                }
            )
            changed = True
    for name, retirement in DECLARED_RETIREMENTS.items():
        cap = capabilities.get(name)
        if cap is None:
            continue
        if cap["status"] not in NOT_LIVE_STATES:
            _transition_in_place(cap, "retired", timestamp=now, **retirement)
            changed = True
        elif expiry_retirement(cap) is not None:
            # A row its EXPIRY retired is still renewable (`renew`, `auto_renew_on_outcomes`) and
            # still measured by the monitor's include_expired view. A reviewed retirement is a
            # decision, so record it as one: the row's latest transition then carries evidence,
            # `expiry_retirement` answers None, and nothing revives it on a timer. Idempotent: the
            # next load sees the decision and does nothing.
            cap.setdefault("event_history", []).append(
                {
                    "timestamp": now,
                    "type": "transition",
                    "from": "retired",
                    "to": "retired",
                    "reason": retirement["reason"],
                    "evidence_refs": [retirement["evidence_ref"]],
                }
            )
            changed = True
    return changed


# The event a writing load records on a `KNOWN_DECLARATIONS` row it registers; a seeded gate row
# keeps `gate_registered`. Both are a DECLARATION's placement, never a lifecycle decision
# (`_status_set_by_transition`), and both say `activation_inferred: False`.
DECLARED_ROW_EVENT = "declaration_registered"
# The statuses a declaration may register a row at. Never `active`: that needs the producer,
# consumer, outcome, expiry, kill-switch and rollback evidence `validate_capability` checks, which
# no declaration carries. Never a not-live status, which would register a row nothing can use.
SEEDABLE_STATES = frozenset(CANONICAL_STATES) - {"active"} - NOT_LIVE_STATES


def declared_row_ids() -> list[str]:
    """Every capability this tree registers BY ITSELF: the rows a writing load seeds when absent.

    Each `KNOWN_GATES` entry, and each `KNOWN_DECLARATIONS` entry that declares a `status`. ONE
    definition, read by the seeding below, by `env_prereq.ledger_rows_absent` (which names such a
    row's absence as drainable rather than as history) and by verify.py's `declared:` line.
    """
    return sorted(
        {*KNOWN_GATES, *(name for name, row in KNOWN_DECLARATIONS.items() if "status" in row)}
    )


def missing_declared_rows(capabilities: Mapping[str, Any]) -> list[str]:
    """The rows this tree registers by itself that `capabilities` lacks, sorted. Pure.

    A retired or superseded row is PRESENT: seeding only ever adds a row, and a retirement is a
    lifecycle decision a re-registration must not undo.
    """
    return [name for name in declared_row_ids() if name not in capabilities]


def _preflight_runs_for(name: str) -> int | None:
    """CLI preflight runs on record for `name`; None when the record cannot be read."""
    try:
        import capability_admission  # lazy: it imports this module at load

        return capability_admission.preflight_run_count(name)
    except Exception:  # noqa: BLE001 - registration must never fail on its own bookkeeping
        return None


def _seed_declared_rows(capabilities: dict[str, dict[str, Any]], now: int) -> list[str]:
    """Register, in place, every row this tree declares and the ledger lacks; return those ids.

    THE DRAIN FOR A NEWLY DECLARED ROW, on every writing load. An active tick's first command
    (`capabilities.py --json validate`) is one, and `scripts/verify_before_sync.sh` makes one on its
    scratch copy of the ledger before judging a sync (`seed_declared`). So a tree that declares a
    row registers it on its first tick, and the verdict on deploying that tree judges the ledger the
    tree will produce, not the one it has not reached yet.

    A gate gets its gate machinery, as it always has. A declaration gets exactly what
    `register(name, KNOWN_DECLARATIONS[name])` writes, plus the event saying who registered it.
    Neither is ever `active`: a declared status outside SEEDABLE_STATES is left unseeded, so
    `missing_declared_rows` keeps naming it and `seed_declared` fails loudly, rather than marking a
    capability active from code existence. An existing row is never touched.
    """
    seeded: list[str] = []
    for name in missing_declared_rows(capabilities):
        declared = KNOWN_GATES[name] if name in KNOWN_GATES else KNOWN_DECLARATIONS[name]
        if declared.get("status", "observed") not in SEEDABLE_STATES:
            continue
        cap = _blank_capability(name)
        cap.update(json.loads(json.dumps(declared)))
        event = DECLARED_ROW_EVENT
        if name in KNOWN_GATES:
            event = "gate_registered"
            expiry = now + GATED_TTL_DAYS * 86400
            cap.update(
                {
                    "expiry": expiry,
                    "activation_deadline": expiry,
                    "next_transition": "retired",
                    "kill_switch": "restore documented default-off gate",
                    "rollback": {
                        "transition": "retired",
                        "reason": "gate evidence expired or regressed",
                    },
                }
            )
        cap["event_history"].append(
            {
                "timestamp": now,
                "type": event,
                "source": "code declaration reconciliation",
                "activation_inferred": False,
                # Whether `capability_admission --preflight` ran for this row (CLAUDE.md §0).
                # None: the record could not be read, which is unknown, never "did not run".
                "preflight_runs": _preflight_runs_for(name),
            }
        )
        capabilities[name] = cap
        seeded.append(name)
    return seeded


def declaration_write_refusal(path: Path) -> str | None:
    """Why this tree may not write its declarations into `path`, or None when it may.

    ONLY THE DEPLOYED COPY DECLARES INTO THE MACHINE'S LIVE LEDGER. Any writing load from any
    checkout used to: on 2026-12-24 a `--selftest` run in an unmerged branch retired two rows in
    production 13 hours before the code that retires them was merged, and on 2026-12-20 a writer
    running older code rewrote a retired row's status, which stopped twelve hourly ticks. A checkout
    still SEES its own declarations (`load` returns them reconciled); it does not store them.

    Nothing waits on this: the deployed copy's next writing load, which every active tick makes
    first, stores whatever was merged. A private ledger (tests, verify.py, a scratch mirror) is
    never refused, nor is a machine with no deployed copy. `register`, `transition` and `renew` are
    deliberate acts on one named row and are not affected.
    """
    codex = Path.home() / ".codex"
    if os.path.realpath(path) != os.path.realpath(codex / "orchestrator" / "capabilities.json"):
        return None
    if not (codex / "orchestrator-mirror").exists():
        return None
    import env_prereq  # lazy: it imports this module

    if env_prereq.exec_mirror_shape() is not None:
        return None
    return (
        "only the deployed copy writes declarations into the live ledger; "
        f"{paths.MODULE_DIR} is a checkout"
    )


def load(path: Path = REG, *, create: bool = True) -> dict[str, dict[str, Any]]:
    if not create:
        # RAW rows, exactly as they sit on disk: declaration-owned fields (matcher, status,
        # gate_reason, gate_blocks_execution, flags_defaults, ...) are NOT reconciled here.
        # If you are about to assert on OR REPORT one of those, use `load_declared` instead —
        # see the 2026-08-21 incidents recorded in its docstring (a test) and at `summary` (a
        # report; the same race, and there it decides a dry_seam_audit gate).
        #
        # The lock covers the READ only. A writer replaces the file atomically, so the bytes
        # read here are one complete ledger whichever side of a write they land on, and parsing
        # them needs no lock. Parsing inside it held every other reader and writer for the whole
        # parse, which is how a reader came to queue behind the tick for seconds at a time.
        # The lock is SHARED: readers no longer wait for one another, only for a writer. It is
        # kept at all so a read that arrives mid-write waits for the result rather than reading
        # the version that write is about to replace (see `_locked`).
        with _locked(path, shared=True):
            raw = path.read_bytes() if path.exists() else None
        if raw is None:
            return {}
        return _parse_ledger_cached(path, raw)["capabilities"]
    with _locked(path):
        if not path.exists():
            features, source_evidence = _feature_snapshot(FEATURES_REG)
            now = _now()
            capabilities: dict[str, dict[str, Any]] = {}
            for name, feature in features.items():
                cap = _blank_capability(name)
                cap["status"] = "generated" if feature.get("maturity") == "hardened" else "observed"
                cap["entrypoint"] = feature.get("module")
                cap["event_history"].append(
                    {
                        "timestamp": now,
                        "type": "migrated",
                        "activation_inferred": False,
                        "legacy_maturity": feature.get("maturity"),
                        **source_evidence,
                    }
                )
                capabilities[name] = cap
            expiry = now + GATED_TTL_DAYS * 86400
            for name, gate in KNOWN_GATES.items():
                cap = capabilities.setdefault(name, _blank_capability(name))
                cap.update(gate)
                cap.update(
                    {
                        "expiry": expiry,
                        "activation_deadline": expiry,
                        "next_transition": "retired",
                        "kill_switch": "restore documented default-off gate",
                        "rollback": {
                            "transition": "retired",
                            "reason": "gate evidence expired or regressed",
                        },
                    }
                )
                cap["event_history"].append(
                    {
                        "timestamp": now,
                        "type": "gate_registered",
                        "activation_inferred": False,
                        "preflight_runs": _preflight_runs_for(name),
                    }
                )
            if declaration_write_refusal(path):
                # The first ledger is all declarations, so a checkout leaves creating it to the
                # deployed copy and works on this view.
                _seed_declared_rows(capabilities, now)
                _reconcile_known_declarations(capabilities, now)
                return capabilities
            _write_ledger_unlocked(path, capabilities)
        ledger = _parse_ledger_cached(path, path.read_bytes())
        capabilities = ledger["capabilities"]
        now = _now()
        # Code upgrades may introduce a capability after the local ledger already
        # exists. Register missing declarations conservatively without overwriting
        # accumulated lifecycle state or evidence on existing records.
        declarations_added = bool(_seed_declared_rows(capabilities, now))
        declarations_reconciled = _reconcile_known_declarations(capabilities, now)
        if (declarations_added or declarations_reconciled) and declaration_write_refusal(path):
            # The caller gets this tree's view; the file gets only the rows' own expiries.
            stored = _parse_ledger_cached(path, path.read_bytes())["capabilities"]
            if _expire_in_place(stored, now):
                _write_ledger_unlocked(path, stored)
            _expire_in_place(capabilities, now)
            return json.loads(json.dumps(capabilities))
        if _expire_in_place(capabilities, now) or declarations_added or declarations_reconciled:
            _write_ledger_unlocked(path, capabilities)
        return json.loads(json.dumps(capabilities))


def load_declared(path: Path = REG) -> dict[str, dict[str, Any]]:
    """The ledger as the system will see it AFTER declaration reconciliation — WITHOUT writing it.

    WHY THIS EXISTS. `load(create=False)` returns rows exactly as they sit on disk, but
    declaration-owned fields (`matcher`, `status`, `gate_reason`, `gate_blocks_execution`,
    `flags_defaults`, ...) are brought up to date only by a `load()` that RECONCILES — that is, by a
    different call, possibly in a different process. A `create=False` reader therefore lands on
    whichever side of that write it happens to race, and nothing in its result says which side it
    got.

    That is not hypothetical. On 2026-08-21 `test_evidence_gate_kind_is_not_blanket_observer` failed
    once inside a `verify.py` run and passed on every re-run: `live-keepalive-supervisor`'s matcher
    was still the old `{"kind": "evidence_gate"}` on disk, and reconciliation rewrote it to
    `tick_phase` at 08:07:28 — mid-suite, driven by an unrelated edit to this module's
    `KNOWN_GATES`. The row's own `declaration_reconciled` event records the write. Both exposed
    tests were the only live-ledger readers that passed `create=False`; every other one already used
    the reconciling `load()` and was immune.

    So: a reader that asserts on a declaration-owned field must reconcile FIRST, and a reader that
    must not mutate shared state — a test, a report — cannot use the writing `load()` to do it.
    This reconciles the in-memory copy and writes NOTHING. Reconciliation events land on the copy,
    exactly as the writing path would record them, and never reach disk.
    """
    capabilities = load(path, create=False)
    _reconcile_known_declarations(capabilities, _now())
    return capabilities


def persisted_snapshot(path: Path = REG) -> dict[str, dict[str, Any]]:
    """Return the raw persisted capabilities from the latest cached read of `path` without writing."""
    if not path.exists():
        return {}
    hit = _READ_CACHE.get(os.path.abspath(path))
    if hit is not None:
        return _checked_ledger(marshal.loads(hit[1]))["capabilities"]
    return load(path, create=False)


def seed_declared(path: Path = REG) -> dict[str, Any]:
    """Make the WRITING load on `path` and report which declared rows it registered.

    It is the load an active tick's first command makes (`validate_ledger`), so this does to the
    ledger what the deployed tree does before anything else runs. `scripts/verify_before_sync.sh`
    runs it on its scratch copy so the verdict judges that ledger. `missing` names a declared row
    still absent afterwards, which only a declaration outside SEEDABLE_STATES can leave.
    """
    before = set(missing_declared_rows(load(path, create=False)))
    load(path, create=True)
    missing = missing_declared_rows(load(path, create=False))
    return {
        "path": str(path),
        "declared": len(declared_row_ids()),
        "seeded": sorted(before - set(missing)),
        "missing": missing,
        "refused": declaration_write_refusal(path) if missing else None,
    }


def format_seed_report(report: dict[str, Any]) -> str:
    """One line for `seed_declared`: what was absent, what is registered now, what is not. Pure."""
    total, path = report["declared"], report["path"]
    if report.get("refused"):
        return f"declared rows: NOT SEEDED {', '.join(report['missing'])} in {path}: {report['refused']}"
    if report["missing"]:
        return (
            f"declared rows: NOT SEEDED {', '.join(report['missing'])} in {path}: a declared "
            f"status outside {sorted(SEEDABLE_STATES)} is never registered by a load"
        )
    if report["seeded"]:
        return (
            f"declared rows: seeded {len(report['seeded'])} of the {total} this tree declares "
            f"into {path} ({', '.join(report['seeded'])}), as the deployed code's first writing "
            f"load registers them; none is active"
        )
    return f"declared rows: none seeded, {path} already holds all {total} this tree declares"


def save(capabilities: dict[str, dict[str, Any]], path: Path = REG) -> None:
    for capability_id, cap in capabilities.items():
        if cap.get("capability_id") != capability_id:
            raise AssertionError(
                f"capability key/id mismatch: {capability_id!r} != {cap.get('capability_id')!r}"
            )
        validate_capability(cap)
    with _locked(path):
        _write_ledger_unlocked(path, capabilities)


def validate_capability(cap: dict[str, Any], *, now: int | None = None) -> None:
    missing = [field for field in REQUIRED_FIELDS if field not in cap]
    if missing:
        raise AssertionError(f"capability missing required fields: {', '.join(missing)}")
    status = cap.get("status")
    if status not in CANONICAL_STATES:
        raise AssertionError(f"capability has invalid status: {status}")
    if cap.get("schema_version") != SCHEMA_VERSION:
        raise AssertionError("capability has unsupported schema_version")
    # `gate_criteria` feeds gate_policy(), which does dict(...) on it. A string passes every other
    # check here but raises inside `capabilities usage` / the daily cadence step, so a malformed
    # registration would break the cadence rather than the registration. Reject it at the door.
    criteria = cap.get("gate_criteria")
    if criteria is not None and not isinstance(criteria, dict):
        raise AssertionError(
            f"gate_criteria must be a dict of machine-checkable bounds "
            f"({sorted(GATE_BOUND_KEYS)} and/or 'requires'), got {type(criteria).__name__}; "
            f"put prose in gate_criteria_prose"
        )
    if cap.get("gate_reason") and status not in NOT_LIVE_STATES:
        for field in ("gate_evidence", "evidence_threshold", "expiry", "next_transition"):
            if not cap.get(field):
                raise AssertionError(f"gated capability missing {field}")
    if status != "active":
        return
    required_active = (
        "owner",
        "matcher",
        "entrypoint",
        "trigger_cadence",
        "output_artifact",
        "downstream_consumer",
        "learning_sink",
        "last_match",
        "last_invocation",
        "last_success",
        "expiry",
        "kill_switch",
        "rollback",
    )
    for field in required_active:
        if not cap.get(field):
            raise AssertionError(f"active capability missing {field}")
    if not cap.get("outcome_links"):
        raise AssertionError("active capability missing outcome links")
    probes = cap.get("activation_evidence") or {}
    for probe in ACTIVE_PROBES:
        evidence = probes.get(probe) or {}
        if not evidence.get("passed"):
            raise AssertionError(f"active capability missing passing {probe}")
        if not evidence.get("checked_at"):
            raise AssertionError(f"active capability missing {probe} checked_at")
        if not evidence.get("ref"):
            raise AssertionError(f"active capability missing {probe} evidence ref")
    current = _now() if now is None else now
    if int(cap["expiry"]) <= current:
        raise AssertionError("active capability is expired")


# THE TICK'S FIRST GATE BLOCKS ONLY ON ROWS THAT CAN DISPATCH (2026-12-20). orchestrate.sh aborted the
# whole active tick on ANY invalid row, while its own comment names what it protects: invalid ACTIVE
# declarations, which would manufacture evidence outside their contract. On 2026-12-20 a retired row
# (role-adjudicator) was rewritten to `shadow` by a writer running pre-2026-09-30 code (a
# declaration_reconciled event with `status` among its changed_fields and no from/to event, which
# current code cannot emit). The row then failed "gated capability missing next_transition", and 12
# hourly ticks in a row aborted at their first gate: every cadence stopped for about 13 hours, with
# nothing but an FYI line to say so. An invalid row that cannot dispatch is reported every tick and
# never stops it. Latched-gate answers: 1. a blocking error clears when its row is repaired (a
# transition or a declaration fix); 2. that repair needs no tick; 3. the gate reads the same ledger
# the dispatcher does, once per tick; 4. drained, it prints "blocking 0" beside the non-blocking count.
DISPATCH_BLOCKING_STATES = frozenset({"active", "canary"})
# Only a KNOWN state that cannot dispatch is let through; an unreadable or invented status blocks.
NONBLOCKING_VALIDATION_STATES = frozenset(CANONICAL_STATES) - DISPATCH_BLOCKING_STATES


def validate_ledger(path: Path = REG, *, create: bool = True) -> dict[str, Any]:
    capabilities = load(path, create=create)
    errors: list[dict[str, Any]] = []
    for name, cap in sorted(capabilities.items()):
        try:
            validate_capability(cap)
        except (AssertionError, ValueError, TypeError) as exc:
            status = cap.get("status") if isinstance(cap, dict) else None
            errors.append(
                {
                    "capability_id": name,
                    "error": str(exc),
                    "status": status,
                    # A row whose status cannot be read, or is not a canonical state, is treated as
                    # able to dispatch: unknown is never good news for a gate that stops bad dispatch.
                    "blocking": status not in NONBLOCKING_VALIDATION_STATES,
                }
            )
    blocking = sum(1 for e in errors if e["blocking"])
    return {
        "path": str(path),
        "count": len(capabilities),
        "errors": errors,
        "valid": not errors,
        "blocking_errors": blocking,
        "nonblocking_errors": len(errors) - blocking,
    }


def validation_gate_line(result: dict[str, Any]) -> tuple[bool, str]:
    """(blocks the tick, the line the tick prints) for a validate_ledger result.

    A result with no `blocking_errors` field (written by older code) blocks whenever it is invalid,
    exactly as before."""
    errors = result.get("errors") or []
    if "blocking_errors" not in result:
        return (
            not result.get("valid", False),
            f"capability validation: errors {len(errors)} (blocking unknown)",
        )
    blocking = int(result["blocking_errors"])
    ids = ", ".join(
        f"{e.get('capability_id')} [{e.get('status')}]: {e.get('error')}" for e in errors
    )
    line = f"capability validation: blocking {blocking}, non-blocking {len(errors) - blocking}" + (
        f" ({ids})" if ids else ""
    )
    return blocking > 0, line


def register(capability_id: str, record: dict[str, Any], path: Path = REG) -> None:
    with _locked(path):
        capabilities = _read_ledger_unlocked(path)["capabilities"] if path.exists() else {}
        if capability_id in capabilities:
            raise ValueError(f"capability already registered: {capability_id}")
        cap = {**_blank_capability(capability_id), **record, "capability_id": capability_id}
        validate_capability(cap)
        capabilities[capability_id] = cap
        _write_ledger_unlocked(path, capabilities)


# The live adjudicator's qualification (M2). One set of constants, read by the policy and printed by
# adjudicator_live's weekly line, so the rule and its report cannot drift apart.
ADJUDICATOR_LIVE_MIN_GRADED = 20
# Per truth class: a pool of 21 PASS and 1 FAIL is "two-class" but grades the base rate as surely as
# 20 PASS and 0 FAIL. Measured 2026-12-07: one FAIL-truth grade beside 21 PASS made this policy write
# a retirement at once (agreement 3/22). At 10 per class each class rate has a standard error of at
# most 0.16, so the balanced accuracy below is known to about +/-0.11.
ADJUDICATOR_LIVE_MIN_PER_CLASS = 10
ADJUDICATOR_LIVE_THRESHOLD = 0.75


def adjudicator_live_balanced_accuracy(summary: dict) -> float | None:
    """Mean of specificity (agreement on PASS truth) and sensitivity (agreement on FAIL truth).

    Plain agreement grades the base rate: on the live dispute population (~88% PASS truth) a
    constant reject_blocker agrees ~0.88 and a constant uphold_blocker ~0.12. The balanced
    accuracy of either constant is 0.5. None when a class or its agreement count is missing."""
    try:
        p, f = int(summary["graded_truth_pass"]), int(summary["graded_truth_fail"])
        ap, af = int(summary["agree_truth_pass"]), int(summary["agree_truth_fail"])
    except (KeyError, TypeError, ValueError):
        return None
    if p <= 0 or f <= 0:
        return None
    return (ap / p + af / f) / 2


def adjudicator_live_policy(summary: dict) -> str:
    """M2 qualification uses later-truth grades; a short or lopsided pool never retires the role.

    A pool graded on one truth class grades the base rate, not the judgment: a constant
    `reject_blocker` scores ~0.9 on a mostly-PASS pool. Such a pool neither retires nor
    qualifies, and neither does one with fewer than `ADJUDICATOR_LIVE_MIN_PER_CLASS` grades in
    either class. A qualified pool is judged by balanced accuracy, never by raw agreement.
    A summary without the per-class counts (saved before they existed) cannot decide:
    `unsplit_sample`. Until 2026-12-07 such a summary kept the agreement-only rule, and that is
    how a 20-PASS, 0-FAIL record of 2026-11-22 kept the live arm retired for two weeks.
    """
    graded = summary.get("graded") or 0
    if graded < ADJUDICATOR_LIVE_MIN_GRADED:
        return "insufficient_sample"
    if "graded_truth_pass" not in summary or "graded_truth_fail" not in summary:
        return "unsplit_sample"
    passes, fails = summary["graded_truth_pass"], summary["graded_truth_fail"]
    if not passes or not fails:
        return "one_class_sample"
    if min(passes, fails) < ADJUDICATOR_LIVE_MIN_PER_CLASS:
        return "insufficient_class_sample"
    balanced = adjudicator_live_balanced_accuracy(summary)
    if balanced is None:
        return "unsplit_sample"
    return "retired" if balanced < ADJUDICATOR_LIVE_THRESHOLD else "qualified"


def transition(
    capability_id: str,
    new_state: str,
    *,
    reason: str,
    evidence_refs: list[str] | None = None,
    path: Path = REG,
    timestamp: int | None = None,
) -> None:
    ts = _now() if timestamp is None else timestamp
    with _locked(path):
        capabilities = _read_ledger_unlocked(path)["capabilities"]
        if capability_id not in capabilities:
            raise ValueError(f"unknown capability: {capability_id}")
        cap = capabilities[capability_id]
        old_state = cap["status"]
        if new_state not in TRANSITIONS.get(old_state, set()):
            raise ValueError(f"illegal capability transition: {old_state} -> {new_state}")
        event: dict[str, Any] = {
            "timestamp": ts,
            "type": "transition",
            "from": old_state,
            "to": new_state,
            "reason": reason,
            # Blank or whitespace-only refs are not evidence: dropped here, so `--evidence-ref ""`
            # from the CLI (which calls this) cannot satisfy a rule that requires evidence.
            "evidence_refs": [str(ref).strip() for ref in evidence_refs or [] if str(ref).strip()],
        }
        reseeded = _reseed_revived_gate(cap, old_state, new_state, event, ts)
        if reseeded:
            event["reseeded_gate_fields"] = reseeded
        cap["status"] = new_state
        cap.setdefault("event_history", []).append(event)
        validate_capability(cap, now=ts)
        _write_ledger_unlocked(path, capabilities)


def _reseed_revived_gate(
    cap: dict[str, Any], old_state: str, new_state: str, event: dict[str, Any], ts: int
) -> dict[str, Any]:
    """Give a gate row revived out of a DECIDED retirement the lifecycle fields a live gate needs.

    A live gated row must carry an expiry and a `next_transition` (`validate_capability`). A row its
    expiry retired lost both, and `renew` is its way back. A row retired by a reviewed decision
    (`DECLARED_RETIREMENTS`, which also turns an earlier timeout into a decision) is never renewed,
    on a timer or by hand, so its supported way back is this recorded transition, and it always needs
    evidence for the revival. When a field is missing or the expiry has passed, it re-seeds exactly
    what gate registration seeds (a fresh GATED_TTL_DAYS expiry, an activation deadline with it,
    `next_transition: retired`). A timeout-retired row is left to `renew`, unchanged. Returns the
    fields it set, recorded on the event.
    """
    if old_state != "retired" or new_state in NOT_LIVE_STATES or not cap.get("gate_reason"):
        return {}
    if expiry_retirement(cap) is not None:
        return {}  # retired by its expiry timeout: `renew` restores it, with its own evidence rule
    if not event["evidence_refs"]:
        # Every revival of a decided gate retirement is itself a decision, whatever fields survive.
        raise ValueError(
            "reviving a decision-retired gate row needs at least one evidence ref (--evidence-ref)"
        )
    reseeded: dict[str, Any] = {}
    expiry = cap.get("expiry")
    if not expiry or int(expiry) <= ts:
        reseeded["expiry"] = ts + GATED_TTL_DAYS * 86400
        reseeded["activation_deadline"] = reseeded["expiry"]
    if not cap.get("next_transition"):
        reseeded["next_transition"] = "retired"
    cap.update(reseeded)
    return reseeded


def heartbeat(
    capability_id: str,
    event_type: str,
    *,
    ref: str | None = None,
    metadata: dict[str, Any] | None = None,
    timestamp: int | None = None,
    path: Path | None = None,
    idempotency_key: str | None = None,
) -> bool:
    if event_type not in EVENT_FIELDS:
        raise ValueError(f"invalid capability event type: {event_type}")
    if (
        event_type
        in {
            "output",
            "consumer",
            "failure",
            "outcome",
            "outcome_amendment",
            "offer_amendment",
            "fixture_provenance_amendment",
        }
        and not ref
    ):
        raise ValueError(f"{event_type} heartbeat requires ref")
    ts = _now() if timestamp is None else timestamp
    ledger_path = REG if path is None else path
    with _locked(ledger_path):
        capabilities = _read_ledger_unlocked(ledger_path)["capabilities"]
        if capability_id not in capabilities:
            raise ValueError(f"unknown capability: {capability_id}")
        cap = capabilities[capability_id]
        if idempotency_key and any(
            event.get("idempotency_key") == idempotency_key
            for event in cap.get("event_history") or []
        ):
            return False
        field = EVENT_FIELDS[event_type]
        # Missing PR facts are surface evidence, not a capability offer. Keep the
        # event for propensity accounting without manufacturing matching-work liveness.
        fact_missing = event_type == "match" and (metadata or {}).get("source") == "fact_missing"
        if field and not fact_missing:
            cap[field] = max(int(cap.get(field) or 0), ts)
        if event_type == "outcome" and ref not in cap["outcome_links"]:
            cap["outcome_links"].append(ref)
        event = {"timestamp": ts, "type": event_type}
        if ref:
            event["ref"] = ref
        if metadata:
            event["metadata"] = metadata
        if idempotency_key:
            event["idempotency_key"] = idempotency_key
        cap.setdefault("event_history", []).append(event)
        _write_ledger_unlocked(ledger_path, capabilities)
        return True


def production_heartbeat(
    capability_id: str,
    event_type: str,
    *,
    ref: str | None = None,
    metadata: dict[str, Any] | None = None,
    require_env: bool = True,
) -> bool:
    """Emit strict lifecycle evidence inside the active orchestrator process.

    By default, requires ``ORCH_CAPABILITY_HEARTBEATS=1`` (set by ``orchestrate.sh`` for active
    ticks) so ad-hoc and preview runs never write the live ledger. Confirmed live launch paths
    that execute outside ``orchestrate.sh`` (such as ``campaign_trial.dispatch_range`` inside
    opener-core's round) may pass ``require_env=False`` explicitly.
    """
    if require_env and os.environ.get("ORCH_CAPABILITY_HEARTBEATS") != "1":
        return False
    heartbeat(capability_id, event_type, ref=ref, metadata=metadata)
    return True


def daily_heartbeat(
    capability_id: str,
    event_type: str,
    *,
    ref: str | None = None,
    metadata: dict[str, Any] | None = None,
    path: Path = REG,
) -> bool:
    """A heartbeat for HOT code paths, coalesced to at most one event per capability/type/day.

    `event_history` is append-only and uncapped, and `heartbeat` linear-scans it for the
    idempotency key — so a per-invocation heartbeat on a hot path degrades itself. Measured
    2026-08-09: `record_run` fires ~48×/day and completion events ~120×/day, which would add
    ~17,500 and ~44,000 events per YEAR to a single capability record, each one making the next
    scan and full-ledger rewrite slower.

    Daily coalescing bounds that to ~365 events/year while preserving the signal that actually
    matters for an always-on capability: it ran today. Per-invocation frequency is deliberately
    NOT retained — for something exercised by every recorded run, a count adds nothing that
    `last_invocation` does not already say, and the cost is unbounded growth.

    Returns True only when this is the first such event today. Honours the same production gate as
    `production_heartbeat`, so it is inert outside an active tick.
    """
    if os.environ.get("ORCH_CAPABILITY_HEARTBEATS") != "1":
        return False
    day = time.strftime("%Y-%m-%d", time.gmtime(_now()))
    return heartbeat(
        capability_id,
        event_type,
        ref=ref,
        metadata=metadata,
        path=path,
        idempotency_key=f"daily:{capability_id}:{event_type}:{day}",
    )


def record_probe(
    capability_id: str,
    probe: str,
    *,
    passed: bool,
    ref: str,
    detail: str | None = None,
    timestamp: int | None = None,
    path: Path = REG,
) -> None:
    """Attach auditable activation-probe evidence to a registered capability."""
    if probe not in ACTIVE_PROBES:
        raise ValueError(f"unknown activation probe: {probe}")
    if not ref:
        raise ValueError("activation probe requires an evidence ref")
    ts = _now() if timestamp is None else timestamp
    with _locked(path):
        capabilities = _read_ledger_unlocked(path)["capabilities"]
        if capability_id not in capabilities:
            raise ValueError(f"unknown capability: {capability_id}")
        cap = capabilities[capability_id]
        evidence = {"passed": bool(passed), "checked_at": ts, "ref": ref}
        if detail:
            evidence["detail"] = detail
        cap.setdefault("activation_evidence", {})[probe] = evidence
        cap.setdefault("event_history", []).append(
            {
                "timestamp": ts,
                "type": "activation_probe",
                "probe": probe,
                "passed": bool(passed),
                "ref": ref,
            }
        )
        validate_capability(cap, now=ts)
        _write_ledger_unlocked(path, capabilities)


def sweep(path: Path = REG, *, now: int | None = None) -> list[str]:
    ts = _now() if now is None else now
    with _locked(path):
        if not path.exists():
            return []
        capabilities = _read_ledger_unlocked(path)["capabilities"]
        retired = _expire_in_place(capabilities, ts)
        if retired:
            _write_ledger_unlocked(path, capabilities)
        return retired


def reconcile_all(path: Path = REG, *, now: int | None = None) -> dict[str, Any]:
    """Continuously refresh every immutable compiled version from Brain truth."""
    records = load(path, create=False)
    results, errors = [], []
    for capability_id, cap in sorted(records.items()):
        if not cap.get("capability_version_id"):
            continue
        try:
            results.append(reconcile_causal_lifecycle(capability_id, path=path, timestamp=now))
        except (AssertionError, OSError, ValueError) as exc:
            errors.append({"capability_id": capability_id, "error": str(exc)})
    return {"reconciled": results, "errors": errors, "valid": not errors}


def complete_verified_rollback(
    capability_id: str,
    *,
    rollback_proof: str,
    predecessor: str,
    path: Path = REG,
    timestamp: int | None = None,
) -> dict[str, Any]:
    """Retire only after an external target adapter proves rollback completion."""
    if not rollback_proof.startswith("sha256:"):
        raise ValueError("verified rollback requires a sha256 proof")
    now = _now() if timestamp is None else int(timestamp)
    with _locked(path):
        records = _read_ledger_unlocked(path)["capabilities"]
        cap = records.get(capability_id)
        if cap is None:
            raise ValueError(f"unknown capability: {capability_id}")
        pending = cap.get("rollback_pending") or {}
        if not pending:
            raise ValueError("capability has no pending rollback")
        if cap.get("predecessor") != predecessor or pending.get("predecessor") != predecessor:
            raise AssertionError("regressing canary rollback predecessor drifted")
        predecessor_cap = records.get(predecessor)
        if not predecessor_cap or predecessor_cap.get("status") != "active":
            raise AssertionError("rollback predecessor is not routable")
        if cap.get("status") != "retired":
            _transition_in_place(
                cap,
                "retired",
                reason=str(pending.get("reason") or "verified target rollback"),
                timestamp=now,
                evidence_ref=rollback_proof,
            )
        cap["rollback_result"] = {
            **pending,
            "phase": "verified",
            "rollback_proof": rollback_proof,
            "verified_at": now,
            "predecessor": predecessor,
        }
        cap["rollback_pending"] = None
        cap["next_transition"] = None
        validate_capability(cap, now=now)
        _write_ledger_unlocked(path, records)
        return json.loads(json.dumps(cap))


def attach_owner_question(
    capability_id: str,
    question: dict[str, Any],
    *,
    path: Path = REG,
    timestamp: int | None = None,
) -> dict[str, Any]:
    """Persist the bounded Brain question on the lifecycle record."""
    if not question.get("question_id") or question.get("status") not in {
        "open",
        "answered",
        "expired_default",
    }:
        raise ValueError("invalid owner-question reference")
    now = _now() if timestamp is None else int(timestamp)
    with _locked(path):
        records = _read_ledger_unlocked(path)["capabilities"]
        cap = records.get(capability_id)
        if cap is None:
            raise ValueError(f"unknown capability: {capability_id}")
        cap["owner_question"] = {**question, "recorded_at": now}
        cap["gate_reason"] = "bounded owner question; default keeps target unexported"
        cap["gate_evidence"] = question["question_id"]
        cap["evidence_threshold"] = "owner answer or expiring default"
        cap.setdefault("event_history", []).append(
            {
                "timestamp": now,
                "type": "owner_question",
                "question_id": question["question_id"],
                "status": question["status"],
            }
        )
        validate_capability(cap, now=now)
        _write_ledger_unlocked(path, records)
        return json.loads(json.dumps(cap))


def link_successor(
    retired_capability_id: str,
    successor_capability_id: str,
    *,
    path: Path = REG,
    timestamp: int | None = None,
) -> dict[str, Any]:
    """Link a new identity without rewriting the retired version or its outcomes."""
    now = _now() if timestamp is None else int(timestamp)
    with _locked(path):
        records = _read_ledger_unlocked(path)["capabilities"]
        retired = records.get(retired_capability_id)
        successor = records.get(successor_capability_id)
        if not retired or retired.get("status") != "retired":
            raise ValueError("successor link requires a retired predecessor version")
        if not successor or successor.get("status") in NOT_LIVE_STATES:
            raise ValueError("successor link requires a live successor version")
        if retired.get("successor") not in {None, successor_capability_id}:
            raise ValueError("retired capability already has a different successor")
        retired["successor"] = successor_capability_id
        successor["supersedes"] = retired_capability_id
        retired.setdefault("event_history", []).append(
            {
                "timestamp": now,
                "type": "successor_linked",
                "successor": successor_capability_id,
                "preserved_outcome_links": list(retired.get("outcome_links") or []),
            }
        )
        _write_ledger_unlocked(path, records)
        return {
            "retired_capability_id": retired_capability_id,
            "successor_capability_id": successor_capability_id,
            "preserved_outcome_links": list(retired.get("outcome_links") or []),
        }


def summary(path: Path = REG, *, create: bool = True) -> dict[str, Any]:
    # A `create=False` read must STILL answer with the reconciled view. Every field this reports is
    # DECLARATION-owned — `status` (counted below), plus `gate_reason` and `matcher`, which
    # `classify_liveness` reads in the consumers — and `_reconcile_known_declarations` rewrites
    # those from `KNOWN_GATES` only inside a WRITING `load(create=True)`, i.e. in a different call
    # and possibly a different process. A raw read therefore lands on whichever side of that write
    # it happens to race, and nothing in its result says which side it got.
    #
    # That is the 2026-08-21 flake's root cause, relocated from a test into a REPORT:
    # `redirect-apply-bootstrap` sat at `shadow` on disk while the code declared `canary` until
    # reconciliation landed at 08:04:50, so a report generated in that window would have counted it
    # under a state the system was not acting on. The declared view is the right one to show,
    # because it is the state the system acts on.
    #
    # `load_declared` is what makes that safe: it reconciles the IN-MEMORY copy and writes NOTHING.
    # All three `create=False` callers — `periodic_report.build_report`, `features.summary`, and
    # `dry_seam_audit.audit_dry_seams` (whose `invoked_without_outcomes` classification is a gate) —
    # read the SHARED live ledger at ~/.codex/orchestrator/capabilities.json, and a report must not
    # mutate shared state to render itself. Passing `create=create` here would do exactly that.
    capabilities = load(path, create=True) if create else load_declared(path)
    counts = {state: 0 for state in CANONICAL_STATES}
    for cap in capabilities.values():
        counts[cap["status"]] = counts.get(cap["status"], 0) + 1
    active_without_edges = []
    for name, cap in capabilities.items():
        if cap["status"] == "active":
            try:
                validate_capability(cap)
            except AssertionError as exc:
                active_without_edges.append({"capability_id": name, "error": str(exc)})
    return {
        "path": str(path),
        "total": len(capabilities),
        "counts_by_status": counts,
        "active_without_edges": active_without_edges,
        "capabilities": capabilities,
    }


# Matcher kinds whose capabilities produce a REPORT or a RECORD, never a delivery. Derived rather
# than stored: `matcher.kind` already carries this, and adding a parallel field would be a second
# inventory of the same fact. Anything not listed here influences a run that can terminate, so it
# is expected to carry an outcome edge and a missing one is a real linkage gap.
OBSERVER_MATCHER_KINDS = frozenset(
    {
        "tick_phase",  # cadence steps that emit a report
        "feedback_event",  # the Brain recording its own events
        "test_gate",  # suite checks
        "tick_preflight",  # pre-tick guards
    }
)


def is_observer(cap: dict[str, Any]) -> bool:
    """Does this capability produce a report/record rather than a delivery?"""
    return str((cap.get("matcher") or {}).get("kind") or "") in OBSERVER_MATCHER_KINDS


def classify_liveness(
    cap: dict[str, Any],
    *,
    now: int | None = None,
    stale_days: int = 14,
    matching_work: bool = False,
) -> str:
    """Classify one capability from its own lifecycle evidence."""
    status = cap.get("status")
    if status in NOT_LIVE_STATES:
        return status
    last_match = cap.get("last_match")
    last_invocation = cap.get("last_invocation")
    last_success = cap.get("last_success")
    last_outcome = max(
        (
            int(event.get("timestamp") or 0)
            for event in cap.get("event_history") or []
            if event.get("type") == "outcome"
        ),
        default=0,
    )
    # OBSERVERS CANNOT HAVE DELIVERY OUTCOMES, so calling them a measurement gap is a category
    # error — the same shape as asking a `{"kind": "transport"}` capability a task_type question.
    # A cadence report or a feedback-event recorder never merges a PR and never earns a durability
    # verdict, so `invoked_without_outcomes` was a state they could never leave: 8 of the 16
    # capabilities in that bucket were permanently mislabeled, and the advice attached to it ("fix
    # outcome linkage") described work that does not exist for them. Their liveness question is
    # whether they RAN, which `last_invocation` already answers.
    if is_observer(cap) and last_invocation:
        return "observing"
    # "invoked_without_outcomes" must mean NO outcome evidence — not "the newest invocation is
    # newer than the newest outcome". Outcomes legitimately lag invocations by days (a run has to
    # merge and survive a durability window), so the strict-timestamp form was structurally
    # guaranteed for any frequently-invoked capability: role-triage runs ~98x/week, so a fresh
    # invocation always outran its newest outcome and it stayed flagged as a measurement gap even
    # holding 12 linked terminal outcomes. Same failure family as the other latched metrics — a
    # label whose clear path is blocked by the very activity it is meant to reward.
    has_outcome_evidence = bool(last_outcome) or bool(cap.get("outcome_links"))
    # A GATE THAT BLOCKS THE DELIVERING CODE PATH IS NOT A MEASUREMENT GAP. Some capabilities hold
    # historical invocations from a window when their switch was on, and cannot produce an outcome
    # today because the switch is off — `thompson-hybrid-routing` (never chooses while
    # ORCH_EXPLORATION_MODE is epsilon-greedy) and `range-lane-rollout` (its heartbeats fire only on
    # the live-apply branch; PREVIEW never reaches it). Labelling those `invoked_without_outcomes`
    # and advising "fix outcome linkage" describes work that cannot be done until the switch moves,
    # which is the same unescapable-label shape as the latched metric and the observer category
    # error above.
    #
    # DECLARED, NOT INFERRED, and deliberately opt-in: 16 of 39 ledger capabilities carry a
    # `gate_reason`, and blanket-reordering the two checks would silently reclassify all of them —
    # including `issue-readiness`, whose gate covered only its LABEL WRITES while the assessment ran
    # every day and influenced what the opener picked. So a capability must say so, and absent the
    # flag the behaviour is unchanged. (Since 2026-09-15 that whole step is retired by default,
    # declared on its cadence_registry row and quoted in its `gate_reason`. It still does not
    # declare this flag: `matched_not_invoked` already tells it "lift the gate, or accept it is
    # deliberately off", which is the truth about a retirement, while `deliberately_gated` would
    # send `unblock` to gate readiness and "wire the missing observation", work that does not exist.)
    if (
        cap.get("gate_blocks_execution")
        and cap.get("gate_reason")
        and status in {"generated", "validated", "wired", "shadow", "exercised", "canary"}
    ):
        return "deliberately_gated"
    # MATCHED-BUT-NOT-INVOKED IS A DISPATCH GAP, WHICH MEANS IT ONLY APPLIES TO SOMETHING THAT WAS
    # SUPPOSED TO BE DISPATCHED. This check used to run FIRST, above both `observing` and
    # `deliberately_gated`, and that made it the fourth instance of the unescapable label the three
    # comments above exist to fix — with the same signature: a class of capability that can never
    # leave the bucket, and advice ("find out why it did not run") whose answer is already recorded
    # on the row.
    #
    # Two whole classes were captured, and both are structural rather than unlucky:
    #
    #   OBSERVERS are matched by a tick phase, so `last_match` advances every cadence tick while
    #   `last_invocation` advances only when the phase actually fires. last_match > last_invocation
    #   is therefore the NORMAL resting state of a healthy observer, not a symptom.
    #   `live-keepalive-supervisor` sat here with matcher tick_phase/keepalive-stage2-plan.
    #
    #   DECLARED-GATED capabilities cannot be invoked at all while the switch is off, so every match
    #   after the gate closed widens the gap permanently. `range-lane-rollout` sat here with
    #   `gate_blocks_execution` set and its reason recorded, which is the row saying in advance
    #   exactly why it did not run.
    #
    # Both were red on main for anyone with a populated ledger and INVISIBLE to CI, which bootstraps
    # an empty one: with no rows, the two tests skipped with a named reason and the suite went green.
    # Moving the check below `observing` and the DECLARED gate leaves its real meaning intact — a
    # capability that should have been dispatched and was not — and does not touch the weaker
    # gate_reason-only branch further down, so nothing is reclassified by inference.
    if (last_match or matching_work) and (
        not last_invocation or (last_match and int(last_match) > int(last_invocation))
    ):
        return "matched_not_invoked"
    if last_invocation and not has_outcome_evidence:
        return "invoked_without_outcomes"
    current = _now() if now is None else now
    if status == "active" and (
        not last_success or int(last_success) < current - stale_days * 86400
    ):
        return "stale_active"
    if cap.get("gate_reason") and status in {
        "generated",
        "validated",
        "wired",
        "shadow",
        "exercised",
        "canary",
    }:
        return "deliberately_gated"
    if status in {"generated", "validated", "wired", "shadow"} and cap.get("outcome_links"):
        return "wired_but_dry"
    if not last_match and not matching_work:
        return "no_matching_work"
    return "healthy"


# ---------------------------------------------------------------------------
# Layer 1 (2026-08-09): make NON-USE legible.
#
# The inventory has always answered "what state is this capability in". It could not answer the
# question that actually matters here: WHY is it not being used, and what would change that.
# Measured at design time: 27 of 33 capabilities had never been invoked and 31 had zero outcomes,
# while `_causal_readiness` requires >=3 independent durable reuses to lift a gate. So the gates
# were not awaiting a decision — they were starved of the evidence that would lift them, and no
# amount of human review could have moved one. These three functions turn that into numbers:
# how often a capability is actually used, how far its gate is from liftable, and the single next
# action that would move it. Everything is derived from the EXISTING record (append-only
# event_history + persisted causal_evidence.readiness) — no second inventory, no Brain query.
# ---------------------------------------------------------------------------

RETIRE_CANDIDATE_DAYS = 90  # never matched this long => retire, don't manufacture work for it


def _capability_age_ts(cap: dict[str, Any]) -> int:
    """Earliest event timestamp — how long this capability has had a chance to be used.

    CAVEAT: this is time-in-LEDGER, not time-since-built. Capabilities migrated into the ledger in
    one batch all share that migration timestamp, so a long-dormant feature can look young. It
    therefore under-reports retirement candidates (a safe direction — it never proposes retiring
    something prematurely), and the bound becomes accurate as records age past the migration.
    """
    stamps = [int(e.get("timestamp") or 0) for e in (cap.get("event_history") or [])]
    return min((s for s in stamps if s), default=0)


def usage_rate(
    cap: dict[str, Any], *, now: int | None = None, window_days: int = 28
) -> dict[str, Any]:
    """How often this capability is ACTUALLY used, not just when it was last seen.

    A last-seen timestamp cannot distinguish "runs constantly" from "ran once in March", which is
    exactly the discrimination needed to spot a capability decaying toward dormancy. Counted from
    the append-only event_history over a trailing window.
    """
    current = _now() if now is None else now
    cutoff = current - window_days * 86400
    events = cap.get("event_history") or []
    counts = {"match": 0, "invocation": 0, "outcome": 0}
    for event in events:
        etype = str(event.get("type") or "")
        if etype in counts and int(event.get("timestamp") or 0) >= cutoff:
            counts[etype] += 1
    weeks = max(window_days / 7.0, 1e-9)
    age_ts = _capability_age_ts(cap)
    return {
        "window_days": window_days,
        "matches": counts["match"],
        "invocations": counts["invocation"],
        "outcomes": counts["outcome"],
        "invocations_per_week": round(counts["invocation"] / weeks, 3),
        "outcomes_per_week": round(counts["outcome"] / weeks, 3),
        # Distinguishes "new, not yet exercised" from "old and never exercised" — only the second
        # is a retirement candidate.
        "age_days": int((current - age_ts) / 86400) if age_ts else None,
        "ever_invoked": bool(cap.get("last_invocation")),
    }


def evidence_debt(cap: dict[str, Any]) -> dict[str, Any]:
    """How much more durable evidence before this capability's gate COULD lift.

    Turns "deliberately_gated" into a number: `remaining` is how many further independent durable
    reuses the promotion policy still wants. `blocked_by` names any criterion that a further
    success cannot fix on its own (a recorded failure or rework already breaches a zero-tolerance
    bound, so more volume will not help — the defect must be addressed first).
    """
    policy = {**DEFAULT_PROMOTION_POLICY, **(cap.get("lifecycle_policy") or {})}
    readiness = (cap.get("causal_evidence") or {}).get("readiness") or {}
    have = len(readiness.get("durable_subjects") or [])
    need = int(policy["min_independent_durable_reuse"])
    failures = int(readiness.get("failures") or 0)
    rework = int(readiness.get("rework") or 0)
    blocked_by = []
    if failures > int(policy["max_failures"]):
        blocked_by.append(f"{failures} failure(s) over the max of {policy['max_failures']}")
    if rework > int(policy["max_rework"]):
        blocked_by.append(f"{rework} rework over the max of {policy['max_rework']}")
    return {
        "durable_reuses": have,
        "required": need,
        "remaining": max(0, need - have),
        "ready": bool(readiness.get("ready")),
        "blocked_by": blocked_by,  # non-empty => more volume alone will NOT lift the gate
        "has_evidence": bool(readiness),
    }


# ---------------------------------------------------------------------------
# Layer 2 (2026-08-09): evaluate a GATE's own threshold, for any status.
#
# `reconcile_causal_lifecycle` consults `readiness` only for `canary`; `shadow`/`wired` advance on a
# single terminal outcome and NOTHING consults the gate's own `evidence_threshold`. Those thresholds
# are already written down — several in directly checkable prose ("five linked outcomes, three
# durable, and at least one disagreement") — but as text no code reads.
#
# This makes them evaluable, with one hard rule: a gate is NEVER reported ready while any criterion
# is unevaluated. Prose that was never encoded, and named observations the causal record cannot
# supply (a rejected counterfactual, an external review recommendation), both count as unevaluated.
# Silence must not read as a pass — that is the same failure that let a dead model pin report `ok`.
#
# Layer 2 REPORTS readiness; it does not lift gates. Auto-flipping a deliberate safety switch is a
# separate, larger decision (CLAUDE.md §4) and stays a deliberate act.
# ---------------------------------------------------------------------------

GATE_BOUND_KEYS = frozenset(
    {
        "min_linked_outcomes",  # terminal outcomes joined to this capability
        "min_independent_durable_reuse",  # distinct durably-successful subjects
        "max_failures",
        "max_rework",
        "max_evidence_age_days",
        *ROLE_DISAGREEMENT_CRITERIA,  # read by the countable `role_disagreement` below
    }
)


def _role_disagreement(policy: dict[str, Any], now: int) -> dict[str, Any]:
    import lane_hooks  # local: lane_hooks imports this module

    def bound(key: str) -> Any:
        return policy.get(key, ROLE_DISAGREEMENT_CRITERIA[key])

    return lane_hooks.triage_disagreement(
        min_judged=int(bound("role_disagreement_min_judged")),
        min_gap=float(bound("role_disagreement_min_gap")),
        window_days=int(bound("role_disagreement_window_days")),
        now=now,
    )


# `requires` observations that CAN be counted, per (capability, name). Each evaluator returns
# {"met": True | False | None, "measured", "state", "line"}: `met` None means unmeasured (its source
# could not be read), which stays unevaluated and is never read as a measured zero; `measured` False
# with `met` False means short of its count (drains by itself). The key names the capability
# because one name can mean different things on two gates: live-keepalive-supervisor's
# `role_disagreement` is about redirect proposals, has no counter, and stays uncountable.
COUNTABLE_REQUIREMENTS: dict[tuple[str, str], Callable[[dict[str, Any], int], dict[str, Any]]] = {
    ("role-triage", "role_disagreement"): _role_disagreement,
}


def gate_policy(cap: dict[str, Any]) -> dict[str, Any]:
    """This capability's gate threshold in machine-checkable form.

    Precedence: explicit `gate_criteria` > `lifecycle_policy` > `DEFAULT_PROMOTION_POLICY`.
    `gate_criteria["requires"]` names observations; one with an evaluator in
    COUNTABLE_REQUIREMENTS for this capability is `countable` and is evaluated like a bound. Any
    other is one the causal record cannot supply, which makes the gate un-auto-liftable by design
    rather than by omission.
    """
    policy = {**DEFAULT_PROMOTION_POLICY, **(cap.get("lifecycle_policy") or {})}
    criteria = dict(cap.get("gate_criteria") or {})
    named = [str(r) for r in (criteria.pop("requires", None) or [])]
    cap_id = str(cap.get("capability_id") or "")
    countable = [r for r in named if (cap_id, r) in COUNTABLE_REQUIREMENTS]
    requires = [r for r in named if r not in countable]
    bounds = {k: v for k, v in criteria.items() if k in GATE_BOUND_KEYS}
    unknown = sorted(set(criteria) - GATE_BOUND_KEYS)
    policy.update(bounds)
    return {
        "policy": policy,
        "requires": requires,
        "countable": countable,
        "unknown_criteria": unknown,  # named but not understood => treated as unevaluated
        "encoded": bool(bounds or named),  # False => the threshold is still only prose
    }


def gate_readiness(cap: dict[str, Any], *, now: int | None = None) -> dict[str, Any]:
    """Whether this capability's gate COULD lift, with every unevaluated criterion named.

    `ready` is True only when the gate is encoded, evidence exists, every bound is satisfied, and
    nothing is unevaluated. Everything else reports False WITH the reason, so a gate can never pass
    by silence.
    """
    current = _now() if now is None else now
    if not cap.get("gate_reason"):
        return {
            "gated": False,
            "ready": False,
            "criteria": {},
            "unevaluated": [],
            "reason": "not gated",
        }
    spec = gate_policy(cap)
    policy = spec["policy"]
    readiness = (cap.get("causal_evidence") or {}).get("readiness") or {}
    unevaluated: list[str] = []
    if not spec["encoded"]:
        unevaluated.append(
            f"threshold is prose only, not encoded: {cap.get('evidence_threshold') or 'unstated'}"
        )
    unevaluated += [
        f"requires an observation the causal record cannot supply: {name}"
        for name in spec["requires"]
    ]
    unevaluated += [f"unrecognised gate criterion: {name}" for name in spec["unknown_criteria"]]
    # Countable `requires`: evaluated like a bound, and printed with its own count or rates. An
    # evaluator that cannot read its source is unmeasured: unevaluated, never a measured zero.
    counted: dict[str, dict[str, Any]] = {}
    for name in spec["countable"]:
        try:
            result = COUNTABLE_REQUIREMENTS[(str(cap.get("capability_id")), name)](policy, current)
        except Exception as exc:  # noqa: BLE001 - a broken evaluator must not break `usage`
            result = {"met": None, "state": "unmeasured", "line": f"unmeasured: {exc!r}"[:200]}
        counted[name] = result
        if result.get("met") is None:
            unevaluated.append(f"{name} {result.get('line') or 'unmeasured'}")
    if not readiness:
        unevaluated.append("no causal evidence recorded yet")

    durable = len(readiness.get("durable_subjects") or [])
    # Scored outcomes only: role-triage's gate met `min_linked_outcomes` 5 with 130 "linked" rows,
    # nearly all churn, learning-excluded or its own role runs (live ledger, 2026-10-12). A row not
    # reconciled since that field existed falls back to the old count until its next reconcile.
    linked = int(readiness.get("scored_outcomes", readiness.get("terminal_outcomes")) or 0)
    failures = int(readiness.get("failures") or 0)
    rework = int(readiness.get("rework") or 0)
    latest = int(readiness.get("latest_evidence_ts") or 0)
    criteria = {
        "independent_durable_reuse": durable >= int(policy["min_independent_durable_reuse"]),
        "failures": failures <= int(policy["max_failures"]),
        "rework": rework <= int(policy["max_rework"]),
    }
    if "min_linked_outcomes" in policy:
        criteria["linked_outcomes"] = linked >= int(policy["min_linked_outcomes"])
    if readiness:
        criteria["evidence_age"] = bool(
            latest and current - latest <= int(policy["max_evidence_age_days"]) * 86400
        )
    for name, result in counted.items():
        if result.get("met") is not None:
            criteria[name] = bool(result["met"])

    unmet = sorted(k for k, ok in criteria.items() if not ok)
    ready = bool(criteria) and not unmet and not unevaluated
    if ready:
        reason = "all encoded criteria satisfied"
    elif unevaluated:
        reason = unevaluated[0]
    else:
        reason = "unmet: " + "; ".join(
            f"{k} — {counted[k]['line']}" if k in counted else k for k in unmet
        )
    return {
        "gated": True,
        "ready": ready,
        "criteria": criteria,
        "unmet": unmet,
        "unevaluated": unevaluated,
        "encoded": spec["encoded"],
        "reason": reason,
        "observed": {
            "durable_reuses": durable,
            "linked_outcomes": linked,
            "failures": failures,
            "rework": rework,
            # Each countable requirement's own line: a count while short, both rates once measured.
            **{name: result.get("line") for name, result in counted.items()},
        },
        "counted": counted,
        "required": {k: policy[k] for k in sorted(GATE_BOUND_KEYS & set(policy))},
    }


def _has_default_off_switch(cap: dict[str, Any]) -> bool:
    """True when this capability is held closed by a documented default-off flag.

    Read from the capability's own declared `kill_switch`/`rollback` prose rather than a second list
    of flag names, so a capability cannot drift out of this check by being renamed. Deliberately
    conservative: it looks for the documented phrasing this ledger already uses, and an unmatched
    switch reads as NOT default-off, which keeps a genuinely feedable capability feedable.
    """
    text = " ".join(
        str(cap.get(field) or "") for field in ("kill_switch", "rollback", "gate_note")
    ).lower()
    return "default-off" in text or "default off" in text


def _default_off_switch_lifted(cap: dict[str, Any], env: Mapping[str, str] | None = None) -> bool:
    """True when the documented default-off flag holding this capability is set to 1 RIGHT NOW.

    `_has_default_off_switch` reads the declaration, which never changes when the owner flips the
    flag, so on its own it held a switched-ON capability "unfeedable" forever: the drain (the owner
    turning the switch on) could not clear the gate, because the gate read prose. The flag a
    capability is held by comes from the one switch table, `switch_review.SWITCH_CAPABILITY`, read
    against the caller's environment (the tick exports its switches). A capability with no mapped
    flag, or a table that cannot be read, stays held, which is the pre-2026-12-06 behaviour.
    """
    cap_id = cap.get("capability_id")
    if not cap_id:
        return False
    try:
        import switch_review  # local: switch_review imports this module

        flags = [f for f, c in switch_review.SWITCH_CAPABILITY.items() if c == cap_id]
    except Exception:  # noqa: BLE001 - an unreadable table keeps the capability held
        return False
    source = os.environ if env is None else env
    return any(str(source.get(flag, "")).strip() == "1" for flag in flags)


_DECLARED_SWITCH = re.compile(r"^\s*(ORCH_[A-Z0-9_]+)=(\S+)")


def _declared_switch_off(cap: dict[str, Any], env: Mapping[str, str] | None = None) -> str | None:
    """The declared kill switch, as `NAME=VALUE`, when the environment has it thrown RIGHT NOW.

    A gate that declares its real switch (`kill_switch: "ORCH_X=0"`) is not default-off, so
    `_has_default_off_switch` no longer holds it -- and must not be the only check: an owner who
    sets `ORCH_X=0` has turned the capability off, and feeding it would route work it cannot run.
    A list-valued switch (`ORCH_DISABLE_STEPS=a,b`) counts as thrown when the value is listed.
    """
    match = _DECLARED_SWITCH.match(str(cap.get("kill_switch") or ""))
    if not match:
        return None
    name, value = match.groups()
    source = os.environ if env is None else env
    current = str(source.get(name, "")).strip()
    if name == "ORCH_FOLLOWUP_SHIP_GATE" and value == "0":
        # Match synthesis_promotion._followup_ship_gate_enabled's scalar setting.
        return f"{name}={value}" if current.lower() in ("0", "false", "off") else None
    if current == value or value in [v.strip() for v in current.split(",") if v.strip()]:
        return f"{name}={value}"
    return None


def unblock(
    cap: dict[str, Any], *, liveness: str | None = None, now: int | None = None
) -> dict[str, Any]:
    """The single next action that would move this capability, and whether it is worth feeding.

    `feed` is the field Layer 3's acquisition lane must respect: routing real capacity at a
    capability that should be RETIRED manufactures work for a feature nobody wants. Only
    capabilities that are plausibly useful but evidence-starved are worth feeding.
    """
    current = _now() if now is None else now
    live = liveness or classify_liveness(cap, now=current)
    rate = usage_rate(cap, now=current)
    debt = evidence_debt(cap)
    age = rate["age_days"]
    stale_enough = age is not None and age >= RETIRE_CANDIDATE_DAYS

    if live in NOT_LIVE_STATES:
        return {
            "blocker": live,
            "action": "none",
            "feed": False,
            "needs_trigger": False,
            "retire_candidate": False,
        }
    if live == "no_matching_work":
        # UNREALIZED, not dead. A capability that never matched has no TRIGGER wired — that is a
        # gap in how we invoke it, not evidence it is worthless. Owner direction 2026-08-09: the
        # purpose of this system is to MAXIMIZE capability use, so "never matched" is an
        # enablement queue. Retirement is a last resort after a trigger has been tried, never the
        # default reading of silence.
        # Two distinct states share the `no_matching_work` liveness class, and telling a capability
        # that has a trigger it "needs a trigger" is simply wrong. classify_liveness keys on whether
        # work ever MATCHED at runtime; whether a trigger is DECLARED is a different question.
        if cap.get("matcher"):
            return {
                "blocker": "trigger declared, but no work has matched it yet",
                "action": (
                    "wait for matching work, or widen the matcher if this work occurs "
                    "under a different task type"
                ),
                "feed": False,
                "needs_trigger": False,  # already wired — not the enablement queue
                "retire_candidate": False,
            }
        return {
            "blocker": "no trigger wired — nothing routes work here yet",
            "action": (
                "define a matcher/trigger so this capability can be reached"
                + (" (long-unused: confirm it is still wanted)" if stale_enough else "")
            ),
            "feed": False,  # feeding cannot help until something routes here
            "needs_trigger": True,  # the enablement queue
            "retire_candidate": False,
        }
    if live == "observing":
        return {
            "blocker": "none — an observer has no delivery outcome to link",
            "action": "none: confirm it still runs on cadence. Do NOT chase outcome linkage or "
            "durable reuse here; a report cannot merge a PR, and a gate that demands it "
            "would be permanently unsatisfiable",
            "feed": False,
            "needs_trigger": False,
            "retire_candidate": False,
        }
    if live == "invoked_without_outcomes":
        # THREE DIFFERENT SITUATIONS SHARE THIS CLASS, and for two of them "fix outcome linkage"
        # describes work that DOES NOT EXIST. That is the third time this exact shape has appeared:
        # the observer category error told reports to earn delivery outcomes they cannot produce,
        # and the gated case told switched-off capabilities to fix linkage a switch was blocking.
        # Both were fixed by making the CLASSIFICATION honest. Here the classification is literally
        # true -- there really is no outcome evidence -- so the fix is one layer down, in the ADVICE.
        #
        # Why it matters more than wording: `invoked_without_outcomes` is a `dry_seam_audit` FAIL,
        # so a permanently-wrong FAIL with unactionable advice is what teaches a reader to ignore
        # the gate -- the same harm the tick_env fix named ("re-run until green" is how a real red
        # gets missed). Each branch below is decided from evidence the ledger ALREADY holds; nothing
        # new is stored and no capability self-declares its way out.

        # (a) DEFERRED BY DECISION. A recorded deferral with a machine-checkable revisit condition
        # is not debt -- telling it to "fix linkage" contradicts a decision someone already made.
        notes = str(cap.get("notes") or "")
        if re.search(
            r"\bREVISIT TRIGGER\b|deliberately NOT built|deferred with a", notes, re.IGNORECASE
        ):
            return {
                "blocker": "no outcome linked -- deferred by an explicit decision",
                "action": (
                    "none: a resolver for this was deliberately not built and the deferral "
                    "records its own revisit condition. Re-read the ledger `notes` before "
                    "treating this as debt"
                ),
                "feed": False,
                "needs_trigger": False,
                "retire_candidate": False,
            }

        # (b) USAGE DROUGHT, not a linkage bug. An encoded gate with real bounds, zero accepted uses
        # ever, and a stale last_invocation means the outcome path is intact and simply unexercised
        # -- `role-prompt` ran ONCE, its proposal was REJECTED, so it correctly inherits no outcome.
        # Manufacturing one for an advisory run is exactly what the un-gameable label forbids.
        last_inv = cap.get("last_invocation")
        drought_age = (current - int(last_inv)) / 86400.0 if last_inv else None
        if (
            cap.get("gate_criteria")
            and not cap.get("outcome_links")
            and drought_age is not None
            and drought_age >= 14
        ):
            return {
                "blocker": f"no ACCEPTED use yet -- last invocation {int(drought_age)}d ago",
                "action": (
                    "wait for an accepted use; this is a USAGE drought, not a measurement "
                    "gap. The outcome path is declared and its gate_criteria are encoded, so "
                    "there is no linkage to fix -- do NOT hand-link an outcome"
                ),
                "feed": False,
                "needs_trigger": False,
                "retire_candidate": False,
            }

        # (c) A GENUINE MEASUREMENT GAP -- the original case, unchanged.
        return {
            "blocker": "runs, but no outcome is linked",
            "action": "fix outcome linkage — this is a MEASUREMENT gap, not a usage gap. This "
            "capability influences runs that terminate, so a heartbeat carrying the "
            "run_id it influenced is what lets capability_outcome_bridge write the edge",
            "feed": False,  # more runs produce more unmeasured runs
            "needs_trigger": False,
            "retire_candidate": False,
        }
    if live == "matched_not_invoked":
        return {
            "blocker": "matched but a gate blocked invocation",
            "action": "lift the gate, or accept it is deliberately off",
            "feed": False,
            "needs_trigger": False,
            "retire_candidate": False,
        }
    if live == "wired_but_dry":
        # Two very different situations share this class. One is genuinely dry. The other is a
        # capability running at volume WITH outcomes that simply never got promoted out of its
        # initial state — abcd-experiment sits at 21 invocations/week with 143 outcomes. Telling
        # someone to hunt a dead producer there sends them looking for a problem that isn't there.
        if rate["invocations"] or debt["durable_reuses"] or (cap.get("outcome_links") or []):
            return {
                "blocker": "running with evidence, but never promoted out of its initial state",
                "action": "promote it: the evidence exists, the lifecycle record is just stale",
                "feed": False,
                "needs_trigger": False,
                "retire_candidate": False,
            }
        return {
            "blocker": "wired but nothing flows through it",
            "action": "find the dead upstream producer",
            "feed": False,
            "retire_candidate": False,
        }
    if live == "stale_active":
        return {
            "blocker": "marked active but no recent success",
            "action": "verify it still works, or transition it back",
            "feed": False,
            "needs_trigger": False,
            "retire_candidate": False,
        }
    if live == "deliberately_gated":
        gate = gate_readiness(cap, now=current)
        if debt["blocked_by"]:
            return {
                "blocker": "gate cannot lift on volume alone: " + "; ".join(debt["blocked_by"]),
                "action": "address the recorded failure/rework first",
                "feed": False,
                "needs_trigger": False,
                "retire_candidate": False,
            }
        if gate["ready"]:
            return {
                "blocker": "none — every encoded criterion satisfied",
                "action": "READY TO LIFT: promote this gate",
                "feed": False,
                "needs_trigger": False,
                "retire_candidate": False,
            }
        if not gate["encoded"]:
            # The threshold exists only as prose, so nothing can ever evaluate it. Feeding this
            # capability would accumulate evidence against a bar no code can check.
            return {
                "blocker": "gate threshold is prose, not encoded",
                "action": (
                    "define a machine-checkable threshold "
                    "(capabilities.gate_criteria) before feeding this gate"
                ),
                "feed": False,
                "needs_trigger": False,
                "retire_candidate": False,
            }
        if gate["unevaluated"]:
            return {
                "blocker": gate["reason"],
                "action": "wire the missing observation, or accept the gate stays manual",
                "feed": False,
                "needs_trigger": False,
                "retire_candidate": False,
            }
        # A countable requirement that is unmet: more durable reuses cannot satisfy it, so this is
        # never fed. Short of its count it drains by itself; measured and unmet is evidence about
        # the capability itself, and says so.
        short_counts = [
            (name, result)
            for name, result in (gate.get("counted") or {}).items()
            if result.get("met") is False
        ]
        if short_counts:
            name, result = short_counts[0]
            measured = bool(result.get("measured"))
            return {
                "blocker": f"{name}: {result.get('line')}",
                "action": (
                    "measured and unmet: improve the capability or retire what the gate guards"
                    if measured
                    else "none: the count drains as the lane produces judged cases"
                ),
                "feed": False,
                "needs_trigger": False,
                "retire_candidate": False,
            }
        # A DEFAULT-OFF SWITCH CANNOT BE FED. Found 2026-08-22 while building Layer 3: the only two
        # capabilities this branch called feedable (range-lane-rollout, synthesis-promotion) are both
        # held by a documented default-off flag ("restore documented default-off gate"). Routing work
        # at a switched-off capability manufactures work it cannot execute, so no durable reuse is
        # produced, so the debt never falls, so it is fed again next cycle -- forever. The drain is
        # blocked by the very switch the feed ignored, which is this workspace's signature defect.
        #
        # Reported, never silently dropped: the remaining count still shows, so the capability stays
        # visible as evidence-starved. What changes is that capacity is not spent on it until the
        # owner flips the switch, which is a decision only the owner makes.
        thrown = _declared_switch_off(cap)
        if thrown:
            return {
                "blocker": (
                    f"needs {debt['remaining']} more independent durable reuse(s), but its "
                    f"declared switch {thrown} is set, so none can be produced"
                ),
                "action": f"owner decision: unset {thrown.split('=')[0]}, or leave it off",
                "feed": False,
                "needs_trigger": False,
                "retire_candidate": False,
            }
        if _has_default_off_switch(cap) and not _default_off_switch_lifted(cap):
            return {
                "blocker": (
                    f"needs {debt['remaining']} more independent durable reuse(s), but a "
                    f"documented default-off switch prevents any from being produced"
                ),
                "action": "owner decision: flip the documented default-off gate, or leave it off",
                "feed": False,
                "needs_trigger": False,
                "retire_candidate": False,
            }
        return {
            "blocker": f"needs {debt['remaining']} more independent durable reuse(s)",
            "action": f"route {debt['remaining']} matching item(s) here to satisfy the gate",
            "feed": True,  # the one case worth spending capacity on
            "needs_trigger": False,
            "retire_candidate": False,
        }
    return {
        "blocker": "none",
        "action": "none",
        "feed": False,
        "needs_trigger": False,
        "retire_candidate": False,
    }


def _fleet_edge_counts(*, conn=None) -> dict[str, int] | None:
    """All-time, versioned capability edges targeting actual keepalive runs."""
    close = conn is None
    try:
        c = conn or feedback._conn()
        rows = c.execute(
            "SELECT e.capability_id, COUNT(DISTINCT e.edge_id) "
            "FROM influence_edges e JOIN runs r ON r.run_id=e.target_run_id "
            "WHERE r.source='keepalive' AND e.influence_type='capability' "
            "AND e.capability_id IS NOT NULL AND e.capability_version_id IS NOT NULL "
            "AND e.target_event_id IS NOT NULL GROUP BY e.capability_id"
        ).fetchall()
        return {str(cap_id): int(count) for cap_id, count in rows}
    except Exception:
        return None  # An unreadable Brain is unavailable, never a measured zero.
    finally:
        if close and "c" in locals():
            c.close()


def production_run_verdicts(cap: dict[str, Any]) -> int:
    """Usefulness verdicts this capability earned from production runs the advisor never offered.

    Counted from the verdict's own `source` stamp (`PRODUCTION_RUN_SOURCE`), never inferred from
    the ref shape: the stamp is what `capability_propensity.record_usefulness` writes when a
    `role:`/`run:` id is accepted, so the count and the acceptance rule share one definition.
    """
    return sum(
        1
        for event in cap.get("event_history") or []
        if event.get("type") == "outcome"
        and (event.get("metadata") or {}).get("source") == PRODUCTION_RUN_SOURCE
    )


def _consumer_action_counts(*, now: int, path: Path, conn=None) -> dict[str, int | None]:
    """Reuse the value-chain monitor's window and accepted-edge classification, read-only."""
    import value_chain_monitor

    try:
        db = feedback.DB_PATH
        if conn is not None:
            db_name = next(
                (r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), ""
            )
            if not db_name:
                return {}
            db = Path(db_name)
        since = now - value_chain_monitor.WINDOW_DAYS * 86400
        inputs = value_chain_monitor._brain(Path(db), since, now)
        # Outside `BRAIN_READERS` (it scans the Antigravity stores), so loaded here once: without
        # it the isolation row's acted_on falls back to generic edges and disagrees with its row.
        inputs.setdefault("populations", {})[value_chain_monitor.AGY_CAPABILITY] = (
            value_chain_monitor._agy_population_from_db(Path(db), since, now)
        )
        report = value_chain_monitor.report(now=now, path=path, inputs=inputs)
        return {r["capability"]: r["acted_on"] for r in report["rows"]}
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
        logging.getLogger(__name__).warning("consumer-action evidence read failed", exc_info=True)
        return {}  # An unread monitor is unmeasured, never zero actions.


def usage_report(
    report: dict[str, Any], *, now: int | None = None, conn=None, path: Path | None = None
) -> dict[str, Any]:
    """Per-capability usage + debt + next action, plus the roll-ups a digest needs."""
    current = _now() if now is None else now
    verdict_path = Path(path) if path is not None else Path(report.get("path", REG))
    fleet_counts = _fleet_edge_counts(conn=conn)
    rows = []
    for name, cap in sorted(report["capabilities"].items()):
        live = classify_liveness(cap, now=current)
        rows.append(
            {
                "capability_id": name,
                "status": cap.get("status"),
                "liveness": live,
                "usage": usage_rate(cap, now=current),
                "debt": evidence_debt(cap),
                "gate": gate_readiness(cap, now=current),
                "unblock": unblock(cap, liveness=live, now=current),
                "fleet_edges": None if fleet_counts is None else fleet_counts.get(name, 0),
                # THE PRODUCTION COLUMN: verdicts on runs the advisor never offered. A consult
                # verdict says the offer helped; this says the capability helped when it ran for
                # real, and the funnel saw only the first until the source stamp existed.
                "production_run_verdicts": production_run_verdicts(cap),
            }
        )
    # TWO ACCOUNTINGS OF "DID THIS CAPABILITY PAY OFF", NEVER MERGED (2026-09-22). The per-row
    # Outcomes figure counts capabilities with a versioned influence edge to an actual keepalive
    # run -- the same all-time Brain population as `fleet_edges` above. The ledger's generic
    # `outcome_links` field cannot prove that: verdict recording also writes `advice:` refs there.
    # `capability_propensity`'s ledger separately answers a DIFFERENT question, over its own
    # 90-day window: does a ranked row carry a usefulness VERDICT (`useful`/`not_useful`, from a
    # human or judge arm)? A capability is routinely judged useful by a reviewer before, or without,
    # any Brain-linked run closing the loop underneath it. Collapsing the two into one figure would
    # silently pick one axis and hide the other, so both are carried through and printed side by side
    # in format_usage_report, each labelled with what it actually measures.
    import capability_propensity  # lazy: that module imports THIS one at load time

    verdict_stats = capability_propensity.usefulness(path=verdict_path, now=current)
    action_counts = _consumer_action_counts(now=current, path=verdict_path, conn=conn)
    for row in rows:
        verdict = verdict_stats["rows"].get(row["capability_id"], {})
        row["production_useful"] = verdict.get("useful", 0)
        row["fixture_passes"] = verdict.get("fixture_passes", 0)
        exemption = capability_propensity.verdict_exempt_reason(
            report["capabilities"][row["capability_id"]]
        )
        row["verdict_exempt_reason"] = exemption
        row["observer_noise"] = verdict.get("observer_noise", {})
        row["consumer_actions"] = action_counts.get(row["capability_id"])
        if exemption:
            row["production_run_verdicts"] = None
            # Exemption removes verdict-promotion advice, never invocation or
            # cadence diagnostics from the independently observed liveness.
            action = row["unblock"]["action"]
            if action.startswith("none") or "promote" in action or row["unblock"]["feed"]:
                row["unblock"] = {
                    **row["unblock"],
                    "action": "observe consumer actions; verdict n/a",
                    "feed": False,
                    "blocker": "verdict exempt",
                }
    capabilities_with_verdict = sum(1 for row in verdict_stats["rows"].values() if row["resolved"])
    capabilities_with_outcome_link = (
        None
        if fleet_counts is None
        else sum(1 for name in report["capabilities"] if fleet_counts.get(name, 0) > 0)
    )
    return {
        "generated_at": current,
        "fleet_edges_scope": "all_time_versioned_edges_to_keepalive_runs",
        "total": len(rows),
        "capabilities_with_verdict": capabilities_with_verdict,
        "capabilities_with_production_run_verdict": sum(
            1 for row in rows if row["production_run_verdicts"]
        ),
        "capabilities_with_outcome_link": capabilities_with_outcome_link,
        "ready_to_lift": [
            r["capability_id"] for r in rows if r["unblock"]["action"].startswith("READY TO LIFT")
        ],
        "promotable": [
            r["capability_id"]
            for r in rows
            if r["unblock"]["blocker"].startswith("running with evidence")
        ],
        "worth_feeding": [r["capability_id"] for r in rows if r["unblock"]["feed"]],
        # The ENABLEMENT queue: capabilities that exist and work but have no trigger routing work
        # to them. This is the list to shorten — the point of the system is to increase capability
        # use, so an unused capability is unfinished wiring, not a candidate for deletion.
        "needs_trigger": [r["capability_id"] for r in rows if r["unblock"]["needs_trigger"]],
        "retire_candidates": [r["capability_id"] for r in rows if r["unblock"]["retire_candidate"]],
        "measurement_gaps": [
            r["capability_id"] for r in rows if r["liveness"] == "invoked_without_outcomes"
        ],
        # Gates whose threshold no code can check. These are NOT ready and NOT feedable — they are
        # waiting on a definition, which is the one thing evidence cannot supply.
        "threshold_undefined": [
            r["capability_id"] for r in rows if r["gate"]["gated"] and not r["gate"]["encoded"]
        ],
        # Capabilities for which the causal reconciler has NEVER produced readiness. Distinct from
        # "short of evidence": the evidence pipeline itself never ran, so a debt of "3 more durable
        # reuses" describes an unread meter, not a measured shortfall. reconcile_causal_lifecycle
        # raises unless a capability carries immutable version lineage, and evidence only reaches it
        # through influence_edges rows tagged with capability_id — check BOTH before reading a zero
        # here as "this capability did no work" (2026-08-09).
        "readiness_never_computed": [
            r["capability_id"] for r in rows if not r["debt"]["has_evidence"]
        ],
        "gate_encoded": [
            r["capability_id"] for r in rows if r["gate"]["gated"] and r["gate"]["encoded"]
        ],
        "never_invoked": [r["capability_id"] for r in rows if not r["usage"]["ever_invoked"]],
        "active_last_28d": [r["capability_id"] for r in rows if r["usage"]["invocations"] > 0],
        "rows": rows,
    }


def format_usage_report(usage: dict[str, Any]) -> str:
    """Digest-shaped rendering: the roll-ups first, because those are the only actionable lines."""
    outcome_link_count = usage["capabilities_with_outcome_link"]
    outcome_link_text = (
        "unavailable (Brain unreadable)"
        if outcome_link_count is None
        else f"{outcome_link_count} of {usage['total']}"
    )
    lines = [
        "# Orchestrator capability usage",
        "",
        f"{usage['total']} capabilities · {len(usage['active_last_28d'])} used in the last 28d · "
        f"{len(usage['never_invoked'])} never invoked",
        "",
        # TWO ACCOUNTINGS, SIDE BY SIDE, NEVER MERGED — see usage_report()'s comment. A verdict is
        # capability_propensity's own 90-day-windowed ledger read; an outcome link is an all-time,
        # versioned Brain edge to a keepalive run. Different sources, different windows, both real;
        # do not average them.
        f"verdicts: {usage['capabilities_with_verdict']} of {usage['total']} capabilities carry a "
        f"usefulness verdict (ledger)",
        f"outcome links: {outcome_link_text} carry a Brain outcome edge (lifecycle)",
        # THE THIRD ACCOUNTING, also never merged: verdicts on production runs the advisor never
        # offered. Zero here beside a non-zero verdict count means the funnel still sees only
        # what the advisor offered.
        f"production runs: {usage.get('capabilities_with_production_run_verdict', 0)} of "
        f"{usage['total']} carry a verdict recorded from an un-offered production run "
        f"(source={PRODUCTION_RUN_SOURCE})",
        "",
    ]
    # READY TO LIFT has a DENOMINATOR. Reported bare it is a permanently-zero number that reads as
    # "nothing is progressing": of the gated capabilities, most state their threshold as prose no
    # code can check, and a few name observations the causal record cannot supply — so those can
    # never lift no matter how good the evidence is. Naming the reachable denominator turns a
    # 0 that looks like failure into a 0 that means "none of the 3 checkable gates is satisfied yet",
    # and makes the prose-gate backlog the actionable number it actually is.
    encoded = usage.get("gate_encoded") or []
    undefined = usage.get("threshold_undefined") or []
    gated_total = len(encoded) + len(undefined)
    if gated_total:
        if undefined:
            lines += [
                f"Gate promotion is reachable for {len(encoded)} of {gated_total} gated "
                f"capabilities; the other {len(undefined)} state their threshold in prose no code "
                f"can check, so no amount of evidence can lift them. Encode a `gate_criteria` "
                f"bound to make one checkable.",
                "",
            ]
        else:
            lines += [
                f"All {gated_total} gated capabilities have a machine-checkable threshold. A gate "
                f"below is held by either unmet bounds (evidence will satisfy it) or a named "
                f"`requires` observation the causal record cannot yet supply (something must be "
                f"built, or the gate is deliberately unliftable).",
                "",
            ]
    for label, key in (
        (
            f"READY TO LIFT (gate satisfied; {len(encoded)} gates are machine-checkable)",
            "ready_to_lift",
        ),
        ("PROMOTABLE (running with evidence; lifecycle record is stale)", "promotable"),
        ("MEASUREMENT GAPS (runs, but nothing is recorded)", "measurement_gaps"),
        ("WORTH FEEDING (starved, would lift with N more uses)", "worth_feeding"),
        ("THRESHOLD UNDEFINED (gate stated in prose no code can check)", "threshold_undefined"),
        (
            "READINESS NEVER COMPUTED (evidence pipeline has not run — an unread meter, "
            "not a measured shortfall)",
            "readiness_never_computed",
        ),
        ("NEEDS A TRIGGER (built and working; nothing routes work to it yet)", "needs_trigger"),
    ):
        items = usage.get(key) or []
        lines.append(f"## {label}: {len(items)}")
        lines.extend(f"- {name}" for name in items)
        lines.append("")
    lines += [
        "| Capability | State | Liveness | Inv/wk | Fleet edges (all time) | Prod verdicts | "
        "Production useful / fixture passes (90d) | Durable | Need | Next action |",
        "|---|---|---|---:|---:|---:|---|---:|---:|---|",
    ]
    for row in usage["rows"]:
        d = row["debt"]
        exemption = row.get("verdict_exempt_reason")
        actions = row.get("consumer_actions")
        verdict_text = (
            f"verdict n/a ({exemption}); consumer actions {actions if actions is not None else 'unmeasured'}"
            if exemption
            else f"production useful {row['production_useful']} / fixture passes {row['fixture_passes']}"
        )
        lines.append(
            f"| {row['capability_id']} | {row['status']} | {row['liveness']} | "
            f"{row['usage']['invocations_per_week']} | "
            f"{row['fleet_edges'] if row['fleet_edges'] is not None else 'unavailable'} | "
            f"{'n/a' if exemption else row.get('production_run_verdicts', 0)} | "
            f"{verdict_text} | "
            f"{d['durable_reuses']} | {d['required']} | "
            f"{row['unblock']['action']} |"
        )
    return "\n".join(lines) + "\n"


# LIFECYCLE STATE IS A POSITION; MATURITY IS THE MONITOR'S GRADE (owner decision 2026-12-20).
# `status` records how far a row has come through admission and wiring (generated .. canary), and
# `active` means one thing only: a ROUTABLE COMPILED TARGET, the set `capability_routing_decision`
# selects from. On 2026-12-20, 32 of 43 live rows delivered (value-chain `works`) and none had ever
# reached `active`; 15 of them still read `generated`. Copying the weekly grade into `status` would be
# a second record of one verdict, lagging its evidence by up to a week, and promoting a delivering row
# to `active` would make the router select it, which suppresses that row's own influence edges in
# `feedback.record_run` (`cap_id == selected_id`). So the maturity column is READ from the one record
# that grades it, the weekly switch review's value-chain rows, and never written anywhere else.
MATURITY_ARTIFACT = "switch-review.json"


def maturity_grades(state_dir: Path | None = None, *, now: int | None = None) -> dict[str, Any]:
    """Each row's value-chain grade (`first_break`, None printed as `unmeasured`) from the latest
    weekly switch review.

    Returns `{"grades": {capability: first_break}, "generated_at": ts, "reason": None}` when the
    review is readable, current and measured (an empty `grades` is then a measured "no rows"), and
    `{"grades": None, ..., "reason": why}` otherwise: unreadable, malformed, not measured (the
    monitor disabled, or failed with no rows) or older than the switch-review cadence's own
    staleness rule (`cadence_registry.stale_after_seconds`, the one rule its consumers share).
    Each of those is unmeasured, never an empty grade table.
    """
    base = state_dir or Path(
        os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator")
    )
    path = base / MATURITY_ARTIFACT

    def unmeasured(why: str, when: Any = None) -> dict[str, Any]:
        return {"grades": None, "generated_at": when, "reason": f"{path}: {why}"[:200]}

    try:
        review = json.loads(path.read_text(encoding="utf-8"))
        chain = review["value_chain"]
        rows = chain["rows"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return unmeasured(repr(exc))
    if not isinstance(chain, dict) or not isinstance(rows, list):
        return unmeasured("value_chain.rows is not a list")
    when = chain.get("generated_at")
    if chain.get("disabled") or (chain.get("errors") and not rows):
        return unmeasured("the value-chain monitor did not measure this review", when)
    if not isinstance(when, int):
        return unmeasured("the review carries no generated_at", when)
    current = _now() if now is None else now
    stale_after = cadence_registry.stale_after_seconds(
        cadence_registry.STEP_BY_KEY["switch-review"]
    )
    if current - when > stale_after:
        return unmeasured(f"the review is {(current - when) // 86400} days old", when)
    grades: dict[str, Any] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("capability"), str):
            return unmeasured(f"malformed value-chain row {str(row)[:60]}", when)
        grades[row["capability"]] = row.get("first_break")
    return {"grades": grades, "generated_at": when, "reason": None}


def maturity_line(report: dict[str, Any], maturity: dict[str, Any]) -> str:
    """The inventory's closing line: how many LIVE rows the weekly review graded.

    Fully drained it reads `maturity: N of N live rows graded ...; ungraded live rows 0`. An
    unreadable review says `unmeasured`, never `0 of N`."""
    live = [n for n, c in report["capabilities"].items() if c.get("status") not in NOT_LIVE_STATES]
    grades = maturity.get("grades")
    if grades is None:
        return f"maturity: unmeasured ({maturity.get('reason')}); live rows {len(live)}"
    # Present in the review is graded: the monitor prints a None `first_break` as `unmeasured`,
    # which is its grade word for a chain it cannot measure, not an absence.
    graded = [n for n in live if n in grades]
    when = maturity.get("generated_at")
    source = f"the {utc_date(int(when))} weekly review" if isinstance(when, int) else "the review"
    return (
        f"maturity: {len(graded)} of {len(live)} live rows graded by {source}; "
        f"ungraded live rows {len(live) - len(graded)}"
    )


def maturity_of(name: str, cap: dict[str, Any], maturity: dict[str, Any] | None) -> str:
    """One row's maturity word, from `maturity_grades`. The inventory and the capability advisor
    both print it through this function, so the two cannot disagree.

    `unmeasured` when the review is unreadable (or graded the chain unmeasurable), `not live` for a
    retired or superseded row, `not graded` for a live row the review did not list."""
    grades = (maturity or {}).get("grades")
    if grades is None:
        return "unmeasured"
    if cap.get("status") in NOT_LIVE_STATES:
        return "not live"
    return (grades[name] or "unmeasured") if name in grades else "not graded"


def format_inventory(report: dict[str, Any], maturity: dict[str, Any] | None = None) -> str:
    maturity = maturity if maturity is not None else {"grades": None, "reason": "not read"}
    lines = [
        "# Orchestrator capability inventory",
        "",
        f"Source: `{report['path']}`",
        "",
        "State is a row's admission/wiring position (`active` = routable compiled target); "
        "maturity is the weekly value-chain grade (`works` = delivers in its own situation).",
        "",
        "| Capability | Maturity (value-chain grade) | State | Liveness | Last match | Last invocation | Last success | Outcomes | Expiry | Gate / next transition |",
        "|---|---|---|---|---:|---:|---:|---:|---:|---|",
    ]
    for name, cap in sorted(report["capabilities"].items()):
        gate = cap.get("gate_reason") or ""
        if cap.get("next_transition"):
            gate = f"{gate}; next={cap['next_transition']}".strip("; ")
        grade = maturity_of(name, cap, maturity)
        lines.append(
            f"| {name} | {grade} | {cap['status']} | {classify_liveness(cap)} | "
            f"{cap.get('last_match') or ''} | {cap.get('last_invocation') or ''} | "
            f"{cap.get('last_success') or ''} | {len(cap.get('outcome_links') or [])} | "
            f"{cap.get('expiry') or ''} | {gate} |"
        )
    lines += ["", maturity_line(report, maturity)]
    return "\n".join(lines) + "\n"


def _selftest() -> None:
    with tempfile.TemporaryDirectory(prefix="capabilities-selftest-") as td:
        root = Path(td)
        features = root / "features.json"
        ledger = root / "capabilities.json"
        features.write_text(
            json.dumps(
                {
                    "old-hardened": {
                        "problem": "legacy feature",
                        "maturity": "hardened",
                        "module": "old.py",
                    }
                }
            )
        )
        migrated = migrate_features_to_capabilities(features, ledger, now=100)
        assert migrated["capabilities"]["old-hardened"]["status"] == "generated"
        assert migrated["capabilities"]["old-hardened"]["last_invocation"] is None
        assert all(cap["status"] != "active" for cap in migrated["capabilities"].values())

        stale = _blank_capability("role-triage")
        stale.update(
            {
                "status": "wired",
                "entrypoint": "roles.py:old_triage",
                "flags_defaults": {"dispatch": False},
            }
        )
        assert _reconcile_known_declarations({"role-triage": stale}, 101) is True
        assert stale["status"] == KNOWN_GATES["role-triage"]["status"]
        assert stale["entrypoint"] == KNOWN_GATES["role-triage"]["entrypoint"]
        assert stale["flags_defaults"]["ORCH_ROLE_SHADOW"] == "1"

        # Source599: reconcile an existing offload row without lifecycle or acting credit.
        offload = _blank_capability("offload")
        offload.update(
            {
                "status": "wired",
                "downstream_consumer": "No consumer — original prose row",
                "event_history": [{"type": "invocation", "run_id": "original-offload"}],
                "outcome_links": [{"run_id": "original-offload", "status": "pending"}],
            }
        )
        preserved = json.loads(json.dumps(offload))
        assert _reconcile_known_declarations(
            {"offload": offload}, 102
        ), "offload consumer reconciliation missing"
        assert "roles.py:run_prompt_agent" in offload["downstream_consumer"]
        assert "feedback.py:record_role_run" in offload["downstream_consumer"]
        assert offload["status"] == preserved["status"]
        assert offload["outcome_links"] == preserved["outcome_links"]
        assert offload["event_history"][0] == preserved["event_history"][0]
        assert offload["event_history"][-1]["type"] == "declaration_reconciled"
        assert offload["event_history"][-1]["activation_inferred"] is False
        assert offload.get("kill_switch_category") == preserved.get("kill_switch_category")
        assert not _reconcile_known_declarations(
            {"offload": offload}, 103
        ), "offload reconciliation must be idempotent"

        # A declared status is a FLOOR. Above it (`shadow` over strategy-experiments' `wired`), a status a
        # lifecycle transition set stands and one only a declaration placed follows it down; below
        # it (a row revived to `observed`), the row is lifted whoever put it there.
        declared_prompt = KNOWN_GATES["strategy-experiments"]["status"]
        for status, events, want in (
            ("shadow", [{"type": "transition", "from": "wired", "to": "shadow"}], "shadow"),
            ("shadow", [{"type": "gate_registered"}], declared_prompt),
            (
                "observed",
                [{"type": "transition", "from": "retired", "to": "observed"}],
                declared_prompt,
            ),
        ):
            row = {
                **_blank_capability("strategy-experiments"),
                "status": status,
                "event_history": events,
            }
            _reconcile_known_declarations({"strategy-experiments": row}, 102)
            assert row["status"] == want, (status, events, row["status"])

        # `load_declared` must answer with the RECONCILED view and leave the FILE alone. Both
        # halves are load-bearing: without the reconcile, a reader asserting on a declaration-owned
        # field races whoever writes it next (that is the 2026-08-21 flake); without the
        # write-freedom, a test would mutate shared live state to ask a read-only question.
        declared_path = root / "declared.json"
        drifted = _blank_capability("strategy-experiments")
        drifted.update(
            {
                "status": "shadow",
                "entrypoint": "roles.py:ancient",
                "matcher": {"kind": "evidence_gate", "name": "stale"},
            }
        )
        _write_ledger_unlocked(declared_path, {"strategy-experiments": drifted})
        before = declared_path.read_bytes()
        reconciled = load_declared(declared_path)["strategy-experiments"]
        assert reconciled["matcher"] == KNOWN_GATES["strategy-experiments"]["matcher"], reconciled[
            "matcher"
        ]
        assert (
            reconciled["entrypoint"] == KNOWN_GATES["strategy-experiments"]["entrypoint"]
        ), reconciled
        assert declared_path.read_bytes() == before, "load_declared must not write the ledger"
        # ...and the raw read must still show the drift, or the two functions have collapsed into
        # one and the caller can no longer tell disk state from declared state.
        raw = load(declared_path, create=False)["strategy-experiments"]
        assert raw["matcher"] == {"kind": "evidence_gate", "name": "stale"}, raw["matcher"]

        # `summary(create=False)` MUST REPORT THE DECLARED STATE, and must not write to get it.
        # Same root cause as the flake above, one layer out: `summary` counts `status`, which is
        # declaration-owned, so a report rendered between a code declaration changing and the next
        # reconciling `load()` would count a capability under a state the system is not acting on —
        # a report that lies about lifecycle state. The three `create=False` callers
        # (periodic_report, features.summary, dry_seam_audit) all read the SHARED LIVE ledger, so
        # the read-only half is not optional: rendering a report must never mutate it.
        summary_path = root / "summary-drift.json"
        drifted_gate = _blank_capability("completion-event-lineage")
        # The real 2026-08-21 shape (then on `redirect-apply-bootstrap`, retired 2026-11-28): `shadow`
        # on disk, `canary` in KNOWN_GATES, reconciled 08:04:50.
        drifted_gate.update({"status": "shadow", "event_history": []})
        assert KNOWN_GATES["completion-event-lineage"]["status"] == "canary", "fixture drifted"
        # CONTROL: an undeclared compiled row is outside reconciliation and its
        # disk status must survive verbatim. This is why the `create=False` readers in
        # capability_compiler.py need no change — every id it registers is forced to the
        # `capability:` prefix (capability_compiler.py:275 and :1230), a namespace disjoint from
        # KNOWN_GATES' bare slugs — and it is what keeps this fix narrow.
        assert not any(
            k.startswith("capability:") for k in KNOWN_GATES
        ), "KNOWN_GATES took a compiled id; the compiler's create=False readers now need this fix"
        compiled = _blank_capability("capability:undeclared-compiler-control")
        compiled.update({"status": "shadow", "event_history": []})
        _write_ledger_unlocked(
            summary_path,
            {
                "completion-event-lineage": drifted_gate,
                "capability:undeclared-compiler-control": compiled,
            },
        )
        summary_before = summary_path.read_bytes()
        raw_counts = summary(summary_path, create=False)
        # READ-ONLY FIRST, so the two halves fail SEPARATELY: reverting to the writing `load()` to
        # get the reconciled view trips this line, and reverting to the raw `load(create=False)`
        # trips the counts below. One assertion catching both would demonstrate neither.
        assert summary_path.read_bytes() == summary_before, "summary(create=False) must not write"
        assert raw_counts["counts_by_status"]["canary"] == 1, raw_counts["counts_by_status"]
        assert raw_counts["counts_by_status"]["shadow"] == 1, raw_counts["counts_by_status"]
        reported = raw_counts["capabilities"]["completion-event-lineage"]
        assert reported["status"] == "canary", reported["status"]
        # The row the consumers actually print must carry the declared gate fields too, or
        # `classify_liveness` in periodic_report/dry_seam_audit still answers from stale disk text.
        assert reported["matcher"] == KNOWN_GATES["completion-event-lineage"]["matcher"], reported
        assert reported["gate_reason"] == KNOWN_GATES["completion-event-lineage"]["gate_reason"]
        assert (
            raw_counts["capabilities"]["capability:undeclared-compiler-control"]["status"]
            == "shadow"
        ), "control drifted"
        # ...and the writing path is unchanged: create=True still reconciles ON DISK. (It also
        # registers every other KNOWN_GATES declaration, so assert the ROW, not a global count.)
        persisted = summary(summary_path, create=True)["capabilities"]
        assert persisted["completion-event-lineage"]["status"] == "canary", persisted
        assert summary_path.read_bytes() != summary_before, "create=True must still persist"
        assert (
            load(summary_path, create=False)["completion-event-lineage"]["status"] == "canary"
        ), "create=True did not reconcile disk"

        # A DECLARED ROW IS REGISTERED BY THE WRITING LOAD (2026-10-06), so a new declaration never
        # waits on a caller only its own deployment can run. The read-only view still seeds nothing;
        # the writing load seeds the row at its declared status with its registration event, once;
        # an overlay (no status) is never seeded; the report says so in each state.
        seed_path = root / "seed.json"
        declared_id = next(n for n, d in sorted(KNOWN_DECLARATIONS.items()) if "status" in d)
        overlay_id = next(n for n, d in sorted(KNOWN_DECLARATIONS.items()) if "status" not in d)
        _write_ledger_unlocked(
            seed_path, {"keep": {**_blank_capability("keep"), "status": "wired"}}
        )
        assert declared_id in missing_declared_rows(load_declared(seed_path)), "the reader seeded"
        first = seed_declared(seed_path)
        assert declared_id in first["seeded"] and first["missing"] == [], first
        assert "seeded" in format_seed_report(first) and declared_id in format_seed_report(first)
        seeded_row = load(seed_path, create=False)[declared_id]
        assert seeded_row["status"] == KNOWN_DECLARATIONS[declared_id]["status"] != "active"
        assert [e["type"] for e in seeded_row["event_history"]] == [DECLARED_ROW_EVENT], seeded_row
        assert overlay_id not in load(seed_path, create=False), "an overlay was seeded"
        again = seed_declared(seed_path)
        assert again["seeded"] == [] and again["missing"] == [], again
        assert "none seeded" in format_seed_report(again), format_seed_report(again)

        cap = _blank_capability("active-fixture")
        cap.update(
            {
                "status": "active",
                "owner": "orchestrator",
                "matcher": {"kind": "task_type", "equals": "implement"},
                "entrypoint": "worker.py",
                "trigger_cadence": "per dispatch",
                "output_artifact": "result.json",
                "downstream_consumer": "outcomes.py",
                "learning_sink": "feedback.outcomes",
                "activation_evidence": {
                    probe: {"passed": True, "checked_at": 100, "ref": f"probe:{probe}"}
                    for probe in ACTIVE_PROBES
                },
                "last_invocation": 100,
                "last_match": 99,
                "last_success": 100,
                "outcome_links": ["run-1"],
                "expiry": _now() + 3600,
                "kill_switch": "ORCH_FIXTURE=0",
                "rollback": {"transition": "retired"},
            }
        )
        validate_capability(cap)
        missing_entrypoint = dict(cap)
        missing_entrypoint["entrypoint"] = None
        try:
            validate_capability(missing_entrypoint)
            raise AssertionError("active capability missing entrypoint")
        except AssertionError as exc:
            assert "active capability missing entrypoint" in str(exc)

        register("active-fixture", {**cap, "status": "canary"}, ledger)
        heartbeat("active-fixture", "match", timestamp=101, path=ledger)
        heartbeat("active-fixture", "invocation", ref="run-2", timestamp=102, path=ledger)
        heartbeat("active-fixture", "success", ref="run-2", timestamp=103, path=ledger)
        heartbeat("active-fixture", "outcome", ref="run-2", timestamp=104, path=ledger)
        loaded = load(ledger)
        assert loaded["active-fixture"]["last_match"] == 101
        assert loaded["active-fixture"]["last_invocation"] == 102
        assert loaded["active-fixture"]["last_success"] == 103
        assert "run-2" in loaded["active-fixture"]["outcome_links"]

        expiring = loaded["active-fixture"]
        expiring["expiry"] = 105
        save(loaded, ledger)
        assert sweep(ledger, now=105) == ["active-fixture"]
        stored = _read_ledger_unlocked(ledger)["capabilities"]
        assert stored["active-fixture"]["status"] == "retired"

    # --- Layer 1: usage rate, evidence debt, unblock classification (2026-08-09) -------------
    now = 1_800_000_000
    day = 86400

    def _cap(**over):
        base = _blank_capability("fixture")
        base.update(over)
        return base

    # usage_rate counts only events INSIDE the window: a burst last year must not read as current.
    windowed = _cap(
        event_history=[
            {"type": "invocation", "timestamp": now - 2 * day},
            {"type": "invocation", "timestamp": now - 3 * day},
            {"type": "outcome", "timestamp": now - 3 * day},
            {"type": "invocation", "timestamp": now - 400 * day},  # outside the window
        ]
    )
    rate = usage_rate(windowed, now=now, window_days=28)
    assert rate["invocations"] == 2 and rate["outcomes"] == 1, rate
    assert rate["invocations_per_week"] == 0.5, rate  # 2 over 4 weeks
    assert rate["age_days"] == 400, rate  # age spans the FULL history

    # evidence_debt turns "gated" into a number, and flags when volume alone cannot help.
    # Feedable requires BOTH: a threshold code can check (Layer 2) and evidence still short of it.
    gated = _cap(
        status="shadow",
        gate_reason="advisory only",
        gate_criteria={"min_independent_durable_reuse": 3},
        causal_evidence={
            "readiness": {
                "durable_subjects": ["a"],
                "terminal_outcomes": 1,
                "failures": 0,
                "rework": 0,
                "latest_evidence_ts": now - 3600,
                "ready": False,
            }
        },
    )
    debt = evidence_debt(gated)
    assert debt["durable_reuses"] == 1 and debt["required"] == 3 and debt["remaining"] == 2, debt
    assert not debt["blocked_by"], debt
    act = unblock(gated, now=now)
    assert act["feed"] is True and "2 more" in act["blocker"], act  # the one feedable case

    # A recorded failure breaches a zero-tolerance bound: more volume will NOT lift the gate,
    # so the acquisition lane must NOT be told to feed it.
    broken = _cap(
        status="shadow",
        gate_reason="advisory only",
        causal_evidence={
            "readiness": {
                "durable_subjects": ["a", "b", "c"],
                "failures": 1,
                "rework": 0,
                "ready": False,
            }
        },
    )
    assert evidence_debt(broken)["blocked_by"], evidence_debt(broken)
    assert unblock(broken, now=now)["feed"] is False, "failed gates must not be fed"

    # A DEFAULT-OFF SWITCH MUST NOT BE FED EITHER. The sibling assertion above covers a FAILED gate;
    # this covers a gate that is fine but held closed by a documented default-off flag. Feeding it
    # manufactures work the capability cannot execute, so the durable reuse it needs can never be
    # produced and the same capability is fed every cycle forever -- the drain blocked by the very
    # switch the feed ignored. The remaining count must still be REPORTED, so the capability stays
    # visible as evidence-starved rather than disappearing from the queue.
    gated_off = dict(
        gated,
        kill_switch="restore documented default-off gate",
        evidence_threshold={"independent_durable_reuse": 3},
    )
    off = unblock(gated_off, now=now)
    assert off["feed"] is False, ("a documented default-off switch cannot be fed", off)
    assert "default-off switch" in off["blocker"], off
    assert "more independent durable reuse" in off["blocker"], (
        "the evidence debt must still be reported, not hidden",
        off,
    )
    assert "owner decision" in off["action"], off
    # And a capability with the SAME debt but no default-off switch stays feedable, so the guard
    # narrows nothing it should not.
    assert unblock(dict(gated_off, kill_switch="disable via config"), now=now)["feed"] is True

    # Satisfied thresholds surface as READY TO LIFT, and are not fed further.
    ready = _cap(
        status="shadow",
        gate_reason="advisory only",
        gate_criteria={"min_independent_durable_reuse": 3},
        causal_evidence={
            "readiness": {
                "durable_subjects": ["a", "b", "c"],
                "terminal_outcomes": 3,
                "failures": 0,
                "rework": 0,
                "latest_evidence_ts": now - 3600,
                "ready": True,
            }
        },
    )
    assert unblock(ready, now=now)["action"].startswith("READY TO LIFT")
    assert unblock(ready, now=now)["feed"] is False

    # A measurement gap must never be fed — more runs would only add unmeasured runs.
    unmeasured = _cap(status="wired", last_invocation=now - day, last_match=now - 2 * day)
    gap = unblock(unmeasured, now=now)
    assert gap["feed"] is False and "MEASUREMENT gap" in gap["action"], gap

    # Never matched => UNREALIZED (needs a trigger), never a retirement default. Owner direction:
    # the purpose is to maximize capability use, so silence means "not yet wired", not "kill it".
    stale = _cap(
        status="generated", event_history=[{"type": "migrated", "timestamp": now - 200 * day}]
    )
    old = unblock(stale, now=now)
    assert old["needs_trigger"] is True and old["feed"] is False, old
    assert old["retire_candidate"] is False, "long dormancy must not auto-propose retirement"
    assert "still wanted" in old["action"], old  # long-unused still prompts a check
    fresh = _cap(
        status="generated", event_history=[{"type": "migrated", "timestamp": now - 5 * day}]
    )
    young = unblock(fresh, now=now)
    assert young["needs_trigger"] is True and "still wanted" not in young["action"], young
    # A capability that HAS a trigger is not in the enablement queue, even before work matches it.
    wired_trigger = _cap(
        status="generated",
        matcher={"field": "task_type", "operator": "in", "value": ["testgen"]},
        event_history=[{"type": "migrated", "timestamp": now - 200 * day}],
    )
    wt = unblock(wired_trigger, now=now)
    assert wt["needs_trigger"] is False, "a declared trigger must not read as 'needs a trigger'"
    assert "no work has matched" in wt["blocker"], wt
    # Every branch must expose the key so the enablement queue is never silently empty.
    for probe in (stale, fresh, unmeasured, gated, ready, broken):
        assert "needs_trigger" in unblock(probe, now=now), probe.get("status")

    # Running at volume with outcomes => promotable, not a dead-upstream hunt (the abcd-experiment
    # case: 21 invocations/week and 143 outcomes were reported as 'find the dead producer').
    busy = _cap(
        status="generated",
        outcome_links=["r1", "r2"],
        event_history=[{"type": "invocation", "timestamp": now - day}] * 5,
    )
    busy_act = unblock(busy, now=now)
    assert busy_act["blocker"].startswith("running with evidence"), busy_act
    assert busy_act["feed"] is False, busy_act

    # --- Module version ADOPTION: unblock lineage without breaking immutability (2026-08-09) ---
    with tempfile.TemporaryDirectory(prefix="capabilities-adopt-selftest-") as td:
        droot = Path(td)
        ledger = droot / "capabilities.json"
        src = droot / "some_lane.py"
        src.write_text("# v1\n")
        rec = _blank_capability("some-lane")
        rec["status"] = "generated"
        rec["entrypoint"] = "some_lane.py"
        ghostrec = _blank_capability("ghost-lane")
        ghostrec["status"] = "generated"
        ghostrec["entrypoint"] = "Elsewhere/not_here.py"
        save({"some-lane": rec, "ghost-lane": ghostrec}, ledger)

        first = adopt_module_version("some-lane", path=ledger, root=droot)
        assert first["adopted"] and first["capability_version_id"], first
        stored = load(ledger)["some-lane"]
        assert stored["target_kind"] == "module", stored
        assert stored["artifact_hash"] and stored["lifecycle_policy_hash"], stored
        # Idempotent: adopting again changes nothing.
        again = adopt_module_version("some-lane", path=ledger, root=droot)
        assert again["adopted"] is False and again["reason"] == "already current", again
        assert load(ledger)["some-lane"]["capability_version_id"] == first["capability_version_id"]

        # IMMUTABILITY HOLDS: source change is reported as drift, never rewritten in place.
        src.write_text("# v2 — changed\n")
        drift = adopt_module_version("some-lane", path=ledger, root=droot)
        assert drift["adopted"] is False and drift["reason"] == "version_drift", drift
        assert drift["source_version_id"] != drift["current_version_id"], drift
        assert (
            load(ledger)["some-lane"]["capability_version_id"] == first["capability_version_id"]
        ), "drift must not silently rewrite an established version"

        # An unresolvable entrypoint refuses adoption rather than hashing a placeholder.
        ghost = adopt_module_version("ghost-lane", path=ledger, root=droot)
        assert ghost["adopted"] is False and "does not resolve" in ghost["reason"], ghost
        assert load(ledger)["ghost-lane"]["capability_version_id"] is None, ghost

        # Adoption does NOT activate: routing still requires status=='active'.
        adopted_cap = load(ledger)["some-lane"]
        assert adopted_cap["status"] == "generated", "adoption must not promote"
        decision = capability_routing_decision(
            {"repository": "o/r", "task_type": "review", "lane": "opener"},
            capabilities_by_id={
                "some-lane": {
                    **adopted_cap,
                    "matcher": {"field": "task_type", "operator": "in", "value": ["review"]},
                }
            },
            seed=1,
        )
        assert decision["eligible_capability_ids"] == [], "lineage alone must not make it eligible"
        assert decision["rejection_reasons"]["some-lane"] == ["status:generated"], decision

        bulk = adopt_all_module_versions(path=ledger, root=droot)
        assert "ghost-lane" in bulk["skipped"], bulk

    # --- Matcher evaluation FAILS CLOSED (2026-08-09) ----------------------------------------
    trig = {"repository": "o/r", "task_type": "review", "lane": "opener"}
    # The work-routed shape is evaluated exactly.
    assert _matches_trigger(
        {"matcher": {"field": "task_type", "operator": "in", "value": ["review"]}}, trig
    ) == (True, [])
    miss = _matches_trigger(
        {"matcher": {"field": "task_type", "operator": "in", "value": ["codemod"]}}, trig
    )
    assert miss == (False, ["task_type_mismatch"]), miss
    # THE BUG THIS FIXES: shapes the evaluator cannot assess must NOT pass. Each of these used to
    # return (True, []) — matching every trigger in the fleet.
    for matcher, reason in (
        ({"kind": "role", "equals": "triage"}, "role_not_in_trigger"),
        ({"kind": "evidence_gate", "name": "x"}, "evidence_gate_not_in_trigger"),
        (
            {"kind": "env", "name": "ORCH_DEFINITELY_UNSET", "equals": "1"},
            "env_mismatch:ORCH_DEFINITELY_UNSET",
        ),
        ({"kind": "evidence_gate"}, "matcher_kind_missing_expected_value:evidence_gate"),
        ({"field": "nonexistent_field", "value": ["x"]}, "unknown_matcher_field:nonexistent_field"),
        ({"totally_unknown_key": "x"}, "unknown_matcher_key:totally_unknown_key"),
    ):
        matched, reasons = _matches_trigger({"matcher": matcher}, trig)
        assert matched is False and reasons == [reason], (matcher, matched, reasons)
    # GENERALISED KINDS: a kind matches a same-named trigger field, so adding a trigger kind is a
    # caller-side change. Each of these was permanently unmatchable before 2026-08-09.
    for kind, expected_key, value in (
        ("feedback_event", "name", "record_run"),
        ("evidence_gate", "name", "ready_for_supervised_apply"),
        ("supervised_trial", "name", "sol-terra-luna"),
        ("experiment_phase", "equals", "evaluated"),
        ("tick_phase", "name", "capacity"),
        ("transport", "name", "offload"),
    ):
        m = {"kind": kind, expected_key: value}
        assert _matches_trigger({"matcher": m}, {**trig, kind: value}) == (True, []), m
        miss = _matches_trigger({"matcher": m}, {**trig, kind: "something-else"})
        assert miss == (False, [f"{kind}_mismatch"]), (m, miss)
        # Absent context is still a non-match, never a pass.
        assert _matches_trigger({"matcher": m}, trig) == (False, [f"{kind}_not_in_trigger"]), m
    # No matcher means nothing can route here — not "everything routes here".
    assert _matches_trigger({}, trig) == (False, ["no_matcher_declared"])
    # A role matcher DOES match once the trigger carries the role.
    assert _matches_trigger(
        {"matcher": {"kind": "role", "equals": "triage"}}, dict(trig, role="triage")
    ) == (True, [])
    # Routing must not become eligible purely because a matcher is unevaluatable.
    decision = capability_routing_decision(
        trig,
        capabilities_by_id={
            "ghost": {
                **_blank_capability("ghost"),
                "status": "active",
                "matcher": {"kind": "evidence_gate", "name": "x"},
                "capability_version_id": "v1",
                "artifact_hash": "h",
                "lifecycle_policy_hash": "p",
            }
        },
        seed=1,
    )
    assert decision["eligible_capability_ids"] == [], decision
    assert decision["rejection_reasons"]["ghost"] == ["evidence_gate_not_in_trigger"], decision

    # --- Layer 2: gate readiness for ANY status, silence never passes (2026-08-09) -----------
    def _gate(readiness=None, **over):
        cap = _cap(
            status="shadow",
            gate_reason="advisory only",
            evidence_threshold="five linked outcomes, three durable",
            **over,
        )
        cap["causal_evidence"] = {"readiness": readiness or {}}
        return cap

    # An UNGATED capability is simply not gated — not "ready".
    assert gate_readiness(_cap(status="shadow"), now=now) == {
        "gated": False,
        "ready": False,
        "criteria": {},
        "unevaluated": [],
        "reason": "not gated",
    }

    # Prose-only threshold: evaluable evidence exists, but nothing encoded it => NEVER ready.
    prose = _gate(
        {
            "durable_subjects": ["a", "b", "c"],
            "terminal_outcomes": 9,
            "failures": 0,
            "rework": 0,
            "latest_evidence_ts": now - 3600,
        }
    )
    pg = gate_readiness(prose, now=now)
    assert pg["gated"] and not pg["ready"] and not pg["encoded"], pg
    assert "prose only" in pg["reason"], pg
    assert unblock(prose, now=now)["feed"] is False, "an uncheckable gate must not be fed"

    # Encoded + satisfied => ready.
    enc = _gate(
        {
            "durable_subjects": ["a", "b", "c"],
            "terminal_outcomes": 5,
            "failures": 0,
            "rework": 0,
            "latest_evidence_ts": now - 3600,
        },
        gate_criteria={"min_linked_outcomes": 5, "min_independent_durable_reuse": 3},
    )
    eg = gate_readiness(enc, now=now)
    assert eg["encoded"] and eg["ready"], eg
    assert unblock(enc, now=now)["action"].startswith("READY TO LIFT")

    # Encoded but one bound unmet => not ready, and the SPECIFIC bound is named.
    short = _gate(
        {
            "durable_subjects": ["a", "b", "c"],
            "terminal_outcomes": 2,
            "failures": 0,
            "rework": 0,
            "latest_evidence_ts": now - 3600,
        },
        gate_criteria={"min_linked_outcomes": 5, "min_independent_durable_reuse": 3},
    )
    sg = gate_readiness(short, now=now)
    assert not sg["ready"] and sg["unmet"] == ["linked_outcomes"], sg

    # A criterion the causal record cannot supply keeps the gate un-auto-liftable BY DESIGN,
    # even when every countable bound is already satisfied.
    ext = _gate(
        {
            "durable_subjects": ["a", "b", "c"],
            "terminal_outcomes": 9,
            "failures": 0,
            "rework": 0,
            "latest_evidence_ts": now - 3600,
        },
        gate_criteria={
            "min_independent_durable_reuse": 3,
            "requires": ["exploration_review_recommendation"],
        },
    )
    xg = gate_readiness(ext, now=now)
    assert xg["encoded"] and not xg["ready"] and xg["unevaluated"], xg
    assert "exploration_review_recommendation" in xg["unevaluated"][0], xg
    assert unblock(ext, now=now)["feed"] is False, "un-evaluable gates must not be fed"

    # An unrecognised criterion must not be silently ignored into a pass.
    bogus = _gate(
        {
            "durable_subjects": ["a", "b", "c"],
            "terminal_outcomes": 9,
            "failures": 0,
            "rework": 0,
            "latest_evidence_ts": now - 3600,
        },
        gate_criteria={"min_independent_durable_reuse": 3, "vibes_are_good": True},
    )
    assert not gate_readiness(bogus, now=now)["ready"], "unknown criteria must block readiness"

    # A COUNTABLE `requires` is evaluated like a bound and printed with its own line: short is
    # unmet with the count, met can make the gate ready, unmeasured stays unevaluated (never zero).
    countable = dict(
        ext,
        capability_id="selftest-countable",
        gate_criteria={"min_independent_durable_reuse": 3, "requires": ["counted_thing"]},
    )
    saved = dict(COUNTABLE_REQUIREMENTS)

    def _fixed(met: bool | None, line: str) -> Callable[[dict[str, Any], int], dict[str, Any]]:
        def evaluate(_policy: dict[str, Any], _now: int) -> dict[str, Any]:
            return {"met": met, "measured": met is not None, "line": line}

        return evaluate

    try:
        for met, line in ((False, "unmet: 4 of 10 judged"), (True, "met"), (None, "unmeasured: x")):
            COUNTABLE_REQUIREMENTS[("selftest-countable", "counted_thing")] = _fixed(met, line)
            cg = gate_readiness(countable, now=now)
            assert gate_policy(countable)["requires"] == [], cg
            assert cg["ready"] is (met is True), cg
            if met is False:
                assert cg["reason"] == "unmet: counted_thing — unmet: 4 of 10 judged", cg
            if met is None:
                assert cg["unevaluated"] == ["counted_thing unmeasured: x"], cg
    finally:
        COUNTABLE_REQUIREMENTS.clear()
        COUNTABLE_REQUIREMENTS.update(saved)

    # Gate readiness is status-independent: the same evidence reads the same on wired/canary.
    for status in ("wired", "canary", "shadow"):
        variant = dict(enc, status=status)
        assert gate_readiness(variant, now=now)["ready"], status

    report = usage_report(
        {
            "capabilities": {
                "g": gated,
                "r": ready,
                "u": unmeasured,
                "s": stale,
                "p": prose,
                "e": enc,
            }
        },
        now=now,
    )
    assert report["ready_to_lift"] == ["e", "r"] and report["worth_feeding"] == ["g"], report
    assert report["measurement_gaps"] == ["u"] and report["needs_trigger"] == ["s"], report
    assert report["retire_candidates"] == [], "dormancy must never auto-propose retirement"
    assert report["threshold_undefined"] == ["p"], report
    assert sorted(report["gate_encoded"]) == ["e", "g", "r"], report
    text_rl = format_usage_report(report)
    # A frequently-invoked capability WITH outcome evidence must not read as a measurement gap
    # just because its newest invocation postdates its newest outcome (outcomes lag by design).
    lag = _blank_capability("lagging")
    lag["status"] = "shadow"
    lag["last_match"] = 1000
    lag["last_invocation"] = 9_000_000  # invoked just now
    lag["outcome_links"] = ["run-a", "run-b"]  # ...and it HAS linked outcomes
    lag["event_history"] = [{"type": "outcome", "timestamp": 5_000_000}]
    assert classify_liveness(lag) != "invoked_without_outcomes", classify_liveness(lag)
    # With NO outcome evidence at all it correctly still reports the gap.
    dry: dict[str, Any] = dict(lag, outcome_links=[], event_history=[])
    assert classify_liveness(dry) == "invoked_without_outcomes", classify_liveness(dry)

    assert "READY TO LIFT" in text_rl
    # The zero must carry its reachable denominator, so an immovable 0 cannot read as a failure.
    assert "machine-checkable" in text_rl, text_rl[:400]
    assert "prose no code can check" in text_rl
    if report.get("threshold_undefined"):
        assert f"reachable for {len(report['gate_encoded'])} of" in text_rl, text_rl[:600]
    # With every gate encoded, the report must NOT print "the other 0 state their threshold in
    # prose" — a zero-count sentence that reads as nonsense. It must say what actually holds them.
    for cap in report["rows"]:
        cap.setdefault("gate", {})
    if not report.get("threshold_undefined"):
        assert "the other 0 state" not in text_rl, text_rl[:400]

    # ---- ATTRIBUTABLE-FAILURE TALLY (added 2026-09-01) -----------------------------------
    # The measured defect: 96 remote keepalive PRs closed unmerged (blanket adjudicated
    # FAIL/abandoned, failure_class=None) plus 8 advisory self-edges trained role-triage's
    # routing prior to ~1/106 and pinned its gate at "104 failure(s) over the max of 0" —
    # a permanently unsatisfiable promotion gate fed by non-failures. Both consumers
    # (_causal_readiness and reconcile_causal_lifecycle) now count feedback's tally_class,
    # the single per-row classification, so they cannot drift apart.
    def _mk_row(tally, *, subject="s", rework=False, ts=1_700_000_000):
        return {
            "edge_id": f"e-{tally}-{subject}",
            "subject_id": subject,
            "target_run_id": f"run-{subject}",
            "target_event_id": f"event-{subject}",
            "source_event_id": f"src-event-{subject}",
            "source_run_id": f"src-run-{subject}",
            "merged": None,
            "failure_class": None,
            "cost": {},
            "accepted_consumption": tally != "",
            "counterfactual": False,
            "outcome_verdict": None,
            "durability": None,
            "profile_attempt_ids": [],
            "terminal_outcome": tally in ("success", "failure", "churn_unattributed"),
            "durable_success": tally == "success",
            "tally_class": tally,
            "rework": rework,
            "regression": False,
            "observed_ts": ts,
            "acceptance_gate_id": None,
        }

    synthetic = [
        _mk_row("success", subject="s1"),
        _mk_row("success", subject="s2"),
        _mk_row("failure", subject="s3"),
        _mk_row("churn_unattributed", subject="s4"),
        _mk_row("churn_unattributed", subject="s5"),
        _mk_row("churn_unattributed", subject="s6"),
        _mk_row("advisory_self", subject="s7"),
        _mk_row("", subject="s8"),
    ]
    fake_cap: dict[str, Any] = {"lifecycle_policy": {}}
    ready = _causal_readiness(fake_cap, synthetic, 1_700_000_100)
    assert ready["failures"] == 1, (
        "only the attributable row may count as failure; churn counted again would recreate "
        f"the 104-failure artifact: {ready['failures']}"
    )
    assert ready["churn_unattributed"] == 3, ready
    assert ready["advisory_self_edges"] == 1, ready
    # advisory_self rows are accepted consumptions but not terminal tallies
    assert ready["accepted_consumptions"] == 7 and ready["terminal_outcomes"] == 6, ready
    # the excluded classes are REPORTED — a tally that cannot say what it declined to count
    # is the silent no-op class again
    for key in ("churn_unattributed", "advisory_self_edges"):
        assert key in ready, f"exclusion {key} must be visible in readiness"
    # the naming convention feedback's advisory_self relies on (capability role-<name> for a
    # role run named <name>) is pinned against the in-code offer table, not assumed:
    import capability_advisor as _ca
    import roles as _roles

    _role_ids = {f"role-{name}" for name in _roles.ROLE_REGISTRY}
    _known = set(_ca.HOW_TO_USE)
    assert _role_ids <= _known, (
        "role registry and role-<name> capability ids have diverged; feedback.advisory_self "
        f"relies on this convention: missing {sorted(_role_ids - _known)}"
    )

    # rollback_pending drains with its own evidence: set by a regression row, cleared —
    # with a NAMED event — when a later review of the same lineage finds none, because the
    # only other clear path requires a routable predecessor and the flag rejects routing
    # while it stands (the one-way-latch shape, measured live on role-triage).
    import tempfile as _tf

    import feedback as _fb

    with _tf.TemporaryDirectory(prefix="rollback-drain-selftest-") as _td:
        _ledger = Path(_td) / "capabilities.json"
        _probe = _blank_capability("latch-probe")
        _probe["status"] = "shadow"
        _probe["capability_version_id"] = "capability-version:latchprobe"
        _probe["artifact_hash"] = "sha256:latchprobe"
        _probe["lifecycle_policy_hash"] = "sha256:latchprobe"
        save({"latch-probe": _probe}, _ledger)

        def _regressing(*_a, **_k):
            row = _mk_row("failure", subject="g1")
            row["regression"] = True
            return [row]

        def _drained(*_a, **_k):
            return [_mk_row("churn_unattributed", subject="g1")]

        _orig_evidence = _fb.capability_causal_evidence
        try:
            _fb.capability_causal_evidence = _regressing
            first = reconcile_causal_lifecycle("latch-probe", path=_ledger, timestamp=1_700_000_200)
            assert first.get("rollback_pending"), "a regression row must set the pending flag"
            _fb.capability_causal_evidence = _drained
            second = reconcile_causal_lifecycle(
                "latch-probe", path=_ledger, timestamp=1_700_000_300
            )
            assert not second.get("rollback_pending"), (
                "pending must drain when its own regression evidence does — a flag only a "
                "nonexistent predecessor can clear is the one-way latch this exists to kill: "
                + str(second.get("rollback_pending"))
            )
            _stored = load(_ledger, create=False)["latch-probe"]
            _cleared = [
                e for e in _stored["event_history"] if e["type"] == "rollback_pending_cleared"
            ]
            assert (
                _cleared and "reclassification" in _cleared[-1]["reason"]
            ), "the clear must be a NAMED event, never a silent field wipe: " + str(_cleared)
        finally:
            _fb.capability_causal_evidence = _orig_evidence

    print(
        "capabilities.py rollback-drain selftest: OK (pending set by regression evidence "
        "drains with it, through a named event, and a pending written by other machinery "
        "is left alone)"
    )
    print(
        "capabilities.py attributable-failure selftest: OK (churn and advisory self-edges are "
        "excluded from alpha/beta and named in the readiness view, one tally_class feeds both "
        "consumers, and the role-id naming convention is pinned)"
    )
    _selftest_renewal()
    _selftest_maturity()
    _selftest_read_cache()
    _selftest_shared_read_lock()
    _selftest_split_invocations()
    print(
        "capabilities.py selftest: OK (+ usage rate / evidence debt / unblock classification, "
        "gate readiness w/ never-pass-on-silence)"
    )


def _selftest_split_invocations() -> None:
    """A trial is told apart by its ref alone, from the history alone, and a tie goes to the later."""
    history = [
        {"type": "invocation", "timestamp": 100, "ref": "x.main"},
        {"type": "invocation", "timestamp": 300, "ref": ADVICE_REF_PREFIX + "0123456789ab"},
        {"type": "success", "timestamp": 400, "ref": "x.main"},
        {"type": "invocation", "timestamp": 300},  # no ref is not a trial
        {"type": "match", "timestamp": 500, "ref": ADVICE_REF_PREFIX + "0123456789ab"},
    ]
    split = split_invocations({"last_invocation": 900, "event_history": history})
    assert split == {"trial": [300], "other": [100, 300], "newest": (300, False)}, split
    tied_trial = split_invocations({"event_history": history[:2] + history[3:4] + history[1:2]})
    assert tied_trial["newest"] == (300, True), "a tie goes to the later-recorded event"
    empty = split_invocations({"last_invocation": 900})
    assert empty == {"trial": [], "other": [], "newest": None}, "the field is never an event"
    print(
        "capabilities.py split-invocations selftest: OK (an advice: ref is a trial and nothing "
        "else is, only invocation events count, a tie goes to the later event, the field is unread)"
    )


def _selftest_read_cache() -> None:
    """An unchanged ledger is parsed once, every rewrite is seen, and no caller shares a copy."""
    real_json = json

    class _Counting:
        parses = 0

        def __getattr__(self, name: str) -> Any:
            return getattr(real_json, name)

        def loads(self, *args: Any, **kwargs: Any) -> Any:
            type(self).parses += 1
            return real_json.loads(*args, **kwargs)

    with tempfile.TemporaryDirectory(prefix="capabilities-cache-") as td:
        path = Path(td) / "capabilities.json"
        row = _blank_capability("cache-row")
        row["notes"] = "aaaa"
        save({"cache-row": row}, path)
        globals()["json"] = _Counting()
        try:
            first = load(path, create=False)
            for _ in range(4):
                assert load(path, create=False) == first
            assert _Counting.parses == 1, f"an unchanged ledger was parsed {_Counting.parses} times"
            first["cache-row"]["notes"] = "mutated"
            assert load(path, create=False)["cache-row"]["notes"] == "aaaa", "a copy was shared"
            # Same length, written in place, mtime put back: the case a stat-keyed cache misses.
            before = path.stat()
            raw = path.read_bytes()
            with path.open("r+b") as handle:
                handle.write(raw.replace(b'"aaaa"', b'"bbbb"'))
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            assert load(path, create=False)["cache-row"]["notes"] == "bbbb", "a stale ledger"
        finally:
            globals()["json"] = real_json
    print(
        "capabilities.py read-cache selftest: OK (an unchanged ledger is parsed once, a mutated "
        "result is never shared, and a same-size rewrite with its mtime restored is still seen)"
    )


def _selftest_shared_read_lock() -> None:
    """A read shares the lock with other readers and keeps writers out; a write keeps out both."""

    def probe(lock: Path) -> tuple[bool, bool]:
        """(could another reader take it, could a writer take it) — never blocking."""
        out = []
        for op in (fcntl.LOCK_SH, fcntl.LOCK_EX):
            with lock.open("a+") as handle:
                try:
                    fcntl.flock(handle.fileno(), op | fcntl.LOCK_NB)
                except BlockingIOError:
                    out.append(False)
                else:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                    out.append(True)
        return out[0], out[1]

    with tempfile.TemporaryDirectory(prefix="capabilities-lock-") as td:
        path = Path(td) / "capabilities.json"
        lock = path.with_name(path.name + ".lock")
        save({"lock-row": _blank_capability("lock-row")}, path)
        seen: list[tuple[str, tuple[bool, bool]]] = []
        real_read, real_write = Path.read_bytes, globals()["_write_ledger_unlocked"]

        def probing_read(self: Path) -> bytes:
            if self == path:
                seen.append(("read", probe(lock)))
            return real_read(self)

        def probing_write(where: Path, caps: dict[str, dict[str, Any]]) -> None:
            seen.append(("write", probe(lock)))
            real_write(where, caps)

        Path.read_bytes = probing_read  # type: ignore[method-assign]
        globals()["_write_ledger_unlocked"] = probing_write
        try:
            load(path, create=False)
            save({"lock-row": _blank_capability("lock-row")}, path)
        finally:
            Path.read_bytes = real_read  # type: ignore[method-assign]
            globals()["_write_ledger_unlocked"] = real_write
    assert seen == [("read", (True, False)), ("write", (False, False))], seen
    print(
        "capabilities.py shared-lock selftest: OK (a read lets another reader in and keeps a writer "
        "out; a write keeps out both)"
    )


def _selftest_renewal() -> None:
    """A timeout can be renewed with evidence, and a decision cannot be renewed at all."""
    with tempfile.TemporaryDirectory(prefix="capabilities-renewal-") as td:
        ledger = Path(td) / "capabilities.json"
        # A KNOWN_GATES row: gated, so a LIVE row must carry next_transition. (thompson-hybrid-
        # routing until its gate was cleared on 2026-12-08.)
        name = "live-keepalive-supervisor"
        row = {**_blank_capability(name), **json.loads(json.dumps(KNOWN_GATES[name]))}
        row.update(expiry=1_000, activation_deadline=1_000, next_transition="retired")
        save({name: row}, ledger)
        assert sweep(ledger, now=1_000) == [name]
        # THE GAP: the only way back out of `retired` fails for a gate row before it is even
        # re-retired, because the timeout cleared the next_transition every live gate must carry.
        try:
            transition(name, "observed", reason="by hand", path=ledger, timestamp=1_001)
        except AssertionError as exc:
            assert "next_transition" in str(exc), exc
        else:
            raise AssertionError("a transition revived an expiry-retired gate row")
        retired_bytes = ledger.read_bytes()
        for reason, refs in (
            ("", ["pr#1"]),
            ("still runs", []),
            ("still runs", ["  "]),
            (RENEW_REASON_PLACEHOLDER, ["pr#1"]),
            ("still runs", [RENEW_EVIDENCE_PLACEHOLDER]),
        ):
            try:
                renew(name, reason=reason, evidence_refs=refs, path=ledger, timestamp=2_000)
            except ValueError:
                continue
            raise AssertionError(f"renewed without a reason and evidence: {reason!r} {refs!r}")
        assert ledger.read_bytes() == retired_bytes, "a refused renewal wrote the ledger"
        out = renew(
            name,
            reason="still runs",
            evidence_refs=["ledger:redirect"],
            path=ledger,
            timestamp=2_000,
        )
        stored = load(ledger, create=False)[name]
        assert out["revived_from"] == "retired", out
        assert stored["status"] == KNOWN_GATES[name]["status"], stored["status"]
        assert stored["next_transition"] == "retired", stored["next_transition"]
        fresh = 2_000 + GATED_TTL_DAYS * 86400
        assert stored["expiry"] == stored["activation_deadline"] == fresh, stored
        assert stored["event_history"][-1]["type"] == RENEWAL_EVENT, stored["event_history"][-1]
        assert stored["event_history"][-1]["previous_expiry"] == 1_000
        # NO STACKING: the same moment again would not extend anything, so it is refused.
        try:
            renew(name, reason="again", evidence_refs=["x"], path=ledger, timestamp=2_000)
        except ValueError as exc:
            assert "would not extend" in str(exc), exc
        else:
            raise AssertionError("a second renewal at the same moment stacked")
        # A DECISION IS NOT A TIMEOUT, even worded exactly like one: `transition` takes any reason,
        # so the timeout's own words must not be what makes a retirement renewable.
        transition(name, "retired", reason=EXPIRY_RETIREMENT_REASON, path=ledger, timestamp=3_000)
        try:
            renew(name, reason="undo", evidence_refs=["x"], path=ledger, timestamp=4_000)
        except ValueError as exc:
            assert "decision" in str(exc), exc
        else:
            raise AssertionError("a renewal undid a deliberate retirement worded like the timeout")
        # AN ARTIFACT'S EXPIRY IS NOT THE LEDGER'S: the target enforces its own lifecycle date.
        artifact = {
            **_blank_capability("generated"),
            "expiry": 5_000,
            "activation_evidence": {"role_manifest_hash": "manifest:1"},
        }
        blocker = renewal_blocker(artifact, now=4_000)
        assert blocker and "role_manifest_hash" in blocker, blocker
    print(
        "capabilities.py renewal selftest: OK (the old way back fails, evidence required, an "
        "expiry retirement revives to its prior status, renewals never stack, a decision stays "
        "even worded like the timeout, an artifact-owned expiry is refused)"
    )


def _selftest_maturity() -> None:
    """Maturity is read from the weekly review; unreadable is unmeasured; drained prints 0."""
    with tempfile.TemporaryDirectory(prefix="capabilities-maturity-") as td:
        root = Path(td)
        rows: dict[str, dict[str, Any]] = {
            "a": {**_blank_capability("a"), "status": "generated"},
            "b": {**_blank_capability("b"), "status": "wired"},
            "gone": {**_blank_capability("gone"), "status": "retired"},
        }
        report = {"path": "fixture", "capabilities": rows}
        missing = maturity_grades(root)
        assert missing["grades"] is None and missing["reason"], missing
        line = maturity_line(report, missing)
        assert line.startswith("maturity: unmeasured") and " of " not in line, line
        (root / MATURITY_ARTIFACT).write_text(
            json.dumps(
                {
                    "value_chain": {
                        "generated_at": 1_797_811_200,
                        "rows": [
                            {"capability": "a", "first_break": "works"},
                            {"capability": "b", "first_break": "not_acted_on"},
                            {"capability": "u", "first_break": None},
                        ],
                    }
                }
            ),
            encoding="utf-8",
        )
        week = cadence_registry.stale_after_seconds(cadence_registry.STEP_BY_KEY["switch-review"])
        fresh = 1_797_811_200 + 3600
        read = maturity_grades(root, now=fresh)
        assert read["grades"] == {"a": "works", "b": "not_acted_on", "u": None}, read
        # Every way a review can fail to MEASURE is unmeasured, never an empty grade table (which
        # would print a measured "0 of N"). A stale review is past the cadence's own stale rule.
        assert maturity_grades(root, now=1_797_811_200 + week + 1)["grades"] is None
        assert maturity_grades(root, now=1_797_811_200 + week)["grades"] is not None
        good = json.loads((root / MATURITY_ARTIFACT).read_text(encoding="utf-8"))
        for broken in (
            {"disabled": True, "rows": []},
            {"errors": ["Value-chain report failed: boom"], "rows": []},
            {"rows": {"a": {"first_break": "works"}}},
            {"rows": ["a"]},
            {"rows": [{"first_break": "works"}]},
            {"generated_at": None},
        ):
            chain = {**good["value_chain"], **broken}
            (root / MATURITY_ARTIFACT).write_text(
                json.dumps({"value_chain": chain}), encoding="utf-8"
            )
            got = maturity_grades(root, now=fresh)
            assert got["grades"] is None and got["reason"], (broken, got)
        # Partial errors beside real rows keep their grades; a measured empty list stays measured.
        for kept, want in (
            ({"errors": ["one reader failed"]}, read["grades"]),
            ({"rows": []}, {}),
        ):
            chain = {**good["value_chain"], **kept}
            (root / MATURITY_ARTIFACT).write_text(
                json.dumps({"value_chain": chain}), encoding="utf-8"
            )
            assert maturity_grades(root, now=fresh)["grades"] == want, kept
        (root / MATURITY_ARTIFACT).write_text(json.dumps(good), encoding="utf-8")
        # Fully drained, by construction: every live row graded prints a measured zero.
        assert maturity_line(report, read).endswith("ungraded live rows 0"), maturity_line(
            report, read
        )
        text = format_inventory(report, read)
        assert "| a | works | generated |" in text and "| gone | not live | retired |" in text, text
        rows["u"] = {**_blank_capability("u"), "status": "wired"}
        # The monitor's own word for a chain it cannot measure; graded, so still drained.
        assert "| u | unmeasured | wired |" in format_inventory(report, read)
        assert maturity_line(report, read).endswith("ungraded live rows 0")
        # A live row the review did not grade is named as such, and counted.
        rows["c"] = {**_blank_capability("c"), "status": "shadow"}
        assert "| c | not graded | shadow |" in format_inventory(report, read)
        assert maturity_line(report, read).endswith("ungraded live rows 1")
    print(
        "capabilities.py maturity selftest: OK (grade read from the weekly review, never copied "
        "into status; unreadable is unmeasured, not 0 of N; drained prints ungraded live rows 0)"
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("validate")
    gate = sub.add_parser("validation-gate")
    gate.add_argument("--from", dest="source", required=True)
    sub.add_parser("summary")
    sub.add_parser("inventory")
    sub.add_parser("usage")  # why capabilities are NOT used, and what would change that
    sub.add_parser("sweep")
    sub.add_parser("reconcile")
    # The writing load, reporting the declared rows it registered: the pre-sync verdict's first step.
    sub.add_parser("seed-declared")
    register_cmd = sub.add_parser("register")
    register_cmd.add_argument("--name", required=True)
    register_cmd.add_argument("--record-json", type=Path, required=True)
    transition_cmd = sub.add_parser("transition")
    transition_cmd.add_argument("--name", required=True)
    transition_cmd.add_argument("--to", required=True, choices=CANONICAL_STATES)
    transition_cmd.add_argument("--reason", required=True)
    transition_cmd.add_argument("--evidence-ref", action="append", default=[])
    # Hold a row past its expiry for one more GATED_TTL_DAYS: a recorded decision, never automatic.
    renew_cmd = sub.add_parser("renew")
    renew_cmd.add_argument("--name", required=True)
    renew_cmd.add_argument("--reason", required=True)
    renew_cmd.add_argument("--evidence-ref", action="append", required=True)
    # What the hold waits for, as JSON: {"probe", "measure", "source", "params", "on_fail"}. Required:
    # a hand renewal names the criterion that ends it, and its new expiry is only the stop rule.
    renew_cmd.add_argument("--condition", required=True)
    probe_cmd = sub.add_parser("probe")
    probe_cmd.add_argument("--name", required=True)
    probe_cmd.add_argument("--probe", required=True, choices=ACTIVE_PROBES)
    probe_result = probe_cmd.add_mutually_exclusive_group(required=True)
    probe_result.add_argument("--passed", action="store_true")
    probe_result.add_argument("--failed", action="store_true")
    probe_cmd.add_argument("--ref", required=True)
    probe_cmd.add_argument("--detail")
    event = sub.add_parser("heartbeat")
    event.add_argument("--name", required=True)
    event.add_argument("--type", required=True, choices=tuple(EVENT_FIELDS))
    event.add_argument("--ref")
    return parser


def main(argv: list[str]) -> int:
    if "--selftest" in argv:
        _selftest()
        return 0
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "validate":
        result = validate_ledger()
        print(
            json.dumps(result, indent=2)
            if args.json
            else ("PASS" if result["valid"] else json.dumps(result, indent=2))
        )
        return 0 if result["valid"] else 1
    if args.command == "validation-gate":
        try:
            result = json.loads(Path(args.source).read_text())
        except (OSError, ValueError) as exc:
            print(f"capability validation: result unreadable ({exc}); blocking", file=sys.stderr)
            return 1
        blocks, line = validation_gate_line(result)
        print(line)
        return 1 if blocks else 0
    if args.command == "summary":
        print(json.dumps(summary(), indent=2))
        return 0
    if args.command == "inventory":
        report = summary()
        maturity = maturity_grades()
        if args.json:
            print(json.dumps({**report, "maturity": maturity}, indent=2), end="")
        else:
            print(format_inventory(report, maturity), end="")
        return 0
    if args.command == "usage":
        usage = usage_report(summary())
        print(json.dumps(usage, indent=2) if args.json else format_usage_report(usage), end="")
        return 0
    if args.command == "sweep":
        result = {"retired": sweep()}
        print(json.dumps(result, indent=2))
        return 0
    if args.command == "reconcile":
        result = reconcile_all()
        print(json.dumps(result, indent=2))
        return 0 if result["valid"] else 1
    if args.command == "seed-declared":
        seeded = seed_declared()
        print(json.dumps(seeded, indent=2) if args.json else format_seed_report(seeded))
        return 1 if seeded["missing"] else 0
    if args.command == "register":
        record = json.loads(args.record_json.read_text(encoding="utf-8"))
        register(args.name, record)
        return 0
    if args.command == "transition":
        transition(
            args.name,
            args.to,
            reason=args.reason,
            evidence_refs=args.evidence_ref,
        )
        return 0
    if args.command == "renew":
        try:
            try:
                decoded = json.loads(args.condition)
            except ValueError:
                decoded = args.condition  # refused by validate_condition, with the reason
            # Validate before calling `renew`: `json.loads("null")` is None, which `renew` reserves
            # for outcome-based auto-renew (`auto_renew_on_outcomes`) and must be rejected at the
            # manual CLI.
            condition = validate_condition(decoded)
            acting = acting_in_trailing_window(args.name)
            if acting is None:
                print(
                    f"{args.name}: its acts in the trailing window could not be read, so this renewal "
                    "was not checked for them",
                    file=sys.stderr,
                )
            result = renew(
                args.name,
                reason=args.reason,
                evidence_refs=args.evidence_ref,
                acting=acting,
                condition=condition,
            )
        except (AssertionError, ValueError) as exc:
            # A refusal is an expected answer, not a crash, and it writes nothing.
            result = {"capability_id": args.name, "renewed": False, "refused": str(exc)}
        print(json.dumps(result, indent=2))
        return 0 if result["renewed"] else 1
    if args.command == "probe":
        record_probe(
            args.name,
            args.probe,
            passed=args.passed and not args.failed,
            ref=args.ref,
            detail=args.detail,
        )
        return 0
    if args.command == "heartbeat":
        heartbeat(args.name, args.type, ref=args.ref)
        return 0
    parser.print_help()
    return 2


if __name__ == "__main__":
    import sys

    raise SystemExit(main(sys.argv[1:]))
