#!/usr/bin/env python3
"""Immutable execution profiles and additive hierarchical routing evidence.

Profiles separate model/reasoning/permission/transport choices from the legacy
``runs.mode`` compatibility field.  The production router may emit profiles,
but v2 learned weights remain shadow-only unless explicitly enabled.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import sqlite3
import time
from collections.abc import Mapping
from typing import Any

import model_table

PROFILE_SCHEMA_VERSION = 1
PROFILE_POLICY_VERSION = "execution-profile-policy-v2"
# `routing_decisions_v2.rng_seed` is a SQLite INTEGER, a SIGNED 64-bit value. A seed derived from a
# hash keeps its low 63 bits, so it can never overflow the column, and every seed that already fit
# (all the recorded ones: the rest crashed) comes out unchanged and still replays. 2026-12-12: the
# router read 8 hash bytes unsigned, about half of all targets overflowed, and the first
# campaign-trial dispatch died recording its second target's decision.
RNG_SEED_MAX = 2**63 - 1


def seed_from_text(text: str) -> int:
    """A deterministic profile seed for `text` that fits `routing_decisions_v2.rng_seed`."""
    return int.from_bytes(hashlib.sha256(text.encode()).digest()[:8], "big") & RNG_SEED_MAX


MIN_RESOLVED_COVERAGE = float(os.environ.get("ORCH_PROFILE_MIN_RESOLVED_COVERAGE", "0.8"))
MIN_EXACT_OBSERVATIONS = int(os.environ.get("ORCH_PROFILE_MIN_EXACT_OBSERVATIONS", "3"))
PRIOR_STRENGTH = 8.0
MAX_SUCCESSOR_TRANSFER = 0.10

# Provider pool policy is authoritative here and consumed by capacity.py and
# research_scheduler.py.  Multiple profiles can map to the same real balance.
# One pool per real account. Every field below is copied from `capacity.AGENTS` -- the authoritative
# per-agent account/window model -- rather than invented here. execution_profiles CANNOT import
# capacity (capacity imports this module), so `test_capacity_pools_match_capacity_agents` asserts the
# two agree and fails if either drifts. A pool that misdescribes an account would mis-report capacity
# to the dispatcher, so this is a copy with a guard, never a guess.
CAPACITY_POOLS = {
    "codex-subscription": {
        "provider": "openai",
        "account": "chatgpt-pro",
        "window": "5h+weekly",
        "tier": "metered",
        "agent": "codex",
    },
    "claude-subscription": {
        "provider": "anthropic",
        "account": "claude-team-max",
        "window": "5h+weekly",
        "tier": "metered",
        "agent": "claude",
    },
    "cursor-subscription": {
        "provider": "cursor",
        "account": "cursor-pro-plus",
        "window": "monthly",
        "tier": "metered",
        "agent": "cursor",
    },
    "gemini-prepaid": {
        "provider": "google",
        "account": "antigravity-ai-pro",
        "window": "5h+weekly",
        "tier": "metered",
        "agent": "gemini",
    },
    "antigravity-third-party": {
        "provider": "google",
        "account": "antigravity-ai-pro",
        "window": "5h+weekly",
        "tier": "metered",
        "agent": "gemini",
    },
    "vibe-subscription": {
        "provider": "mistral",
        "account": "mistral-vibe-sub",
        "window": "subscription",
        "tier": "flat",
        "agent": "vibe",
    },
    "muse-subscription": {
        "provider": "meta",
        "account": "meta-muse-code-sub",
        "window": "5h+weekly",
        "tier": "flat",
        "agent": "muse",
    },
}


def _profile(
    profile_id: str,
    model: str,
    reasoning: str | None,
    *,
    prior_offset: float = 0.0,
    agent: str = "codex",
    provider: str = "openai",
    pool: str = "codex-subscription",
    adapter_version: str = "codex-cli-profile-v1",
    lifecycle_status: str = "active",
    successor_profile_id: str | None = None,
    requires_explicit_selection: bool = False,
) -> dict[str, Any]:
    """One registered execution profile. Defaults stay codex so existing entries are unchanged.

    `requested_model` is what we ASK for; it is never treated as resolved identity. Where an agent's
    adapter can only report a routing tag (`agy:`, `cursor:`, `vibe:`), the attempt completes
    UNRESOLVED and that agent's work stays unminable -- correctly. Registering the profile anyway is
    deliberate: an unresolved worker attempt is a visible, attributable gap, whereas no profile at
    all is silence, and silence is what hid a dead miner for 43 days. `mining_coverage` names which
    agents are in which state on every periodic report.
    """
    return {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "profile_id": profile_id,
        "agent": agent,
        "provider": provider,
        "requested_model": model,
        "reasoning_effort": reasoning,
        "permission_mode": "workspace-write",
        "transport_support": ["local", "offload", "experiment"],
        "legacy_adapter_mode": "full",
        "adapter_version": adapter_version,
        "prompt_version": "orchestrator-prompt-v1",
        "capacity_pool_ids": [pool],
        "lifecycle_status": lifecycle_status,
        "successor_profile_id": successor_profile_id,
        "prior_offset": prior_offset,
        **({"requires_explicit_selection": True} if requires_explicit_selection else {}),
    }


PROFILE_REGISTRY: dict[str, dict[str, Any]] = {
    p["profile_id"]: p
    for p in (
        *(
            _profile(
                f"agy-{model}",
                model,
                effort,
                agent="gemini",
                provider="google",
                pool="antigravity-third-party",
                adapter_version="agy-cli-profile-v1",
                requires_explicit_selection=True,
            )
            for model, effort in (
                ("claude-sonnet-5-5-low", "low"),
                ("claude-sonnet-5-5-medium", "medium"),
                ("claude-sonnet-5-5-high", "high"),
                ("claude-opus-5-5-low", "low"),
                ("claude-opus-5-5-medium", "medium"),
                ("claude-opus-5-5-high", "high"),
                ("gpt-oss-120b-medium", "medium"),
            )
        ),
        # Keep existing definitions immutable: historical trials and outcomes still refer to them.
        # New model/effort combinations receive new profile IDs.
        _profile("codex-6-astra-high", "gpt-6-astra", "high", prior_offset=0.05),
        _profile("codex-6-astra-medium", "gpt-6-astra", "medium"),
        _profile("codex-5.6-sol-high", "gpt-5.6-sol", "high", prior_offset=0.05),
        _profile("codex-5.6-sol-medium", "gpt-5.6-sol", "medium"),
        _profile("codex-6.1-sol-low", "gpt-6.1-sol", "low"),
        _profile("codex-6.1-sol-medium", "gpt-6.1-sol", "medium"),
        _profile("codex-6.1-sol-high", "gpt-6.1-sol", "high", prior_offset=0.05),
        _profile("codex-6.2-sol-low", "gpt-6.2-sol", "low"),
        _profile("codex-6.2-sol-medium", "gpt-6.2-sol", "medium"),
        _profile("codex-6.2-sol-high", "gpt-6.2-sol", "high", prior_offset=0.05),
        _profile("codex-6.2-astra-medium", "gpt-6.2-astra", "medium"),
        _profile("codex-6.2-astra-high", "gpt-6.2-astra", "high", prior_offset=0.05),
        _profile("codex-6.3-astra-medium", "gpt-6.3-astra", "medium"),
        _profile("codex-6.3-astra-high", "gpt-6.3-astra", "high", prior_offset=0.05),
        _profile("codex-5.6-terra-high", "gpt-5.6-terra", "high"),
        _profile("codex-5.6-terra-medium", "gpt-5.6-terra", "medium"),
        _profile("codex-6.1-terra-medium", "gpt-6.1-terra", "medium"),
        # 2026-12-06 (Workflows#5356): successor identity for codex-5.6-terra-high; gpt-5.6-terra
        # retires 2026-12-23T20:00Z and the Codex catalog names gpt-6.1-terra as its upgrade.
        _profile("codex-6.1-terra-high", "gpt-6.1-terra", "high"),
        _profile("codex-5.6-luna-high", "gpt-5.6-luna", "high", prior_offset=-0.02),
        _profile("codex-5.6-luna-low", "gpt-5.6-luna", "low"),
        _profile("codex-6-luna-low", "gpt-6-luna", "low"),
        _profile("codex-6-luna-high", "gpt-6-luna", "high", prior_offset=-0.02),
        # One profile per agent so every seat can record a worker attempt. Models are the identities
        # `adapters.model_identity(agent, "full")` reports; `test_registry_models_match_adapters`
        # fails if they drift, because a registry that disagrees with the adapter would request a
        # model the seat never runs.
        # 2026-09-30: Sonnet 5 -> Sonnet 5.5, replaced rather than kept-and-deprecated for the
        # same reason as the gemini 3.6 -> 3.7 move below: a lingering active row would give
        # profile selection a superseded model to pick (and `requested_model` bypasses the ceiling).
        _profile(
            "claude-sonnet-5-5-high",
            "claude-sonnet-5-5",
            "high",
            agent="claude",
            provider="anthropic",
            pool="claude-subscription",
            adapter_version="claude-cli-profile-v1",
        ),
        # Explicit effort wiring is versioned for new combinations. Historical
        # v1 high attempts may have omitted the flag; do not upgrade their evidence.
        _profile(
            "claude-sonnet-5-5-low",
            "claude-sonnet-5-5",
            "low",
            agent="claude",
            provider="anthropic",
            pool="claude-subscription",
            adapter_version="claude-cli-profile-v2",
        ),
        # Prospective explicit-effort identity. Keep the historical high/v1
        # definition and its evidence unchanged; this candidate grants no role
        # qualification and is excluded from automatic profile selection.
        _profile(
            "claude-sonnet-5-5-high-v2",
            "claude-sonnet-5-5",
            "high",
            agent="claude",
            provider="anthropic",
            pool="claude-subscription",
            adapter_version="claude-cli-profile-v2",
            requires_explicit_selection=True,
        ),
        # Exact ID is present in installed Claude Code 2.1.296 and the existing
        # adapter full tier. New profiles carry explicit effort; no historical
        # Sonnet definition or semantic role qualification is changed.
        _profile(
            "claude-opus-5-5-high",
            "claude-opus-5-5",
            "high",
            agent="claude",
            provider="anthropic",
            pool="claude-subscription",
            adapter_version="claude-cli-profile-v2",
        ),
        _profile(
            "claude-opus-5-5-low",
            "claude-opus-5-5",
            "low",
            agent="claude",
            provider="anthropic",
            pool="claude-subscription",
            adapter_version="claude-cli-profile-v2",
        ),
        # 2026-12-30 (Workflows#6600, owner decision 2026-12-06 "every model moves to its current
        # version"): Sonnet and Opus 5.6. The 5.5 definitions above stay for their history;
        # PROFILE_RETIREMENTS sends automatic selection here. `claude-sonnet-5-5-high-v2` keeps
        # its own evidence and has no successor: qualification does not carry over to a new model.
        _profile(
            "claude-sonnet-5-6-high",
            "claude-sonnet-5-6",
            "high",
            agent="claude",
            provider="anthropic",
            pool="claude-subscription",
            adapter_version="claude-cli-profile-v2",
        ),
        _profile(
            "claude-sonnet-5-6-low",
            "claude-sonnet-5-6",
            "low",
            agent="claude",
            provider="anthropic",
            pool="claude-subscription",
            adapter_version="claude-cli-profile-v2",
        ),
        _profile(
            "claude-opus-5-6-high",
            "claude-opus-5-6",
            "high",
            agent="claude",
            provider="anthropic",
            pool="claude-subscription",
            adapter_version="claude-cli-profile-v2",
        ),
        _profile(
            "claude-opus-5-6-low",
            "claude-opus-5-6",
            "low",
            agent="claude",
            provider="anthropic",
            pool="claude-subscription",
            adapter_version="claude-cli-profile-v2",
        ),
        # Every seat's model is NAMED, each from the seat's own authority: codex/claude from the
        # tier research, vibe from its CLI config, gemini from agy's
        # advertised-models probe, cursor from its known default. None is a routing tag, so no seat
        # is unidentifiable -- what they all still need is worker TRACING to confirm what served.
        # GEMINI HAS TWO LINES, AND THEY ARE NOT A VERSION SEQUENCE. Flash (3.7/3.6/3.5, each with
        # high/medium/low effort) is the fast mid-tier; Pro (3.1) is the higher-end reasoning tier.
        # `3.7 > 3.1` is newer FLASH, not better than PRO -- reading those numbers as one ladder is
        # the trap, and both lines are legitimately used depending on the task.
        #
        # Registering only the Pro profile was a real regression: `_select_offload_profile` then
        # pinned every gemini offload to Pro, silently overriding `DEFAULT_OFFLOAD_TIER = "mid"` and
        # the comment beside it which had ALREADY diagnosed this exact waste ("a gemini offload
        # burned Pro"). A profile that pins one rung of a three-rung ladder removes the choice the
        # ladder exists to make.
        # 2026-09-01: Flash moved 3.6 -> 3.7 (owner got a 3.6 retirement notice; `agy models` now
        # advertises the whole 3.7 rung set). Replaced rather than kept-and-deprecated because
        # `successor_profile_id` is write-only today -- nothing reads it back for prior transfer,
        # which `_bounded_prior` does agent/provider-hierarchically anyway -- so a lingering "active"
        # 3.6 row would only give `_select_offload_profile` a retiring model to pick.
        # ALL THREE RUNGS ARE NOW REGISTERED. flash-LOW was missing until today while
        # `adapters.MODEL_TIERS["gemini"]["cheap"]` already pointed at it: the router could pin the
        # cheap rung but profile selection and feedback bucketing could not reach it. That is the
        # SAME defect as the Pro-only regression described above, one rung further down -- a ladder
        # is only a choice if every rung it names is registered.
        # Historical identities stay immutable and addressable. 3.8 Flash is current for cheap/mid;
        # the retired 3.1 Pro identity follows PROFILE_RETIREMENTS through Argon High (retired
        # 2026-12-12) to Neon High, the full tier.
        _profile(
            "gemini-3.7-flash-high",
            "gemini-3.7-flash-high",
            "high",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        _profile(
            "gemini-3.7-flash-low",
            "gemini-3.7-flash-low",
            "low",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        _profile(
            "gemini-3.8-flash-high",
            "gemini-3.8-flash-high",
            "high",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        _profile(
            "gemini-3.8-flash-low",
            "gemini-3.8-flash-low",
            "low",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        # 2026-11-15 (owner decision): Gemini 4 Hydrogen replaces 3.8 Flash for cheap/mid after a
        # fixture trial (judge replay MAE 1.182 vs 1.705; testgen 28/28 vs 17/28). Flash stays
        # registered and addressable; PROFILE_RETIREMENTS sends automatic selection to Hydrogen.
        _profile(
            "gemini-4-hydrogen-high",
            "gemini-4-hydrogen-high",
            "high",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        _profile(
            "gemini-4-hydrogen-low",
            "gemini-4-hydrogen-low",
            "low",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        _profile(
            "gemini-3.1-pro-high",
            "gemini-3.1-pro-high",
            "high",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        # Owner-approved Argon successor: retain old identities for historical evidence.
        _profile(
            "gemini-4-argon-low",
            "gemini-4-argon-low",
            "low",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        _profile(
            "gemini-4-argon-medium",
            "gemini-4-argon-medium",
            "medium",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        _profile(
            "gemini-4-argon-high",
            "gemini-4-argon-high",
            "high",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        # Neon High is the normal full pin. Extra High and the planner/executor
        # route need a named selection; the provider owns the latter's effort.
        _profile(
            "gemini-4-neon-high",
            "gemini-4-neon-high",
            "high",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        _profile(
            "gemini-4-neon-xhigh",
            "gemini-4-neon-xhigh",
            "xhigh",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
            requires_explicit_selection=True,
        ),
        _profile(
            "gemini-pro-orchestrator-neon",
            "gemini-pro-orchestrator-neon",
            None,
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
            requires_explicit_selection=True,
        ),
        # Gemini 4 Carbon, the local frontier model (model table, 2026-11-10). Registered for the
        # owner's live full-tier split against Argon (gemini_full_split.py, 2026-11-11). Automatic
        # routing never picks it: router._automatic_profiles keeps only the tier's own model.
        _profile(
            "gemini-4-carbon-high",
            "gemini-4-carbon-high",
            "high",
            agent="gemini",
            provider="google",
            pool="gemini-prepaid",
            adapter_version="agy-cli-profile-v1",
        ),
        _profile(
            "cursor-composer-2.5",
            "composer-2.5",
            "high",
            agent="cursor",
            provider="cursor",
            pool="cursor-subscription",
            adapter_version="cursor-cli-profile-v1",
        ),
        # Native advertised low-effort model, not a Composer setting. Explicit
        # opt-in only: ordinary Cursor routes/default offloads remain Composer.
        _profile(
            "cursor-gpt-5.6-luna-low",
            "gpt-5.6-luna-low",
            "low",
            agent="cursor",
            provider="cursor",
            pool="cursor-subscription",
            adapter_version="cursor-cli-profile-v2",
            requires_explicit_selection=True,
        ),
        _profile(
            "vibe-medium-3.5",
            "mistral-medium-3.5",
            "high",
            agent="vibe",
            provider="mistral",
            pool="vibe-subscription",
            adapter_version="vibe-cli-profile-v1",
        ),
        # muse-wonder-1.0 is the model the CLI actually STARTED on for the owner's Power plan
        # (`run_model_configured`, source=startup, in the `muse exec --json` stream, 2026-10-15). Meta's
        # docs name muse-spark-1.2 as the default, so the docs and the account disagree: the profile
        # follows the observation, and `adapters.build_command` passes it with --model so the
        # requested model is enforced, not floating.
        _profile(
            "muse-wonder-1.0",
            "muse-wonder-1.0",
            "high",
            agent="muse",
            provider="meta",
            pool="muse-subscription",
            adapter_version="muse-cli-profile-v1",
        ),
        _profile(
            "muse-wonder-1.0-low",
            "muse-wonder-1.0",
            "low",
            agent="muse",
            provider="meta",
            pool="muse-subscription",
            adapter_version="muse-cli-profile-v2",
        ),
    )
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS execution_profiles (
  registry_version INTEGER NOT NULL, profile_id TEXT NOT NULL,
  agent TEXT NOT NULL, provider TEXT NOT NULL, requested_model TEXT NOT NULL,
  reasoning_effort TEXT, permission_mode TEXT NOT NULL,
  transport_support_json TEXT NOT NULL, legacy_adapter_mode TEXT,
  adapter_version TEXT NOT NULL, prompt_version TEXT NOT NULL,
  lifecycle_status TEXT NOT NULL, successor_profile_id TEXT,
  definition_json TEXT NOT NULL, created_ts INTEGER NOT NULL,
  PRIMARY KEY (registry_version, profile_id)
);
CREATE TABLE IF NOT EXISTS capacity_pools (
  pool_id TEXT PRIMARY KEY, provider TEXT NOT NULL, account TEXT NOT NULL,
  window TEXT NOT NULL, tier TEXT NOT NULL, definition_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_profile_pools (
  registry_version INTEGER NOT NULL, profile_id TEXT NOT NULL, pool_id TEXT NOT NULL,
  PRIMARY KEY (registry_version, profile_id, pool_id)
);
CREATE TABLE IF NOT EXISTS routing_decisions_v2 (
  decision_id TEXT PRIMARY KEY, ts INTEGER NOT NULL, task_type TEXT,
  target TEXT, candidate_profiles_json TEXT, gate_results_json TEXT,
  scores_json TEXT, selected_profile_id TEXT, exploration INTEGER,
  exploration_policy TEXT, rng_seed INTEGER,
  policy_version TEXT, assignment_probability REAL,
  causal_context_json TEXT, replay_hash TEXT,
  profile_attempt_ids_json TEXT NOT NULL DEFAULT '[]',
  record_kind TEXT NOT NULL DEFAULT 'profile_selection',
  agent TEXT, lane TEXT, receiver_reason TEXT, exit_status INTEGER, error_class TEXT,
  CHECK (record_kind = 'lane_round' OR (
    record_kind = 'profile_selection' AND task_type IS NOT NULL
    AND candidate_profiles_json IS NOT NULL AND gate_results_json IS NOT NULL
    AND scores_json IS NOT NULL AND exploration IS NOT NULL
    AND exploration_policy IS NOT NULL AND rng_seed IS NOT NULL
    AND policy_version IS NOT NULL AND assignment_probability IS NOT NULL
    AND replay_hash IS NOT NULL
  )),
  CHECK (record_kind != 'lane_round' OR (
    agent IS NOT NULL AND lane IS NOT NULL AND exit_status IS NOT NULL
    AND error_class IS NOT NULL
  ))
);
CREATE TABLE IF NOT EXISTS route_weights_v2 (
  version INTEGER NOT NULL, ts INTEGER NOT NULL, task_type TEXT NOT NULL,
  profile_id TEXT NOT NULL, agent TEXT NOT NULL, provider TEXT NOT NULL,
  agent_prior REAL NOT NULL, provider_prior REAL NOT NULL, transferred_prior REAL NOT NULL,
  posterior REAL NOT NULL, n_obs INTEGER NOT NULL, effective_n REAL NOT NULL,
  score REAL NOT NULL, prior_source TEXT NOT NULL,
  resolved_model_coverage REAL NOT NULL, learning_gate_passed INTEGER NOT NULL,
  evidence_age_days REAL, rationale TEXT NOT NULL,
  PRIMARY KEY (version, task_type, profile_id)
);
"""


# Historical profile definitions are immutable.  This production-only retirement
# map keeps explicit trials addressable while preventing automatic selection.
PROFILE_RETIREMENTS: dict[str, str] = {
    "gemini-3.7-flash-high": "gemini-3.8-flash-high",
    "gemini-3.7-flash-low": "gemini-3.8-flash-low",
    "gemini-3.8-flash-high": "gemini-4-hydrogen-high",
    "gemini-3.8-flash-low": "gemini-4-hydrogen-low",
    "gemini-3.1-pro-high": "gemini-4-argon-high",
    "codex-5.6-sol-high": "codex-6.1-sol-high",
    "codex-5.6-sol-medium": "codex-6.1-sol-medium",
    "codex-6.1-sol-low": "codex-6.2-sol-low",
    "codex-6.1-sol-medium": "codex-6.2-sol-medium",
    "codex-6.1-sol-high": "codex-6.2-sol-high",
    "codex-6-astra-medium": "codex-6.2-astra-medium",
    "codex-6-astra-high": "codex-6.2-astra-high",
    "codex-6.2-astra-medium": "codex-6.3-astra-medium",
    "codex-6.2-astra-high": "codex-6.3-astra-high",
    "claude-sonnet-5-5-high": "claude-sonnet-5-6-high",
    "claude-sonnet-5-5-low": "claude-sonnet-5-6-low",
    "claude-opus-5-5-high": "claude-opus-5-6-high",
    "claude-opus-5-5-low": "claude-opus-5-6-low",
    "codex-5.6-luna-high": "codex-6-luna-high",
    "codex-5.6-luna-low": "codex-6-luna-low",
    "codex-5.6-terra-high": "codex-6.1-terra-high",
    "codex-5.6-terra-medium": "codex-6.1-terra-medium",
    # 2026-12-12 (owner, in session): agy stopped advertising these models. Its catalog, read
    # 2026-12-08 and again 2026-12-12, offers neither Gemini 4 Argon nor gpt-oss-120b; Argon High
    # last completed work 2026-11-30. Each successor is the current pin of the same tier
    # (adapters.MODEL_TIERS["gemini"]: cheap Hydrogen low, mid Hydrogen high, full Neon high),
    # and gpt-oss's is an agy partner model of the same effort. The Argon-vs-Carbon split
    # (gemini_full_split.py) names its arms by id, so its readout and re-runs are unaffected.
    "gemini-4-argon-low": "gemini-4-hydrogen-low",
    "gemini-4-argon-medium": "gemini-4-hydrogen-high",
    "gemini-4-argon-high": "gemini-4-neon-high",
    "agy-gpt-oss-120b-medium": "agy-claude-sonnet-5-5-medium",
}


def _closer_candidate(agent: str, label: str, model: str | None) -> dict[str, Any]:
    """Inventory interest only; neither registration nor candidacy qualifies a role."""
    registered = tuple(
        p["profile_id"]
        for p in PROFILE_REGISTRY.values()
        if p["agent"] == agent
        and p["requested_model"] == model
        and p["lifecycle_status"] == "active"
        and p["profile_id"] not in PROFILE_RETIREMENTS
    )
    return {
        "agent": agent,
        "model_label": label,
        "requested_model": model,
        "registered_profile_ids": registered,
        "identifier_status": (
            "registered" if registered else "known_unregistered" if model else "unverified"
        ),
        "roles_candidate": (
            "bounded_classification",
            "strong_criterion_adjudication",
            "constrained_repair",
        ),
        "qualification_status": "candidate_only",
    }


# Broad owner-requested candidacy, separate from role qualification and transport
# confinement. Unknown identifiers remain None rather than invented CLI flags.
# The rows are never consumed by profiles_for_agent or automatic dispatch.
CLOSER_CANDIDATE_MODELS = (
    _closer_candidate("codex", "Codex Luna", "gpt-6-luna"),
    _closer_candidate("codex", "Codex Sol", "gpt-6.2-sol"),
    _closer_candidate("codex", "Codex Astra", "gpt-6.3-astra"),
    _closer_candidate("claude", "Claude Haiku", "claude-haiku-5-5"),
    _closer_candidate("claude", "Claude Sonnet", "claude-sonnet-5-6"),
    _closer_candidate("claude", "Claude Opus", "claude-opus-5-6"),
    _closer_candidate("gemini", "Gemini Hydrogen low", "gemini-4-hydrogen-low"),
    _closer_candidate("gemini", "Gemini Hydrogen high", "gemini-4-hydrogen-high"),
    _closer_candidate("gemini", "Gemini Argon", "gemini-4-argon-high"),
    _closer_candidate("cursor", "Cursor Composer", "composer-2.5"),
    _closer_candidate("vibe", "Vibe Medium 3.5", "mistral-medium-3.5"),
    _closer_candidate("muse", "Muse Spark 1.2", None),
    _closer_candidate("muse", "Muse Spark 1.3", None),
    _closer_candidate("muse", "Muse Wonder", "muse-wonder-1.0"),
)

# Production defaults are task-specific and come from the shared model table
# (model_table.TABLE_JSON, a copy of stranske/Workflows .github/agents/model-table.json):
# task type -> kind of work -> (model, reasoning level) -> the one active profile carrying that
# pair. Astra High remains an explicit escalation (`hardest`); immutable trial profiles stay
# addressable without being chosen for routine work.
CODEX_TASK_PROFILES = {
    task_type: model_table.codex_profile_for(kind, PROFILE_REGISTRY, PROFILE_RETIREMENTS)
    for task_type, kind in model_table.TASK_WORK_KINDS.items()
}
CODEX_OFFLOAD_PROFILES = {
    mode: model_table.codex_profile_for(kind, PROFILE_REGISTRY, PROFILE_RETIREMENTS)
    for mode, kind in model_table.MODE_WORK_KINDS.items()
}
CODEX_DEFAULT_TASK_PROFILE = model_table.codex_profile_for(
    model_table.DEFAULT_TASK_WORK_KIND, PROFILE_REGISTRY, PROFILE_RETIREMENTS
)


def resolve_production_profile_id(profile_id: str) -> str:
    """Follow retired-profile successors for automatic production selection."""
    current = str(profile_id)
    seen: set[str] = set()
    while True:
        successor = PROFILE_RETIREMENTS.get(current)
        if not successor:
            return current
        if successor == current:
            return current
        if current in seen:
            raise ValueError(f"profile successor cycle at {profile_id}")
        seen.add(current)
        current = str(successor)


def default_codex_profile(task_type: str, mode: str | None = None) -> str:
    if task_type == "offload":
        profile_id = CODEX_OFFLOAD_PROFILES.get(mode or "mid", CODEX_OFFLOAD_PROFILES["mid"])
    else:
        profile_id = CODEX_TASK_PROFILES.get(task_type, CODEX_DEFAULT_TASK_PROFILE)
    return resolve_production_profile_id(profile_id)


def default_codex_delegate_profile(
    task_type: str, lane: str, explicit_mode: str | None = None
) -> str:
    """Pick a direct delegate's profile without losing explicit tier requests."""
    if explicit_mode in CODEX_OFFLOAD_PROFILES:
        return resolve_production_profile_id(CODEX_OFFLOAD_PROFILES[explicit_mode])
    if lane == "closer" and task_type == "implement":
        return resolve_production_profile_id(CODEX_TASK_PROFILES["closer"])
    return default_codex_profile(task_type)


def codex_operator_tier_override(mode: str | None) -> bool:
    """Whether an operator pin or ceiling should bypass an automatic exact profile."""
    tiers = ("cheap", "mid", "full")
    if mode not in tiers:
        return False
    ceiling = os.environ.get("ORCH_CODEX_MAX_TIER", "").strip().lower()
    if ceiling in tiers and tiers.index(ceiling) < tiers.index(mode):
        return True
    return bool(os.environ.get(f"ORCH_CODEX_MODEL_{mode.upper()}", "").strip())


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def validate_profile(profile: dict[str, Any]) -> dict[str, Any]:
    required = {
        "profile_id",
        "agent",
        "provider",
        "requested_model",
        "reasoning_effort",
        "permission_mode",
        "transport_support",
        "adapter_version",
        "prompt_version",
        "capacity_pool_ids",
        "lifecycle_status",
    }
    missing = sorted(required - set(profile))
    if missing:
        raise ValueError(f"execution profile missing fields: {missing}")
    if profile["permission_mode"] not in {"read-only", "workspace-write", "danger-full-access"}:
        raise ValueError(f"invalid permission_mode: {profile['permission_mode']}")
    if not profile["capacity_pool_ids"]:
        raise ValueError("execution profile requires at least one capacity pool")
    unknown = sorted(set(profile["capacity_pool_ids"]) - set(CAPACITY_POOLS))
    if unknown:
        raise ValueError(f"unknown capacity pools: {unknown}")
    return dict(profile)


def _selftest() -> None:
    for effort in ("low", "high"):
        current = f"gemini-4-hydrogen-{effort}"
        routable = {p["profile_id"] for p in profiles_for_agent("gemini")}
        for old in (f"gemini-3.7-flash-{effort}", f"gemini-3.8-flash-{effort}"):
            assert get_profile(old)["requested_model"] == old, "historical profiles stay immutable"
            assert (
                resolve_production_profile_id(old) == current
            ), "historical Flash must resolve to Hydrogen"
            assert old not in routable, "retired Flash must not be selected automatically"
        assert current in routable, "current Hydrogen must remain routable"
    # Muse high/low share one existing subscription allowance pool.
    _mp = profiles_for_agent("muse", transport="offload")
    assert [p["profile_id"] for p in _mp] == ["muse-wonder-1.0", "muse-wonder-1.0-low"], _mp
    assert CAPACITY_POOLS["muse-subscription"]["tier"] == "flat", CAPACITY_POOLS[
        "muse-subscription"
    ]


_IDENTITY_TEXT = (
    "profile_id",
    "agent",
    "provider",
    "requested_model",
    "reasoning_effort",
    "permission_mode",
    "adapter_version",
    "prompt_version",
    "lifecycle_status",
)


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value == value.strip()


def profile_identity(profile: Mapping[str, Any]) -> dict[str, Any]:
    """Return the exact semantic execution identity; missing fields never infer defaults."""
    if not isinstance(profile, Mapping):
        raise ValueError("profile identity must be an object")
    if any(not _text(profile.get(key)) for key in _IDENTITY_TEXT):
        raise ValueError("profile identity has missing or invalid fields")
    if profile["agent"].casefold() == "aider":
        raise ValueError("Aider is not an eligible Closer worker")
    if profile["lifecycle_status"] != "active":
        raise ValueError("profile lifecycle is not active")
    if profile["permission_mode"] not in {"read-only", "workspace-write"}:
        raise ValueError("profile permission mode is unsupported")
    result = {key: profile[key] for key in _IDENTITY_TEXT}
    for key in ("transport_support", "capacity_pool_ids"):
        values = profile.get(key)
        if (
            not isinstance(values, list)
            or not values
            or any(not _text(value) for value in values)
            or len(set(values)) != len(values)
        ):
            raise ValueError(f"profile {key} is missing or invalid")
        result[key] = sorted(values)
    if "offload" not in result["transport_support"]:
        raise ValueError("profile has no supported offload transport")
    explicit = profile.get("requires_explicit_selection", False)
    if type(explicit) is not bool:
        raise ValueError("profile explicit selection flag is invalid")
    result["requires_explicit_selection"] = explicit
    return result


def get_profile(profile: str | dict[str, Any]) -> dict[str, Any]:
    if isinstance(profile, dict):
        return validate_profile(profile)
    try:
        return validate_profile(PROFILE_REGISTRY[str(profile)])
    except KeyError as exc:
        raise ValueError(f"unknown execution profile: {profile}") from exc


def profiles_for_agent(
    agent: str,
    *,
    transport: str | None = None,
    include_retired: bool = False,
    include_explicit: bool = False,
) -> list[dict[str, Any]]:
    """Return automatic candidates; explicit-only profiles require a named opt-in.

    get_profile(id) remains the direct, validated explicit selection API. Inventories
    can request include_explicit without changing default routing or pool accounting.
    """
    rows = [
        dict(p)
        for p in PROFILE_REGISTRY.values()
        if p["agent"] == agent
        and p["lifecycle_status"] == "active"
        and (include_retired or p["profile_id"] not in PROFILE_RETIREMENTS)
        and (include_explicit or not p.get("requires_explicit_selection"))
    ]
    if transport:
        rows = [p for p in rows if transport in p["transport_support"]]
    return sorted(rows, key=lambda row: row["profile_id"])


def _exec_schema_statements(conn: sqlite3.Connection, sql_script: str) -> None:
    """Run each DDL statement inside an open transaction without an implicit commit."""
    start = 0
    for separator in re.finditer(";", sql_script):
        end = separator.end()
        statement = sql_script[start:end]
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            start = end
    tail = sql_script[start:].strip()
    if tail:
        conn.execute(tail)


def ensure_schema(conn: sqlite3.Connection, *, now: int | None = None) -> None:
    if getattr(conn, "in_transaction", False):
        _exec_schema_statements(conn, SCHEMA)
    else:
        conn.executescript(SCHEMA)
    decision_info = conn.execute("PRAGMA table_info(routing_decisions_v2)").fetchall()
    decision_columns = {row[1] for row in decision_info}
    # The original table required profile-selection fields on every row. A relay
    # round has no profile, seed, score or propensity. Rebuild once so those
    # fields can remain NULL without inventing selection evidence.
    if "record_kind" not in decision_columns or any(
        row[1] == "task_type" and row[3] for row in decision_info
    ):
        start = SCHEMA.index("CREATE TABLE IF NOT EXISTS routing_decisions_v2 (")
        ddl = SCHEMA[start : SCHEMA.index(";", start) + 1].replace(
            "routing_decisions_v2", "routing_decisions_v2_migrated", 1
        )
        conn.execute("SAVEPOINT lane_round_schema")
        try:
            conn.execute("DROP TABLE IF EXISTS routing_decisions_v2_migrated")
            conn.execute(ddl)
            new_columns = {
                row[1]
                for row in conn.execute(
                    "PRAGMA table_info(routing_decisions_v2_migrated)"
                ).fetchall()
            }
            copied = [row[1] for row in decision_info if row[1] in new_columns]
            names = ",".join(copied)
            conn.execute(
                f"INSERT INTO routing_decisions_v2_migrated ({names}) "
                f"SELECT {names} FROM routing_decisions_v2"
            )
            conn.execute("DROP TABLE routing_decisions_v2")
            conn.execute("ALTER TABLE routing_decisions_v2_migrated RENAME TO routing_decisions_v2")
            conn.execute("RELEASE SAVEPOINT lane_round_schema")
        except Exception:
            conn.execute("ROLLBACK TO SAVEPOINT lane_round_schema")
            conn.execute("RELEASE SAVEPOINT lane_round_schema")
            raise
    weight_columns = {
        row[1] for row in conn.execute("PRAGMA table_info(route_weights_v2)").fetchall()
    }
    if "provider_prior" not in weight_columns:
        conn.execute(
            "ALTER TABLE route_weights_v2 ADD COLUMN provider_prior REAL NOT NULL DEFAULT 0.5"
        )
    now = int(now or time.time())
    for pool_id, pool in CAPACITY_POOLS.items():
        payload = _canonical(pool)
        existing = conn.execute(
            "SELECT definition_json FROM capacity_pools WHERE pool_id=?", (pool_id,)
        ).fetchone()
        if existing and existing[0] != payload:
            raise ValueError(f"immutable capacity pool changed: {pool_id}")
        conn.execute(
            "INSERT OR IGNORE INTO capacity_pools VALUES (?,?,?,?,?,?)",
            (pool_id, pool["provider"], pool["account"], pool["window"], pool["tier"], payload),
        )
    for profile in PROFILE_REGISTRY.values():
        p = validate_profile(profile)
        payload = _canonical(p)
        existing = conn.execute(
            "SELECT definition_json FROM execution_profiles WHERE registry_version=? AND profile_id=?",
            (PROFILE_SCHEMA_VERSION, p["profile_id"]),
        ).fetchone()
        if existing and existing[0] != payload:
            raise ValueError(f"immutable execution profile changed: {p['profile_id']}")
        conn.execute(
            "INSERT OR IGNORE INTO execution_profiles VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                PROFILE_SCHEMA_VERSION,
                p["profile_id"],
                p["agent"],
                p["provider"],
                p["requested_model"],
                p["reasoning_effort"],
                p["permission_mode"],
                _canonical(p["transport_support"]),
                p.get("legacy_adapter_mode"),
                p["adapter_version"],
                p["prompt_version"],
                p["lifecycle_status"],
                p.get("successor_profile_id"),
                payload,
                now,
            ),
        )
        for pool_id in p["capacity_pool_ids"]:
            conn.execute(
                "INSERT OR IGNORE INTO execution_profile_pools VALUES (?,?,?)",
                (PROFILE_SCHEMA_VERSION, p["profile_id"], pool_id),
            )


def select_profile(
    task_type: str,
    target: str | None,
    candidate_profile_ids: list[str],
    *,
    rng_seed: int,
    scores: dict[str, float] | None = None,
    gate_results: dict[str, dict[str, Any]] | None = None,
    exploration: bool = False,
    exploration_policy: str = "deterministic-best",
    policy_version: str = PROFILE_POLICY_VERSION,
    causal_context: dict[str, Any] | None = None,
    allow_retired_profiles: bool = False,
) -> dict[str, Any]:
    """Select an automatic profile, excluding retired IDs unless a trial opts in."""
    candidates = sorted(dict.fromkeys(str(pid) for pid in candidate_profile_ids))
    for profile_id in candidates:
        get_profile(profile_id)
    gates = {pid: dict((gate_results or {}).get(pid) or {"eligible": True}) for pid in candidates}
    if not allow_retired_profiles:
        for profile_id in candidates:
            if profile_id in PROFILE_RETIREMENTS:
                gates[profile_id]["eligible"] = False
                gates[profile_id]["retirement_reason"] = "superseded_production_profile"
    eligible = [pid for pid in candidates if (gates.get(pid) or {}).get("eligible", True)]
    if not eligible:
        selected = None
        probability = 0.0
    elif exploration:
        selected = random.Random(int(rng_seed)).choice(eligible)
        probability = 1.0 / len(eligible)
    else:
        values = scores or {}
        selected = min(eligible, key=lambda pid: (-float(values.get(pid, 0.0)), pid))
        probability = 1.0
    body: dict[str, Any] = {
        "schema_version": 2,
        "task_type": task_type,
        "target": target,
        "candidate_profile_ids": candidates,
        "gate_results": gates,
        "scores": scores or {},
        "selected_profile_id": selected,
        "exploration": bool(exploration),
        "exploration_policy": exploration_policy,
        "rng_seed": int(rng_seed),
        "policy_version": policy_version,
        "assignment_probability": probability,
        "causal_context": causal_context or {},
        "allow_retired_profiles": bool(allow_retired_profiles),
    }
    body["replay_hash"] = _digest(body)
    body["decision_id"] = f"profile-decision:{body['replay_hash'][:24]}"
    return body


def replay_decision(envelope: dict[str, Any]) -> dict[str, Any]:
    replayed = select_profile(
        envelope["task_type"],
        envelope.get("target"),
        envelope["candidate_profile_ids"],
        rng_seed=int(envelope["rng_seed"]),
        scores=envelope.get("scores") or {},
        gate_results=envelope.get("gate_results") or {},
        exploration=bool(envelope.get("exploration")),
        exploration_policy=envelope.get("exploration_policy") or "deterministic-best",
        policy_version=envelope["policy_version"],
        causal_context=envelope.get("causal_context") or {},
        allow_retired_profiles=bool(envelope.get("allow_retired_profiles")),
    )
    if replayed["replay_hash"] != envelope.get("replay_hash"):
        raise ValueError("profile decision envelope is not replayable")
    return replayed


def record_decision(
    conn: sqlite3.Connection, envelope: dict[str, Any], *, ts: int | None = None
) -> None:
    replay_decision(envelope)
    ensure_schema(conn, now=ts)
    conn.execute(
        "INSERT OR REPLACE INTO routing_decisions_v2 "
        "(decision_id,ts,task_type,target,candidate_profiles_json,gate_results_json,"
        "scores_json,selected_profile_id,exploration,exploration_policy,rng_seed,"
        "policy_version,assignment_probability,causal_context_json,replay_hash,"
        "profile_attempt_ids_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            envelope["decision_id"],
            int(ts or time.time()),
            envelope["task_type"],
            envelope.get("target"),
            _canonical(envelope["candidate_profile_ids"]),
            _canonical(envelope.get("gate_results") or {}),
            _canonical(envelope.get("scores") or {}),
            envelope.get("selected_profile_id"),
            int(bool(envelope.get("exploration"))),
            envelope.get("exploration_policy") or "",
            int(envelope["rng_seed"]),
            envelope["policy_version"],
            float(envelope.get("assignment_probability") or 0.0),
            _canonical(envelope.get("causal_context") or {}),
            envelope["replay_hash"],
            _canonical(envelope.get("profile_attempt_ids") or []),
        ),
    )


def attach_profile_attempt(
    conn: sqlite3.Connection, decision_id: str, attempt_id: str
) -> list[str]:
    """Attach a real persisted attempt to its immutable routing decision."""
    row = conn.execute(
        "SELECT profile_attempt_ids_json,selected_profile_id FROM routing_decisions_v2 "
        "WHERE decision_id=? AND record_kind='profile_selection'",
        (decision_id,),
    ).fetchone()
    if not row:
        raise ValueError(f"unknown routing decision: {decision_id}")
    attempt = conn.execute(
        "SELECT profile_id FROM execution_attempts WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if not attempt:
        raise ValueError(f"unknown execution attempt: {attempt_id}")
    if row[1] and attempt[0] != row[1]:
        raise ValueError("routing decision/profile attempt mismatch")
    ids = sorted(set(json.loads(row[0] or "[]")) | {attempt_id})
    conn.execute(
        "UPDATE routing_decisions_v2 SET profile_attempt_ids_json=? WHERE decision_id=?",
        (_canonical(ids), decision_id),
    )
    return ids


def resolved_model_coverage(conn: sqlite3.Connection, profile_id: str) -> dict[str, Any]:
    profile = get_profile(profile_id)
    total, resolved, fallback, latest = conn.execute(
        "SELECT COUNT(*), "
        "SUM(CASE WHEN resolved_model=? THEN 1 ELSE 0 END), "
        "SUM(CASE WHEN fallback_reason IS NOT NULL OR (resolved_model IS NOT NULL AND resolved_model<>?) THEN 1 ELSE 0 END), "
        "MAX(COALESCE(ea.completed_ts,ea.recorded_ts)) FROM execution_attempts ea "
        "JOIN runs r ON r.run_id=ea.run_id "
        "WHERE ea.operation_role='worker' AND ea.profile_id=? "
        "AND COALESCE(r.assignment,'experimental')<>'instrumentation'",
        (profile["requested_model"], profile["requested_model"], profile_id),
    ).fetchone()
    total = int(total or 0)
    resolved = int(resolved or 0)
    fallback = int(fallback or 0)
    coverage = resolved / total if total else 0.0
    return {
        "profile_id": profile_id,
        "attempts": total,
        "resolved_attempts": resolved,
        "coverage": coverage,
        "fallback_rate": fallback / total if total else 0.0,
        "learning_ready": total >= MIN_EXACT_OBSERVATIONS and coverage >= MIN_RESOLVED_COVERAGE,
        "latest_evidence_ts": latest,
    }


def _bounded_prior(
    agent_prior: float, provider_prior: float, profile: dict[str, Any]
) -> tuple[float, str]:
    offset = max(
        -MAX_SUCCESSOR_TRANSFER,
        min(MAX_SUCCESSOR_TRANSFER, float(profile.get("prior_offset") or 0.0)),
    )
    hierarchical = 0.75 * agent_prior + 0.25 * provider_prior
    return max(0.01, min(0.99, hierarchical + offset)), "agent_provider_bounded_transfer"


def relearn_route_weights_v2(
    conn: sqlite3.Connection,
    task_type_priors: dict[str, dict[str, float]],
    *,
    now: int | None = None,
) -> int:
    """Write shadow profile weights; legacy rows without profile IDs are never inferred."""
    ensure_schema(conn, now=now)
    now = int(now or time.time())
    version = int(
        conn.execute("SELECT COALESCE(MAX(version),0)+1 FROM route_weights_v2").fetchone()[0]
    )
    for task_type, priors in task_type_priors.items():
        # Research arms and retries are correlated within an independent subject
        # family. Reuse the issue-1 subject weights instead of allowing repeated
        # rows from one issue to overwhelm the hierarchical prior. Production
        # (non-experiment) runs remain one observation each; legacy experiments
        # without explicit subject linkage are conservatively omitted.
        import research_subjects

        subject_weights = research_subjects.effective_evidence_weights(
            conn=conn, task_type=task_type
        )
        for profile in PROFILE_REGISTRY.values():
            if profile["agent"] not in priors:
                continue
            profile_id = profile["profile_id"]
            agent_prior = float(priors[profile["agent"]])
            provider_agents = {
                candidate["agent"]
                for candidate in PROFILE_REGISTRY.values()
                if candidate["provider"] == profile["provider"] and candidate["agent"] in priors
            }
            provider_prior = (
                sum(float(priors[agent]) for agent in provider_agents) / len(provider_agents)
                if provider_agents
                else agent_prior
            )
            transferred, source = _bounded_prior(agent_prior, provider_prior, profile)
            coverage = resolved_model_coverage(conn, profile_id)
            rows: list[tuple] = []
            if coverage["learning_ready"]:
                rows = conn.execute(
                    "SELECT r.run_id,o.durability,o.adjudicated_verdict,"
                    "o.verifier_verdict,r.ts,r.experiment_id "
                    "FROM runs r JOIN outcomes o ON o.run_id=r.run_id "
                    "WHERE r.task_type=? AND COALESCE(r.assignment,'experimental')='experimental' "
                    "AND EXISTS (SELECT 1 FROM execution_attempts ea WHERE ea.run_id=r.run_id "
                    "AND ea.operation_role='worker' AND ea.profile_id=? AND ea.resolved_model=?)",
                    (task_type, profile_id, profile["requested_model"]),
                ).fetchall()
            weighted_rewards: list[tuple[float, float, int]] = []
            for run_id, durability, adjudicated, verifier, run_ts, experiment_id in rows:
                if experiment_id is not None:
                    if str(run_id) not in subject_weights:
                        continue
                    weight = float(subject_weights[str(run_id)])
                else:
                    weight = 1.0
                reward = (
                    1.0
                    if str(durability or "").lower() == "durable"
                    and str(adjudicated or "").upper().startswith("PASS")
                    and not str(verifier or "").upper().startswith("FAIL")
                    else 0.0
                )
                weighted_rewards.append((reward, weight, int(run_ts or 0)))
            n = len(weighted_rewards)
            effective_n = sum(weight for _reward, weight, _ts in weighted_rewards)
            reward_sum = sum(reward * weight for reward, weight, _ts in weighted_rewards)
            learning_gate_passed = (
                coverage["learning_ready"] and effective_n >= MIN_EXACT_OBSERVATIONS
            )
            learned_effective_n = effective_n if learning_gate_passed else 0.0
            learned_reward_sum = reward_sum if learning_gate_passed else 0.0
            posterior = (PRIOR_STRENGTH * transferred + learned_reward_sum) / (
                PRIOR_STRENGTH + learned_effective_n
            )
            evidence_ts = max((_ts for _reward, _weight, _ts in weighted_rewards), default=0)
            age = ((now - evidence_ts) / 86400.0) if evidence_ts else None
            rationale = (
                f"shadow_v2 agent_prior={agent_prior:.3f} provider_prior={provider_prior:.3f} "
                f"transferred_prior={transferred:.3f} "
                f"n={n} effective_n={effective_n:.3f} "
                f"coverage={coverage['coverage']:.3f} gate={learning_gate_passed} "
                "legacy_profile_inference=false"
            )
            conn.execute(
                "INSERT INTO route_weights_v2 "
                "(version,ts,task_type,profile_id,agent,provider,agent_prior,provider_prior,"
                "transferred_prior,posterior,n_obs,effective_n,score,prior_source,"
                "resolved_model_coverage,learning_gate_passed,evidence_age_days,rationale) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    version,
                    now,
                    task_type,
                    profile_id,
                    profile["agent"],
                    profile["provider"],
                    agent_prior,
                    provider_prior,
                    transferred,
                    posterior,
                    n,
                    effective_n,
                    posterior,
                    source,
                    coverage["coverage"],
                    int(learning_gate_passed),
                    age,
                    rationale,
                ),
            )
    return version


def current_profile_weights(conn: sqlite3.Connection, task_type: str) -> list[dict[str, Any]]:
    ensure_schema(conn)
    version = conn.execute("SELECT COALESCE(MAX(version),0) FROM route_weights_v2").fetchone()[0]
    rows = conn.execute(
        "SELECT profile_id,agent,posterior,n_obs,score,resolved_model_coverage,learning_gate_passed,evidence_age_days "
        "FROM route_weights_v2 WHERE version=? AND task_type=? ORDER BY score DESC,profile_id",
        (version, task_type),
    ).fetchall()
    keys = (
        "profile_id",
        "agent",
        "posterior",
        "n_obs",
        "score",
        "resolved_model_coverage",
        "learning_gate_passed",
        "evidence_age_days",
    )
    return [dict(zip(keys, row)) for row in rows]


def report(conn: sqlite3.Connection, *, now: int | None = None) -> dict[str, Any]:
    ensure_schema(conn, now=now)
    now = int(now or time.time())
    profiles = []
    instrumentation_attempts_total = 0
    for profile in profiles_for_agent("codex", include_retired=True):
        cov = resolved_model_coverage(conn, profile["profile_id"])
        instrumentation_attempts = int(
            conn.execute(
                "SELECT COUNT(*) FROM execution_attempts ea JOIN runs r ON r.run_id=ea.run_id "
                "WHERE ea.operation_role='worker' AND ea.profile_id=? "
                "AND r.assignment='instrumentation'",
                (profile["profile_id"],),
            ).fetchone()[0]
            or 0
        )
        instrumentation_attempts_total += instrumentation_attempts
        profiles.append(
            {
                "profile_id": profile["profile_id"],
                "agent": profile["agent"],
                "provider": profile["provider"],
                "requested_model": profile["requested_model"],
                "reasoning_effort": profile["reasoning_effort"],
                "capacity_pool_ids": profile["capacity_pool_ids"],
                "readiness": "ready" if cov["learning_ready"] else "cold",
                "resolved_model_coverage": cov["coverage"],
                "fallback_rate": cov["fallback_rate"],
                "learning_eligible_attempts": cov["attempts"],
                "instrumentation_attempts": instrumentation_attempts,
                "evidence_age_days": (
                    ((now - cov["latest_evidence_ts"]) / 86400.0)
                    if cov["latest_evidence_ts"]
                    else None
                ),
            }
        )
    decisions, mean_propensity = conn.execute(
        "SELECT COUNT(*),AVG(assignment_probability) FROM routing_decisions_v2 "
        "WHERE record_kind='profile_selection'"
    ).fetchone()
    shared_pool_burn = {pool_id: 0 for pool_id in CAPACITY_POOLS}
    for profile in PROFILE_REGISTRY.values():
        attempts = conn.execute(
            "SELECT COUNT(*) FROM execution_attempts WHERE operation_role='worker' AND profile_id=?",
            (profile["profile_id"],),
        ).fetchone()[0]
        for pool_id in profile["capacity_pool_ids"]:
            shared_pool_burn[pool_id] += int(attempts or 0)
    return {
        "schema_version": PROFILE_SCHEMA_VERSION,
        "policy_version": PROFILE_POLICY_VERSION,
        "profiles": profiles,
        "ready_profiles": sum(1 for p in profiles if p["readiness"] == "ready"),
        "cold_starts": sum(1 for p in profiles if p["readiness"] == "cold"),
        "routing_decisions": int(decisions or 0),
        "mean_assignment_probability": float(mean_propensity or 0.0),
        # This increment writes/reports v2 in shadow; production selection still
        # reads v1 agent weights until an observed report cycle approves rollout.
        "profile_weight_reads_enabled": False,
        "profile_weight_read_requested": os.environ.get("ORCH_PROFILE_WEIGHTS_V2") == "1",
        "shared_capacity_pools": sorted(CAPACITY_POOLS),
        "shared_pool_burn": shared_pool_burn,
        "instrumentation_attempts": instrumentation_attempts_total,
        "instrumentation_excluded_from_learning": True,
    }
