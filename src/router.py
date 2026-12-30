#!/usr/bin/env python3
"""router.py — the orchestrator brain: backlog + capacity + claims -> dispatch plan.

PURE PLANNER. Reads capacity.json (capacity.py), the per-target claim ledger
(claims.py), and a backlog of actionable work, and emits a dispatch plan
(routing-decision.json). It does NOT execute — execution is downstream via
adapters.py — so this stays fully testable offline.

The ROUTE_TABLE below is a HAND-SET PRIOR, intentionally expressed as data: the
LangSmith feedback loop re-ranks it later from observed per-(task_type, agent)
effectiveness (capacity-per-verified-success, pass-then-rework, feedback-miss).
Nothing here learns yet — it applies the prior under three policies:

  - priority   : code tasks planned first; review (advisory, non-gating) takes
                 only leftover capacity, and is dropped entirely when a SCARCE
                 coding seat (codex/claude) is under warn/shed pressure.
  - sequencing : within a task's ranked list, `ok` beats `warn`, and non-late
                 (free/flat) beats late (prepaid-frontier / paygo). Free is thus
                 spent first and frontier/paygo only when free is tight. Gemini's
                 windowed-prepaid policy can promote good-fit work during drain
                 windows and demote it during reserve windows.
  - concurrency: distinct targets are claimed (claims.py) so N agents run at
                 once with same-target collision impossible; capped by lanes.

`--selftest` runs offline with mocked capacity+backlog. `--dry-run` prints the
plan it WOULD dispatch without claiming or writing.
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import math
import os
import random
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, NotRequired, Tuple, TypedDict, Union

import adapters
import capabilities
import claims
import execution_profiles
import feedback
import muse_ladder
import pacing

HANDOFF = Path(os.environ.get("HANDOFF_DIR", Path.home() / ".codex" / "handoff"))
CAPACITY_JSON = HANDOFF / "capacity.json"
BACKLOG_JSON = HANDOFF / "backlog.json"  # written by the (gh-backed) discovery step
DECISION_JSON = HANDOFF / "routing-decision.json"
_DEFAULT_STATE_DIR = Path.home() / ".codex" / "orchestrator"
_DEFAULT_HANDOFF_DIR = Path.home() / ".codex" / "handoff"
_DEFAULT_FEEDBACK_DB = feedback.DB_PATH
ROUTE_WEIGHTS_EXPORT_NAME = "route-weights-export.json"
_COMPARATIVE_EXPORT_CACHE: dict[Path, dict[str, Any] | None] = {}

MAX_CONCURRENT_DEFAULT = 4  # tunable lane cap; LangSmith may adjust
PER_AGENT_TICK_CAP = 1  # spread load: each agent takes ≤N/tick before doubling
EXPLORATION_RATE_DEFAULT = 0.05  # sustained exploration rate; override with ORCH_EXPLORATION_RATE
EXPLORATION_MODE_DEFAULT = (
    "epsilon-greedy"  # keeps the same ε safety cap; override with thompson-hybrid
)
PACING_POOLS = {"codex", "claude"}
SCARCE_AGENTS = ("codex", "claude")  # review yields when these are pressured
# Agents the GitHub keepalive can run REMOTELY via an `agent:<X>` label (must match dispatcher.REMOTE_AGENTS).
# vibe is LOCAL-only (no keepalive lane), so remote delegation can't choose them.
KEEPALIVE_AGENTS = {"cursor", "codex", "claude", "gemini"}
# Premium/scarce seats RESERVED for high-leverage or last-resort remote work. Claude's WEEKLY cap is
# limited (owner used ~25% on day 1) and capacity.py only sees the 5h block, not the weekly burn — so
# routine keepalive delegation AVOIDS Claude, using it only when the work is high-leverage or no cheaper
# keepalive agent has capacity (owner directive 2026-06-14). To force Claude off entirely when the week
# is tight, shed it: touch ~/.codex/handoff/capacity-shed/claude.
RESERVE_AGENTS = {"claude"}
# Agents held OUT of routine auto-selection and kept purely as BACKUP capacity: a BACKUP agent is
# NEVER auto-selected and is reachable only on EXPLICIT demand (`select_agent(..., only={...})` or a
# manual dispatcher call). EMPTY since 2026-11-11 (owner): aider was removed from the fleet (it had
# no working install since 11-05 and was never chosen), and muse became a routine LATE seat -- the
# billing and readiness unknowns that made it backup-only on 2026-10-16 (#612) were resolved
# (subscription-billed login; hosted runs proven 10-16/17). The guard stays for future backup seats.
BACKUP_AGENTS: set[str] = set()
GEMINI_GOOD_FIT_TASKS = {"implement", "epic", "cross_repo", "runtime_ac", "review"}
AGY_GOOD_FIT_TASKS = {"implement", "mechanical", "testgen", "codemod"}


class RouteEntryRef(TypedDict):
    """The agent identifier shared by every scored candidate."""

    agent: str


class RouteEntry(RouteEntryRef):
    """One static route-table candidate."""

    mode: str
    late: bool
    agy_fallback_profile: NotRequired[str]


class RouteSpec(TypedDict):
    """The static routing policy for a task type."""

    role: str
    agents: list[RouteEntry]
    neutral_prior: NotRequired[bool]
    reasoning_efforts: NotRequired[list[str]]
    permission_modes: NotRequired[list[str]]


Score = Tuple[Union[int, float], ...]
ScoredRow = Tuple[Score, RouteEntryRef, str, int]
ScoredSelection = Tuple[Score, RouteEntry, str, int]

# Route table: task_type -> {role, agents:[{agent, mode, late}]}. `mode` is the
# adapter hint ('composer'/'frontier' for cursor; 'cheap'/'full' picks the model).
# `late` entries (prepaid-frontier, paygo) are used only after non-late options.
# Cursor accounting (corrected 2026-06-14 from real usage data): cursor's **Composer** (the orchestrator's
# local cursor-agent lane) is CHEAP — it was only ~3% of usage. That burn was the KEEPALIVE's GitHub
# cursor lane defaulting to gpt-5.5-high Max-Mode Cloud Agents (no --model pin) — a DIFFERENT path, fixed
# separately. So composer stays a normal cheap lane here; it draws the metered API allowance (LOCAL_POLICY.md) (not
# truly unlimited — capacity.py models that + 429-sheds when spent), but it is not the seat to avoid.
# GEMINI: a REASONING seat (≈2nd tier), compute-metered, 5h+weekly prepaid windowed capacity.
# Never mechanical/polish; use capacity.py's steady/reserve/drain policy for substantial good-fit work.
ROUTE_TABLE: dict = {
    # TIER POLICY (2026-08-08, stage 1 of 2): task types are assigned a model LEVEL, not just an
    # agent order. Codex uses mid for routine bounded code and review, full for implementation
    # and consequential planning, and cheap only for explicit structured offloads. Other providers
    # retain their tiers. Modes map to adapters.MODEL_TIERS; unpinned agents ignore the
    # tier and use their single lane, so a tier token there is documentation, not behaviour.
    "mechanical": {
        "role": "code",
        "agents": [  # NO gemini — wasteful for low-reasoning work
            {"agent": "cursor", "mode": "composer", "late": False},
            {"agent": "vibe", "mode": "cheap", "late": False},
            {"agent": "codex", "mode": "mid", "late": False},
            {"agent": "claude", "mode": "cheap", "late": False},
            # Late seat lifted by the ladder (muse_ladder, owner 2026-11-27): rung 1 is always open.
            {"agent": "muse", "mode": "cheap", "late": True},
        ],
    },
    "implement": {
        "role": "code",
        "agents": [
            {"agent": "claude", "mode": "full", "late": False},
            {"agent": "codex", "mode": "full", "late": False},
            {
                "agent": "gemini",
                "mode": "full",
                "late": False,
            },  # reasoning seat; shines when codex/claude 5h-shed
            {"agent": "cursor", "mode": "composer", "late": False},
            {"agent": "vibe", "mode": "full", "late": False},
            {"agent": "muse", "mode": "full", "late": True},  # late seat: metered subscription
            # REMOVED 2026-08-08 (owner policy): the late cursor/frontier lane. Cursor runs Composer
            # ONLY — see adapters.CURSOR_COMPOSER_MODEL. Cursor already appears above on composer, so
            # this entry only ever offered a second, pricier way to reach the same seat.
        ],
    },
    # STAGE 2 (2026-08-10): testgen -> mid. `testgen_gate.py` must pass before a PR, so a generated
    # test that is wrong is caught by machine ground truth rather than by model horsepower — the
    # flagship tier was buying little here. codex Sol->Terra and gemini Pro->Flash-high.
    "testgen": {
        "role": "code_bounded",
        "agents": [  # generated tests must pass testgen_gate.py before PR
            {"agent": "codex", "mode": "mid", "late": False},
            {"agent": "cursor", "mode": "composer", "late": False},
            {"agent": "vibe", "mode": "mid", "late": False},
        ],
    },
    "epic": {
        "role": "planning",
        "agents": [  # vague goal -> structured subtask plan; avoid Claude by default
            {"agent": "gemini", "mode": "full", "late": False},
            {"agent": "codex", "mode": "full", "late": False},
            {"agent": "cursor", "mode": "composer", "late": False},
            {"agent": "vibe", "mode": "full", "late": False},
        ],
    },
    "cross_repo": {
        "role": "planning",
        "agents": [  # coordinated source+consumer planning
            {"agent": "gemini", "mode": "full", "late": False},
            {"agent": "codex", "mode": "full", "late": False},
            {"agent": "cursor", "mode": "composer", "late": False},
            {"agent": "vibe", "mode": "full", "late": False},
        ],
    },
    "runtime_ac": {
        "role": "planning",
        "agents": [  # runtime acceptance-criteria evidence planning
            {"agent": "gemini", "mode": "full", "late": False},
            {"agent": "codex", "mode": "full", "late": False},
            {"agent": "cursor", "mode": "composer", "late": False},
            {"agent": "vibe", "mode": "full", "late": False},
        ],
    },
    "codemod": {
        "role": "code_bounded",
        "agents": [  # cross-file structural campaigns; cheap lanes first
            {"agent": "cursor", "mode": "composer", "late": False},
            {"agent": "vibe", "mode": "cheap", "late": False},
            {"agent": "codex", "mode": "mid", "late": False},
            # gemini full->cheap is the one real behaviour change in stage 1 (3.1 Pro -> 3.7 Flash-low).
            # Watch this cell: if codemod diff quality drops, promote gemini here to 'mid' (Flash-high)
            # rather than reverting the whole tier.
            {"agent": "gemini", "mode": "cheap", "late": False},
        ],
    },
    "polish": {
        "role": "code_bounded",
        "agents": [  # NO gemini — bounded follow-ups are cheap work
            {"agent": "cursor", "mode": "composer", "late": False},
            {"agent": "vibe", "mode": "cheap", "late": False},
            {"agent": "codex", "mode": "mid", "late": False},
        ],
    },
    # STAGE 2 (2026-08-10): review -> mid, deliberately in BOTH directions. gemini drops Pro ->
    # Flash-high (cheaper on a compute-metered seat), while codex Luna->Terra and claude
    # Haiku->Sonnet 5 go UP: review quality feeds the durability labels the whole learner depends
    # on, so it is the one place worth paying more rather than less.
    "review": {
        "role": "review",
        "agents": [
            {"agent": "muse", "mode": "mid", "late": True},  # late seat: metered subscription
            {"agent": "cursor", "mode": "composer", "late": False},
            {"agent": "vibe", "mode": "mid", "late": False},
            {
                "agent": "gemini",
                "mode": "mid",
                "late": False,
            },  # Google = a 5th family; reasoning review is unit-worthy
            {"agent": "codex", "mode": "mid", "late": False},  # only-if-idle enforced below
            {"agent": "claude", "mode": "mid", "late": False},
        ],
    },
}

# The public route table remains a generic mapping for compatibility with its existing consumers;
# this private view records the invariant enforced by the static table above.
_ROUTE_TABLE_TYPED: dict[str, RouteSpec] = ROUTE_TABLE


def _automatic_profiles(entry: RouteEntry, *, transport: str) -> list[dict]:
    """Profiles eligible for a new routing decision for one route-table entry.

    Gemini's tier is a spend policy, so its automatic candidates must carry the
    exact model pinned for the entry's mode.  Historical/replay callers use
    ``execution_profiles`` directly and remain able to name every profile.
    """
    if entry["agent"] == "agy" and transport == "local":
        fallback = entry.get("agy_fallback_profile")
        return [execution_profiles.get_profile(fallback)] if fallback else []
    if entry["agent"] == "gemini" and transport == "local":
        fallback = entry.get("agy_fallback_profile")
        if fallback:
            return [execution_profiles.get_profile(fallback)]
    profiles = [
        profile
        for profile in execution_profiles.profiles_for_agent(entry["agent"], transport=transport)
        if adapters.automatic_profile_within_cap(profile)
    ]
    if entry["agent"] != "gemini":
        return profiles
    tier = adapters.effective_tier("gemini", entry["mode"])
    health = adapters.model_health("gemini", tier)
    if not health["resolvable"] or not health["model"]:
        return []
    expected_model = health["model"]
    return [profile for profile in profiles if profile["requested_model"] == expected_model]


def _route_profiles(
    entry: RouteEntry,
    spec: RouteSpec,
    transport: str,
) -> list[dict]:
    efforts = spec.get("reasoning_efforts")
    if efforts is None:
        return _automatic_profiles(entry, transport=transport)
    return [
        profile
        for profile in execution_profiles.profiles_for_agent(entry["agent"], transport=transport)
        if adapters.automatic_profile_within_cap(profile)
        and profile["reasoning_effort"] in efforts
        and profile.get("permission_mode")
        in spec.get("permission_modes", [profile.get("permission_mode")])
    ]


def _closer_profile_capacity(profile: dict, cap: dict) -> bool:
    agent = cap.get("agents", {}).get(profile["agent"], {})
    pools = profile.get("capacity_pool_ids") or []
    return bool(
        agent.get("state") in {"ok", "warn"}
        and (agent.get("auth") or {}).get("authenticated") is not False
        and cap.get("profiles", {}).get(profile["profile_id"], {}).get("state") in {"ok", "warn"}
        and pools
        and all(cap.get("pools", {}).get(pool, {}).get("state") in {"ok", "warn"} for pool in pools)
    )


def _state(cap: dict, agent: str) -> str:
    return (cap.get("agents", {}).get(agent, {}) or {}).get("state", "unknown")


def _policy(cap: dict, agent: str) -> str:
    return (cap.get("agents", {}).get(agent, {}) or {}).get("policy", "")


def _capacity_policy_bias(task_type: str, agent: str, cap: dict) -> int:
    """Soft capacity policy rank adjustment.

    Negative is better. Keep this after hard state/late checks so policy never jumps a shed/warn/late
    boundary. Gemini drain should spend suitable prepaid window headroom; reserve should hold it behind
    normal ok seats without making it unavailable for worthwhile fallback work.
    """
    if agent not in {"gemini", "agy"}:
        return 0
    policy = _policy(cap, agent)
    if policy == "drain" and task_type in (
        AGY_GOOD_FIT_TASKS if agent == "agy" else GEMINI_GOOD_FIT_TASKS
    ):
        return -1
    if policy == "reserve":
        return 1
    return 0


def _drain_urgency(agent: str, cap: dict) -> float:
    """item 16(e) (2026-07-08): CONTINUOUS use-it-or-lose-it pressure, refining ranking WITHIN a
    capacity tier (the int policy bias above still defines the tier — this never jumps a
    shed/warn/late boundary). For seats reporting windowed-quota fields, unused expiring quota
    close to refresh reads as cheaper: urgency = -(unused_fraction x time_pressure), where
    time_pressure ramps 0 (fresh window) -> 1 (refresh imminent). Seats without the fields (flat
    or unmetered) contribute 0.0 — ranking unchanged. Replaces nothing; deepens the binary drain
    flag into budget pacing (R3: BaRP/ParetoBandit)."""
    row: dict[str, Any] = cap.get("agents", {}).get(agent, {}) or {}
    try:
        soft = float(row.get("soft_units_5h") or 0)
        used = float(row.get("estimated_units_5h") or 0)
        minutes_to_refresh: Any = row.get("minutes_to_window_refresh")
        mins = float(minutes_to_refresh)
    except (TypeError, ValueError):
        return 0.0
    if soft <= 0 or mins < 0:
        return 0.0
    unused_fraction = max(0.0, min(1.0, (soft - used) / soft))
    window_minutes = 300.0  # 5h windows
    time_pressure = max(0.0, min(1.0, 1.0 - mins / window_minutes))
    return -round(unused_fraction * time_pressure, 4)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _exploration_rate(rate: float | None) -> float:
    value = _env_float("ORCH_EXPLORATION_RATE", EXPLORATION_RATE_DEFAULT) if rate is None else rate
    return max(0.0, min(1.0, float(value)))


# The two exploration arms. `balanced` is a POLICY over them, never a mode a run can have: a draw
# under it records the arm it actually used (`_balanced_draw_mode`), so arm identity survives.
EXPLORATION_ARMS = ("epsilon-greedy", "thompson-hybrid")
EXPLORATION_MODE_BALANCED = "balanced"
_WARNED_EXPLORATION_MODES: set[str] = set()


def _exploration_mode(mode: str | None = None) -> str:
    """The configured exploration policy: an arm, or `balanced` (owner decision 2026-12-08).

    An unknown value keeps the default arm, as it always has, and now says so once per process:
    a typo in ORCH_EXPLORATION_MODE used to fall back in silence."""
    raw = (
        (mode or os.environ.get("ORCH_EXPLORATION_MODE") or EXPLORATION_MODE_DEFAULT)
        .strip()
        .lower()
    )
    raw = raw.replace("_", "-")
    aliases = {
        "epsilon": "epsilon-greedy",
        "epsilon-greedy": "epsilon-greedy",
        "egreedy": "epsilon-greedy",
        "thompson": "thompson-hybrid",
        "thompson-hybrid": "thompson-hybrid",
        "hybrid-thompson": "thompson-hybrid",
        "balanced": EXPLORATION_MODE_BALANCED,
    }
    if raw not in aliases and raw not in _WARNED_EXPLORATION_MODES:
        _WARNED_EXPLORATION_MODES.add(raw)
        print(
            f"router: unknown exploration mode {raw!r}; using {EXPLORATION_MODE_DEFAULT} "
            f"(known: epsilon-greedy, thompson-hybrid, balanced)",
            file=sys.stderr,
        )
    return aliases.get(raw, EXPLORATION_MODE_DEFAULT)


def _warn_balanced_fallback(reason: str) -> None:
    """Say once per process, on stderr, that a balanced draw fell back to week parity, and why."""
    reason = reason[:200]
    if reason in _WARNED_EXPLORATION_MODES:
        return
    _WARNED_EXPLORATION_MODES.add(reason)
    print(f"router: balanced exploration used week parity: {reason}", file=sys.stderr)


def _balanced_draw_mode(now: int | None = None) -> str:
    """The arm ONE exploration draw uses under `balanced`: `exploration_collection.choose_mode`.

    The chooser is the one the hosted export uses. Given an empty plan it alternates by UTC week;
    given per-arm deficits it picks the arm further behind. Here the deficit is each arm's distance
    to the leading arm in recorded exploration RUNS, read from the same population and window the
    gate counts (`exploration_review._recorded_exploration_evidence`), so the draw that would close
    the gap is the one taken and both arms accrue at once. Runs, not outcome runs: outcomes land
    hours or days after a start, so balancing on them would keep feeding the arm whose outcomes are
    still pending. At parity the chooser's week parity breaks the tie.

    Deterministic given the Brain and the clock (selection stays a rail). Never raises: an
    unreadable Brain yields equal deficits, so the week parity decides, which still alternates; the
    fallback says why once per process on stderr (`_warn_balanced_fallback`)."""
    try:
        import exploration_collection  # noqa: PLC0415 — imports this module; lazy breaks the cycle
    except Exception as exc:
        _warn_balanced_fallback(f"chooser import failed ({type(exc).__name__}: {exc})")
        week = (int(time.time()) if now is None else now) // (7 * 86400)
        return EXPLORATION_ARMS[week % 2]
    plan: dict = {}
    try:
        import exploration_review  # noqa: PLC0415 — same cycle

        evidence = exploration_review._recorded_exploration_evidence()
        if evidence.get("evidence_error"):
            _warn_balanced_fallback(f"Brain read failed ({evidence['evidence_error']})")
        runs = {
            str(row.get("mode")): int(row.get("runs") or 0)
            for row in evidence.get("mode_counts") or []
        }
        lead = max(runs.get(arm, 0) for arm in EXPLORATION_ARMS)
        plan = {
            "direct_mode_deficits": [
                {"mode": arm, "remaining_outcome_runs": lead - runs.get(arm, 0)}
                for arm in EXPLORATION_ARMS
            ]
        }
    except Exception as exc:
        _warn_balanced_fallback(f"evidence read failed ({type(exc).__name__}: {exc})")
        plan = {}
    mode = exploration_collection.choose_mode(plan, now=now)
    return mode if mode in EXPLORATION_ARMS else EXPLORATION_MODE_DEFAULT


def _learned_rank(learned: dict | None, agent: str, fallback: int) -> int:
    if not learned or agent not in learned:
        return fallback
    value = learned[agent]
    if isinstance(value, dict):
        return int(value.get("rank", fallback))
    return int(value)


def _local_comparative_enabled() -> bool:
    raw = (os.environ.get("ORCH_LOCAL_COMPARATIVE") or "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _comparative_export_path() -> Path:
    if os.environ.get("ORCH_STATE_DIR"):
        state_dir = Path(os.environ["ORCH_STATE_DIR"]).expanduser()
    elif (
        os.environ.get("HANDOFF_DIR")
        and Path(os.environ["HANDOFF_DIR"]).expanduser() != _DEFAULT_HANDOFF_DIR
    ):
        state_dir = Path(os.environ["HANDOFF_DIR"]).expanduser()
    elif Path(feedback.DB_PATH) != _DEFAULT_FEEDBACK_DB:
        state_dir = Path(feedback.DB_PATH).parent
    else:
        state_dir = Path(_DEFAULT_STATE_DIR).expanduser()
    return state_dir / ROUTE_WEIGHTS_EXPORT_NAME


def _comparative_export_doc() -> dict | None:
    path = _comparative_export_path()
    if path not in _COMPARATIVE_EXPORT_CACHE:
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            _COMPARATIVE_EXPORT_CACHE[path] = loaded if isinstance(loaded, dict) else None
        except FileNotFoundError:
            _COMPARATIVE_EXPORT_CACHE[path] = None
        except (OSError, ValueError, TypeError) as exc:
            print(f"[router] cannot load comparative export {path}: {exc}", file=sys.stderr)
            _COMPARATIVE_EXPORT_CACHE[path] = None
    doc = _COMPARATIVE_EXPORT_CACHE[path]
    return doc if isinstance(doc, dict) else None


# P3 (owner, 2026-11-27): the comparative LP's assignment TILTS the pacing draw instead of being a
# tiebreak the draw never reaches. Weight = posterior x pacing x (floor + LP share). The floor keeps
# every family in the draw, including those the LP cannot measure yet (no usage, flat plan, too few
# judged runs), so their records keep updating; the LP is linear and gives all-or-nothing splits.
COMPARATIVE_TILT_FLOOR = 0.25


def _comparative_tilt_floor() -> float:
    raw = (os.environ.get("ORCH_COMPARATIVE_TILT_FLOOR") or "").strip()
    try:
        value = float(raw) if raw else COMPARATIVE_TILT_FLOOR
    except ValueError:
        return COMPARATIVE_TILT_FLOOR
    # A zero or negative floor would remove every family the LP left unassigned from the draw.
    return value if math.isfinite(value) and value > 0 else COMPARATIVE_TILT_FLOOR


def _comparative_shares(task_type: str) -> dict[str, float] | None:
    """Each agent's share of the LP's assigned runs for this task type, or None when not live."""
    doc = _comparative_export_doc()
    block = doc.get("comparative") if doc else None
    if not isinstance(block, dict) or block.get("route_enabled") is not True:
        return None
    assignment = block.get("assignment")
    cells = assignment.get(task_type) if isinstance(assignment, dict) else None
    if not isinstance(cells, dict):
        return None
    runs = {
        agent: float(value)
        for agent, value in cells.items()
        if isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value > 0
    }
    total = sum(runs.values())
    if total <= 0:
        return None
    return {agent: value / total for agent, value in runs.items()}


def _comparative_rank(task_type: str, agent: str) -> int | None:
    doc = _comparative_export_doc()
    if doc is None:
        return None
    comparative_block = doc.get("comparative")
    if (
        not isinstance(comparative_block, dict)
        or comparative_block.get("route_enabled") is not True
    ):
        return None
    rows: list[Any] = []
    task_types = doc.get("task_types")
    if isinstance(task_types, dict):
        section = task_types.get(task_type)
        if isinstance(section, dict) and isinstance(section.get("ranking"), list):
            rows.extend(section["ranking"])
    reserve = doc.get("reserve")
    if isinstance(reserve, dict) and isinstance(reserve.get(task_type), list):
        rows.extend(reserve[task_type])
    for row in rows:
        if isinstance(row, dict) and row.get("agent") == agent:
            rank = row.get("comparative_rank")
            if isinstance(rank, int) and not isinstance(rank, bool) and rank >= 0:
                return rank
            return None
    return None


def _learned_n_obs(learned: dict | None, agent: str) -> int:
    if not learned or agent not in learned:
        return 0
    value = learned[agent]
    if isinstance(value, dict):
        return int(value.get("n_obs") or 0)
    return 0


def _learned_posterior_score(
    learned: dict | None, agent: str, fallback: float
) -> tuple[float, float, int]:
    posterior = fallback
    score = fallback
    n_obs = 0
    if learned and agent in learned and isinstance(learned[agent], dict):
        row = learned[agent]
        try:
            posterior = (
                float(row.get("posterior")) if row.get("posterior") is not None else fallback
            )
        except (TypeError, ValueError):
            posterior = fallback
        try:
            score = float(row.get("score")) if row.get("score") is not None else posterior
        except (TypeError, ValueError):
            score = posterior
        try:
            n_obs = max(0, int(row.get("n_obs") or 0))
        except (TypeError, ValueError):
            n_obs = 0
    return max(0.001, min(0.999, posterior)), max(0.0, score), n_obs


def _prior_posterior_from_rank(idx: int, total: int) -> float:
    """Cold-start prior approximation for Thompson sampling.

    Live learned rows already carry posterior/score. When a candidate has no row, keep the hand-set route
    order as a conservative pseudo-posterior so Thompson exploration does not erase the table prior.
    """
    if total <= 1:
        return 0.60
    step = 0.20 / max(1, total - 1)
    return max(0.45, min(0.70, 0.65 - idx * step))


def _thompson_sample(row: ScoredRow, learned: dict | None, rng, *, total_candidates: int) -> float:
    _score_tuple, entry, _st, idx = row
    fallback = _prior_posterior_from_rank(idx, total_candidates)
    posterior, score, n_obs = _learned_posterior_score(learned, entry["agent"], fallback)
    strength = max(1.0, float(getattr(feedback, "PRIOR_STRENGTH", 8.0)) + float(n_obs))
    alpha = max(0.001, posterior * strength)
    beta = max(0.001, (1.0 - posterior) * strength)
    effort_multiplier = score / posterior if posterior > 0 else 1.0
    effort_multiplier = max(0.0, min(1.5, effort_multiplier))
    return rng.betavariate(alpha, beta) * effort_multiplier


def entry_agent(picked: ScoredRow) -> str:
    """Agent name out of a scored-selection tuple, for heartbeat refs."""
    try:
        return str(picked[1].get("agent") or "?")
    except Exception:
        return "?"


def _capability_heartbeat(capability_id: str, event_type: str, *, ref: str = "") -> None:
    """Record that a routing capability ran. Daily-coalesced (routing runs many times per tick),
    lazy import, never raises, inert outside an active tick. (2026-08-09)"""
    try:
        import capabilities

        capabilities.daily_heartbeat(capability_id, event_type, ref=ref or None)
    except Exception:
        pass


def _thompson_exploration_choice(
    scored: list[ScoredSelection], learned: dict | None, rng
) -> ScoredSelection | None:
    """Choose a same-policy-tier challenger with a Thompson-style posterior sample.

    This is intentionally hybrid: the router still enters exploration only under ε, and this helper can
    only choose from the winner's existing policy tier. It cannot jump to late/paygo or warn capacity while
    an ok non-late winner exists.
    """
    if len(scored) < 2:
        return None
    winner_policy = scored[0][0][:4]  # under-cap, non-late, ok-before-warn, capacity-policy bias
    pool = [row for row in scored[1:] if row[0][:4] == winner_policy]
    if not pool:
        return None
    total = len(scored)
    best = max(
        pool, key=lambda row: (_thompson_sample(row, learned, rng, total_candidates=total), -row[3])
    )
    return best


def _exploration_choice(
    scored: list[ScoredSelection], learned: dict | None, rng
) -> ScoredSelection | None:
    """Choose a same-policy-tier challenger, preferring the least-observed agent.

    Exploration should refresh posteriors without violating the router's hard economics:
    do not jump to late/paygo or warn/over-cap candidates while an ok/non-late candidate
    exists in the winner's tier.
    """
    if len(scored) < 2:
        return None
    winner_policy = scored[0][0][:4]  # under-cap, non-late, ok-before-warn, capacity-policy bias
    pool = [row for row in scored[1:] if row[0][:4] == winner_policy]
    if not pool:
        return None
    min_n = min(_learned_n_obs(learned, row[1]["agent"]) for row in pool)
    least_observed = [row for row in pool if _learned_n_obs(learned, row[1]["agent"]) == min_n]
    return rng.choice(least_observed)


def _pacing_shed_fallback(cap: dict, agent: str) -> bool:
    """Only quota pacing may fail toward motion; auth/model/manual holds remain closed."""
    row = cap.get("agents", {}).get(agent, {})
    pace = row.get("pacing") or {}
    return (
        pace.get("state") == "shed"
        and row.get("state") == "shed"
        and row.get("policy") not in ("auth-failed", "model-unresolvable")
        and "shed flag" not in row.get("reason", "")
        and "manual" not in row.get("reason", "").lower()
    )


def _measured_pacing(row: dict) -> bool:
    pace = row.get("pacing") or {}
    return pace.get("state") in ("ok", "warn", "shed") and pace.get("routing_weight") is not None


def _pacing_choice(scored, cap, learned, rng, tilt=None):
    """Posterior × literal pacing weight; warn-zero before shed fallback.

    `tilt` ({agent: LP share}, from `_comparative_shares`) multiplies each weight by
    floor + share; an agent absent from the LP keeps the floor. Fail-toward-motion is untouched.
    """

    def measured(row):
        agent = row[1]["agent"]
        return agent in PACING_POOLS and _measured_pacing(cap.get("agents", {}).get(agent, {}))

    if not any(measured(row) for row in scored):
        return scored[0], None
    rows = []
    for row in scored:
        _, entry, state, idx = row
        pace = cap.get("agents", {}).get(entry["agent"], {}).get("pacing") or {}
        # Unmetered seats compete neutrally; this does not invent a usage reading.
        weight = float(pace["routing_weight"]) if measured(row) else 1.0
        if measured(row) and pace.get("state") == "warn" and weight > pacing.WARN_WEIGHT_CAP:
            # Enforce WARN_WEIGHT_CAP on every measured warn row (historical or live #1045).
            weight = pacing.WARN_WEIGHT_CAP
        posterior, _, _ = _learned_posterior_score(
            learned, entry["agent"], _prior_posterior_from_rank(idx, len(scored))
        )
        rows.append((row, posterior, max(0.0, weight)))
    non_shed = [r for r in rows if r[0][2] in ("ok", "warn")]
    eligible = non_shed or rows

    # Keep load, late-seat and capacity-policy boundaries. Pacing weights replace
    # ok-before-warn ranking so measured warn seats can compete with neutral ones.
    def policy_tier(item):
        score = item[0][0]
        return score[:2] + score[3:5]

    def legacy_tier(item):
        # Full discrete+drain prefix (ok-before-warn included); learned rank excluded.
        return item[0][0][:5]

    best_tier = min(policy_tier(r) for r in eligible)
    paced = [r for r in eligible if policy_tier(r) == best_tier]
    if not any(measured(r[0]) for r in paced):
        # Stripped tier is unmeasured-only. Restore ok-before-warn so a drain-urgent
        # warn cannot outrank ok; pace if that legacy tier still has measurements.
        best_legacy = min(legacy_tier(r) for r in eligible)
        eligible = [r for r in eligible if legacy_tier(r) == best_legacy]
        if not any(measured(r[0]) for r in eligible):
            return eligible[0][0], None
    else:
        eligible = paced
    positive = [r for r in eligible if non_shed and r[2] > 0]
    tier = positive or eligible
    policy = (
        "posterior*pacing" if positive else "fallback-warn" if non_shed else "fail-toward-motion"
    )
    floor = _comparative_tilt_floor() if tilt else 0.0
    weights = [
        r[1]
        * (r[2] if positive else 1.0)
        * ((floor + tilt.get(r[0][1]["agent"], 0.0)) if tilt else 1.0)
        for r in tier
    ]
    # Zero posterior mass is uninformative; it must not stop all-shed motion.
    if sum(weights) <= 0:
        weights = [1.0] * len(tier)
    if policy == "fail-toward-motion":
        picked = max(tier, key=lambda r: r[1])
    else:
        picked = rng.choices(tier, weights=weights, k=1)[0]
    decision = {
        "policy": policy,
        "candidates": [
            {
                "agent": r[0][1]["agent"],
                "state": r[0][2],
                "posterior": r[1],
                "routing_weight": r[2],
                "pacing": cap.get("agents", {}).get(r[0][1]["agent"], {}).get("pacing"),
                "reason": cap.get("agents", {}).get(r[0][1]["agent"], {}).get("reason"),
            }
            for r in rows
        ],
    }
    if tilt and policy != "fail-toward-motion":
        # `tier` keeps each drawn candidate's weight with and without the tilt, so a run record can be
        # graded against its own no-tilt baseline (campaign P3 pass number, 2026-11-27).
        decision["comparative_tilt"] = {
            "floor": floor,
            "shares": dict(sorted(tilt.items())),
            "tier": [
                {
                    "agent": r[0][1]["agent"],
                    "base": r[1] * (r[2] if positive else 1.0),
                    "tilted": w,
                }
                for r, w in zip(tier, weights)
            ],
        }
    return picked[0], decision


def route_decision_record(pick: dict | None) -> dict | None:
    """The compact, JSON-safe part of a select_agent pick that a run record keeps: who was chosen, how
    (route_source, pacing policy), the comparative tilt with its per-candidate weights and, for a role
    pick, the learned bucket that ranked it. None when the pick carries none of these (nothing was
    drawn or ranked, so there is no decision to grade)."""
    if not pick or not pick.get("agent"):
        return None
    decision = pick.get("pacing_decision") or {}
    # A role pick (roles.route_role) names the learned weights that ranked it; that is a decision
    # to grade even without a pacing draw (the review-outcomes chain counts judge picks by it).
    learned = {k: pick[k] for k in ("learned_bucket", "learned_n_obs", "seat_policy") if k in pick}
    # `learned_n_obs` alone never makes a record: select_agent sets it on every pick, and a pick with
    # no draw, ladder, bucket or exploration is still no decision to grade (comparative-tilt's
    # population counts recorded decisions, so a record here would widen it).
    ranked_by = {k: v for k, v in learned.items() if k != "learned_n_obs"}
    # An exploration pick is a decision too, and the one exploration_review grades by mode. Until
    # 2026-12-07 it carried no pacing draw (exploration skips pacing), so this returned None for it
    # and the lanes' starts (dispatcher `delegate --agent`, recorded `caller_pinned`) kept no trace
    # that the router had explored: 0 exploration runs in 120 days against ~5% of every pick.
    explored = bool(pick.get("exploration"))
    if not decision and not pick.get("muse_ladder") and not ranked_by and not explored:
        return None
    record = {
        "chosen": pick["agent"],
        "route_source": pick.get("route_source"),
        "policy": decision.get("policy"),
        **learned,
    }
    if explored:
        record["exploration"] = True
        record["exploration_mode"] = pick.get("exploration_mode") or EXPLORATION_MODE_DEFAULT
    if decision.get("comparative_tilt"):
        record["comparative_tilt"] = decision["comparative_tilt"]
    if pick.get("muse_ladder"):
        record["muse_ladder"] = pick["muse_ladder"]
    return record


def select_agent(
    task_type: str,
    cap: dict,
    *,
    allow_warn: bool = True,
    load: dict | None = None,
    per_agent_cap: int = PER_AGENT_TICK_CAP,
    learned: dict | None = None,
    only: set | None = None,
    exploration_rate: float | None = None,
    exploration_mode: str | None = None,
    rng=None,
    profile_seed: int | None = None,
    profile_scores: dict[str, float] | None = None,
    causal_context: dict | None = None,
    profile_transport: str = "local",
    simulate: bool = False,
    closer_category: str | None = None,
    independent_of_provider: str | None = None,
    size_tasks: int | None = None,
):
    """Pick the best available agent entry for a task, or None if none have capacity.

    With pacing, sample positive posterior*weight, then fallback-warn, then
    fail-toward-motion for quota-only shed pools. Preserve tick load limits;
    retain every candidate's pacing numbers in the decision/dispatch metadata.
    Without pacing: state in {ok, warn(if allow_warn)}; shed/unknown skipped. Ranked by
    (under-tick-cap first, then non-late, then ok-before-warn, then capacity policy, then
    comparative rank when ORCH_LOCAL_COMPARATIVE!=0 and route_enabled is true, then LEARNED rank),
    with ROUTE_TABLE order as a stable tiebreak. The under-cap key SPREADS concurrent work; the
    comparative and learned keys reorder agents within a capacity tier, recording
    `route_source="route_weights_comparative"` when the comparative term changed the pick.
    `learned` = {agent: rank} or {agent: {rank,n_obs,...}} for THIS task_type (0 = best); absent
    agents sort after known ones.
    `only` (optional) = restrict candidates to this set of agents (e.g. KEEPALIVE_AGENTS for remote).
    With exploration enabled, occasionally pick a same-policy-tier challenger. The default
    epsilon-greedy mode refreshes least-observed eligible agents inside the same ε cap; Thompson-hybrid
    remains available as an override for posterior-sampling challenger reviews.
    `simulate=True` suppresses routing-use heartbeats for offline policy analysis.
    """
    spec = _ROUTE_TABLE_TYPED.get(task_type)
    if not spec:
        return None
    # The seat's ordinary Gemini bucket can be exhausted while its independent
    # third-party bucket remains available. Never override authentication,
    # explicit shed, model-health, or other non-quota decisions.
    if profile_transport == "local":
        gem = cap.get("agents", {}).get("gemini", {})
        if (
            isinstance(gem, dict)
            and gem.get("state") in {"ok", "warn"}
            and (gem.get("auth") or {}).get("authenticated") is not False
            and task_type in AGY_GOOD_FIT_TASKS
            and not spec.get("neutral_prior")
        ):
            import agy_fallback

            partner = agy_fallback.select(purpose="partner")
            if partner:
                draining = agy_fallback.weekly_drain()
                cap = {
                    **cap,
                    "agents": {
                        **cap.get("agents", {}),
                        "agy": {
                            "state": "ok",
                            "policy": "drain" if draining else "partner-backup",
                            "reason": "Antigravity partner capacity available for Claude backup or weekly drain",
                        },
                    },
                    "profiles": {**cap.get("profiles", {}), partner: {"state": "ok"}},
                }
                entries = list(spec["agents"])
                insertion = next(
                    (i for i, item in enumerate(entries) if item["agent"] == "claude"), len(entries)
                )
                entries.insert(
                    insertion,
                    {"agent": "agy", "mode": "mid", "late": False, "agy_fallback_profile": partner},
                )
                spec = {**spec, "agents": entries}
                if learned and "agy" not in learned and "claude" in learned:
                    learned = {**learned, "agy": learned["claude"]}
        if isinstance(gem, dict) and gem.get("policy") in {
            "weekly-polled-cap",
            "window-polled-cap",
        }:
            import agy_fallback

            fallback = agy_fallback.select()
            if fallback:
                cap = {
                    **cap,
                    "agents": {
                        **cap.get("agents", {}),
                        "gemini": {
                            **gem,
                            "state": "ok",
                            "policy": "agy-third-party-fallback",
                            "reason": "Gemini quota exhausted; independent Antigravity third-party quota available",
                        },
                    },
                    "profiles": {**cap.get("profiles", {}), fallback: {"state": "ok"}},
                }
                if not spec.get("neutral_prior") and not any(
                    e["agent"] == "gemini" for e in spec["agents"]
                ):
                    spec = {
                        **spec,
                        "agents": [
                            *spec["agents"],
                            {"agent": "gemini", "mode": "mid", "late": True},
                        ],
                    }
    load = load or {}
    neutral = bool(spec.get("neutral_prior"))
    if neutral and learned is None:
        learned = {
            entry["agent"]: {"rank": 0, "n_obs": 0, "posterior": 0.5, "score": 0.5}
            for entry in spec["agents"]
        }
    scored: list[ScoredSelection] = []
    base_scored: list[ScoredSelection] = []
    comparative_on = profile_transport == "local" and _local_comparative_enabled()
    pacing_active = any(_measured_pacing(r) for r in cap.get("agents", {}).values())
    # Muse's ladder (owner 2026-11-27): on work at or below its level it is not a late seat.
    ladder = (
        muse_ladder.decision(task_type, size_tasks)
        if profile_transport == "local" and not neutral
        else None
    )
    for idx, entry in enumerate(spec["agents"]):
        if entry["agent"] == "gemini" and _policy(cap, "gemini") == "agy-third-party-fallback":
            import agy_fallback

            fallback = agy_fallback.select()
            if not fallback:
                continue
            entry = {**entry, "agy_fallback_profile": fallback}
        if only is not None and entry["agent"] not in only:
            continue
        # backup-only seats (BACKUP_AGENTS, empty since 2026-11-11): never auto-selected; reachable
        # only when a caller explicitly restricts to them via `only`.
        if (
            not neutral
            and entry["agent"] in BACKUP_AGENTS
            and not (only and entry["agent"] in only)
        ):
            continue
        st = _state(cap, entry["agent"])
        if neutral and st not in {"ok", "warn"}:
            continue
        # Merged shed/unknown skips the seat regardless of pacing.state; pass 3 mirrors that as PASS3_HELD.
        if st == "unknown" or (st == "shed" and not _pacing_shed_fallback(cap, entry["agent"])):
            continue
        if st == "warn" and not allow_warn:
            continue
        raw_agent_profiles = execution_profiles.profiles_for_agent(
            entry["agent"], transport=profile_transport
        )
        agent_profiles = _route_profiles(
            entry,
            spec,
            profile_transport,
        )
        if neutral and not agent_profiles:
            continue
        if (
            entry["agent"] == "gemini"
            and not agent_profiles
            and (raw_agent_profiles or profile_transport != "remote")
        ):
            # A missing tier profile is a configuration fault. Do not turn it into
            # a profile-less Gemini dispatch that bypasses the model policy.
            continue
        if entry["agent"] == "codex" and execution_profiles.codex_operator_tier_override(
            entry.get("mode")
        ):
            if neutral:
                expected_model = adapters.resolve_model(
                    "codex", adapters.effective_tier("codex", entry.get("mode"))
                )
                agent_profiles = [
                    p
                    for p in agent_profiles
                    if expected_model and p["requested_model"] == expected_model
                ]
            else:
                agent_profiles = []
        elif entry["agent"] == "codex" and not neutral:
            preferred = execution_profiles.default_codex_profile(task_type, entry.get("mode"))
            agent_profiles = [p for p in agent_profiles if p["profile_id"] == preferred]
        if neutral:
            agent_profiles = [p for p in agent_profiles if _closer_profile_capacity(p, cap)]
            if not agent_profiles:
                continue
        if agent_profiles and not any(
            (
                cap.get("profiles", {}).get(profile["profile_id"], {}).get("state", st)
                not in ("shed", "unknown")
                or (st == "shed" and _pacing_shed_fallback(cap, entry["agent"]))
            )
            for profile in agent_profiles
        ):
            # A shared provider pool can shed every model profile while the
            # coarse agent snapshot still says OK. Treat that agent as
            # unavailable so the deterministic router can fall through to the
            # next agent instead of selecting profile=None and crashing.
            continue
        over_cap = 1 if load.get(entry["agent"], 0) >= per_agent_cap else 0
        score: Score = (
            over_cap,
            (
                0
                if not entry["late"]
                or (entry["agent"] == muse_ladder.LADDER_AGENT and ladder and ladder["lifted"])
                else 1
            ),
            0 if st == "ok" else 1,
            (
                (
                    1
                    if _policy(cap, entry["agent"]) == "reserve"
                    else -1 if _policy(cap, entry["agent"]) == "drain" else 0
                )
                if neutral
                else _capacity_policy_bias(task_type, entry["agent"], cap)
            ),
            _drain_urgency(entry["agent"], cap),
        )  # 16(e): continuous pacing within the tier
        # Stable table rank is the legacy learned-rank fallback.
        learned_term = (
            _learned_rank(learned, entry["agent"], len(learned) + idx) if learned else idx
        )
        base_score: Score = score + (learned_term,)
        if comparative_on:
            comp_rank = _comparative_rank(task_type, entry["agent"])
            comp_term: Score = (0, comp_rank) if comp_rank is not None else (1, 0)
            score = score + comp_term + (learned_term,)
        else:
            score = base_score
        scored.append((score, entry, st, idx))
        base_scored.append((base_score, entry, st, idx))
    if not scored:
        return None
    scored.sort(key=lambda x: x[0])  # stable -> preserves table order within a score
    base_scored.sort(key=lambda x: x[0])
    picked = scored[0]
    explored = False
    rng = rng or random
    cold_start = neutral and not any(
        _learned_n_obs(learned, entry["agent"]) > 0 for entry in spec["agents"]
    )
    if cold_start:
        # Sample only an equally admissible capacity tier. This is allocation of
        # an already-needed job, not extra comparison/benchmark dispatches.
        tier = base_scored[0][0][:5]
        picked = rng.choice([row for row in base_scored if row[0][:5] == tier])
    pacing_decision = None
    # Draw legacy exploration first so pacing cannot consume or suppress the
    # unrelated pools' exploration share. Pace only the exploitation choice.
    epsilon = _exploration_rate(exploration_rate)
    draw_mode = ""
    if epsilon > 0 and rng.random() < epsilon:
        mode = _exploration_mode(exploration_mode)
        if mode == EXPLORATION_MODE_BALANCED:
            mode = _balanced_draw_mode()
        draw_mode = mode
        exploration_scored = base_scored
        if pacing_active:
            exploration_scored = [r for r in base_scored if r[2] != "shed"]
        challenger = (
            _thompson_exploration_choice(exploration_scored, learned, rng)
            if mode == "thompson-hybrid"
            else _exploration_choice(exploration_scored, learned, rng)
        )
        if challenger is not None:
            picked = challenger
            explored = True
            if mode == "thompson-hybrid" and not simulate:
                # Records when Thompson sampling ACTUALLY chose a challenger — not merely when the
                # flag is set — so the capability's evidence reflects real use. Daily-coalesced:
                # routing runs many times per tick. (2026-08-09)
                _capability_heartbeat(
                    "thompson-hybrid-routing",
                    "invocation",
                    ref=f"{task_type}:{entry_agent(challenger)}",
                )
    baseline_picked = base_scored[0]
    if pacing_active and not explored and not cold_start:
        picked, pacing_decision = _pacing_choice(
            base_scored,
            cap,
            learned,
            rng,
            tilt=_comparative_shares(task_type) if comparative_on else None,
        )
        if pacing_decision and pacing_decision.get("comparative_tilt") and not simulate:
            _capability_heartbeat(
                "comparative-tilt",
                "invocation",
                ref=f"{task_type}:{entry_agent(picked)}",
            )
        if comparative_on and pacing_decision is None:
            # Comparative keys follow the five capacity keys: the same candidates
            # reach the same unmeasured fallback in either ordering. Replaying
            # that deterministic path consumes no random draws. Weighted pacing
            # retains its policy and is never attributed to comparative ranking.
            baseline_picked = picked
            picked, _ = _pacing_choice(scored, cap, learned, rng)
    _, entry, st, _idx = picked
    route_source = (
        "route_weights_comparative"
        if (
            comparative_on
            and not explored
            and not cold_start
            and pacing_decision is None
            and entry["agent"] != baseline_picked[1]["agent"]
        )
        else "route_weights"
    )
    result = {
        **entry,
        "state": st,
        "capacity_policy": _policy(cap, entry["agent"]),
        "route_source": route_source,
        **({"pacing_decision": pacing_decision} if pacing_decision else {}),
        **({"muse_ladder": ladder} if ladder else {}),
        "exploration": explored,
        # The arm this draw USED, never the policy: `balanced` resolved to one arm above.
        "exploration_mode": draw_mode if explored else "",
        # The chosen agent's observations in the learned weights that ranked this pick (0 without
        # them). route_decision_record keeps it on a decision it already records, so feedback-store's
        # value chain sees a dispatch routed from the store's weights, not only a role pick (which
        # roles.route_role overwrites with its own bucket's count).
        "learned_n_obs": _learned_n_obs(learned, entry["agent"]),
        **(
            {
                "neutral_prior": True,
                "cold_start": cold_start,
                "evidence_state": (
                    "sparse"
                    if max(
                        (_learned_n_obs(learned, e["agent"]) for e in spec["agents"]),
                        default=0,
                    )
                    < feedback.PRIOR_STRENGTH
                    else "observed"
                ),
                "eligible_provider_ids": sorted({r[1]["agent"] for r in scored}),
            }
            if neutral
            else {}
        ),
    }
    profiles = _route_profiles(
        entry,
        spec,
        profile_transport,
    )
    if (
        entry["agent"] == "gemini"
        and not profiles
        and not neutral
        and (
            profile_transport != "remote"
            or execution_profiles.profiles_for_agent("gemini", transport=profile_transport)
        )
    ):
        # Model health may change since admission (for example a catalog refresh).
        # Never turn that disappearance into an unprofiled local dispatch.
        return None
    if neutral and not profiles:
        return None
    if entry["agent"] == "codex" and execution_profiles.codex_operator_tier_override(
        entry.get("mode")
    ):
        if neutral:
            expected_model = adapters.resolve_model(
                "codex", adapters.effective_tier("codex", entry.get("mode"))
            )
            profiles = [
                p for p in profiles if expected_model and p["requested_model"] == expected_model
            ]
            if not profiles:
                return None
        else:
            profiles = []
            result["reasoning_effort"] = execution_profiles.get_profile(
                execution_profiles.default_codex_profile(task_type, entry.get("mode"))
            )["reasoning_effort"]
    elif entry["agent"] == "codex" and not neutral:
        preferred = execution_profiles.default_codex_profile(task_type, entry.get("mode"))
        profiles = [profile for profile in profiles if profile["profile_id"] == preferred]
    if profiles:
        candidate_ids = [profile["profile_id"] for profile in profiles]
        gates = {
            profile_id: {
                "eligible": (
                    _closer_profile_capacity(execution_profiles.get_profile(profile_id), cap)
                    if neutral
                    else (
                        cap.get("profiles", {}).get(profile_id, {}).get("state", st)
                        not in ("shed", "unknown")
                        or (st == "shed" and _pacing_shed_fallback(cap, entry["agent"]))
                    )
                ),
                "capacity_state": cap.get("profiles", {}).get(profile_id, {}).get("state", st),
            }
            for profile_id in candidate_ids
        }
        static_scores = {
            profile["profile_id"]: (
                float(profile_scores.get(profile["profile_id"], 0.0))
                if profile_scores
                else 0.0 if neutral else float(profile.get("prior_offset") or 0.0)
            )
            for profile in profiles
        }
        if neutral and profile_seed is None:
            profile_seed = int(rng.random() * (2**32))
        envelope = execution_profiles.select_profile(
            task_type,
            (causal_context or {}).get("target"),
            candidate_ids,
            rng_seed=int(profile_seed or 0),
            scores=static_scores,
            gate_results=gates,
            exploration=explored or cold_start,
            exploration_policy=(
                "neutral-cold-start"
                if cold_start
                else (
                    f"{draw_mode}-profile"
                    if explored or cold_start
                    else "deterministic-profile-prior"
                )
            ),
            causal_context=causal_context,
        )
        if not envelope["selected_profile_id"]:
            return None
        selected = execution_profiles.get_profile(envelope["selected_profile_id"])
        result.update(
            {
                "selected_profile_id": selected["profile_id"],
                "requested_model": selected["requested_model"],
                "reasoning_effort": selected["reasoning_effort"],
                "permission_mode": selected["permission_mode"],
                "transport": profile_transport,
                "profile_decision": envelope,
                "candidate_profile_ids": envelope["candidate_profile_ids"],
                "profile_policy_version": envelope["policy_version"],
                "profile_assignment_probability": envelope["assignment_probability"],
                "profile_rng_seed": envelope["rng_seed"],
            }
        )
    return result


def replay_profile_choice(assignment: dict) -> dict | None:
    envelope = assignment.get("profile_decision")
    return execution_profiles.replay_decision(envelope) if envelope else None


def learned_ranks(*, locked_tasks: list[str] | None = None) -> dict | None:
    """Build {task_type: {agent: rank}} from the feedback store's current learned weights (0 = best,
    by descending score). Empty/None until relearn()/relearn_quality() has run — so the live planner
    applies learning when it exists and falls back to the hand-set prior when it doesn't.
    Append any task types whose reads hit a database lock to `locked_tasks`, when supplied."""
    out = {}
    for tt in ROUTE_TABLE:
        try:
            w = feedback.current_weights(tt)
        except Exception as exc:
            if (
                locked_tasks is not None
                and isinstance(exc, sqlite3.OperationalError)
                and feedback.is_database_locked(exc)
            ):
                locked_tasks.append(tt)
            w = []
        if w:
            out[tt] = {
                row["agent"]: {
                    "rank": i,
                    "n_obs": row.get("n_obs") or 0,
                    "posterior": row.get("posterior"),
                    "score": row.get("score"),
                }
                for i, row in enumerate(w)
            }
    return out or None


# ---------------------------------------------------------------------------------------------
# Receiver recommendation for the lane relay (Decide stage, a RAIL: deterministic, model-free).
# The relay's rule since the lanes existed has been "codex unless shed, else claude" — capacity
# only. The learner's weights never reached that decision, and when they were inspected on
# 2026-09-15 they would have sent implementation work to cursor (implement score .72 vs codex .05,
# on implausible cost telemetry) while cursor's merged work regressed 3x more often than codex's.
# So the learned order is followed ONLY when the ground truth agrees: the candidate's broke-later
# rate on merges at least a week old, over at least RECEIVER_MIN_N resolved merges, must be no worse
# than the default's by more than RECEIVER_DURABILITY_TOLERANCE. Otherwise the default stands, and
# the reason names the numbers. Data-gated, not time-gated: re-evaluated on every call.
RECEIVER_DEFAULT_ORDER = ("codex", "claude")
RECEIVER_MIN_N = 20
RECEIVER_DURABILITY_TOLERANCE = 0.02
RECEIVER_WINDOW_DAYS = 90
RECEIVER_BAD_DURABILITY = ("broke_later", "reverted", "reopened", "abandoned")
# Rows whose durability was CHECKED before this moment hold "durable" under an older definition. The
# sweep produced only durable/reverted/reopened until c76e7e0 (2026-08-29) taught it to find the fix PR
# that names a merge, and a verdict is terminal, so those rows were never re-judged: every merged agent
# row from June to early August reads "durable" with zero broke-later — not because the work held but
# because nothing looked. Mixing them in dilutes every agent's rate (codex read 3.2% over 90 days
# against 7.2% over the judged month) and could hide a real difference inside the tolerance. The
# receiver rail therefore compares agents only over rows judged since detection existed, and says so.
# ONE definition: feedback owns the floor, and since 2026-09-21 both route-weight learners use it.
DURABILITY_DETECTION_SINCE = feedback.DURABILITY_DETECTION_SINCE
DURABILITY_DETECTION_SINCE_DATE = feedback.DURABILITY_DETECTION_SINCE_DATE


def merged_durability_by_agent(
    *, window_days: int = RECEIVER_WINDOW_DAYS, min_age_days: int = 7, now: int | None = None
) -> dict[str, dict]:
    """{agent: {resolved, bad, bad_rate}} over merged outcomes whose durability is resolved, at least
    min_age_days old, inside the window, and JUDGED since broke-later detection existed
    (DURABILITY_DETECTION_SINCE; a row with no checked timestamp counts by its own ts). Bot and owner
    rows (attribution_source `bot:*` / `human`) are excluded, so the table compares agents with agents.
    """
    now = int(now or time.time())
    since, until = now - window_days * 86400, now - min_age_days * 86400
    out: dict[str, dict] = {}
    with feedback._conn() as c:
        rows = c.execute(
            "SELECT r.agent, o.durability, r.routing_metadata FROM runs r "
            "JOIN outcomes o ON o.run_id=r.run_id WHERE o.merged=1 AND r.ts>=? AND r.ts<=? "
            "AND COALESCE(o.durability_checked_ts, r.ts)>=?",
            (since, until, DURABILITY_DETECTION_SINCE),
        ).fetchall()
    for agent, durability, metadata_raw in rows:
        source = str(feedback._routing_metadata_dict(metadata_raw).get("attribution_source") or "")
        if not agent or agent == "none" or source.startswith("bot:") or source == "human":
            continue
        if durability not in ("durable",) + RECEIVER_BAD_DURABILITY:
            continue
        cell = out.setdefault(agent, {"resolved": 0, "bad": 0, "bad_rate": None})
        cell["resolved"] += 1
        cell["bad"] += 1 if durability in RECEIVER_BAD_DURABILITY else 0
    for cell in out.values():
        cell["bad_rate"] = cell["bad"] / cell["resolved"] if cell["resolved"] else None
    return out


def receiver_population(*, window_days: int = RECEIVER_WINDOW_DAYS, min_age_days: int = 7) -> str:
    """The population every receiver verdict is measured on, in one sentence for the relay's log."""
    return (
        f"merges >={min_age_days}d old within {window_days}d, durability judged since "
        f"{DURABILITY_DETECTION_SINCE_DATE}"
    )


def recommend_receiver(
    task_type: str = "implement",
    *,
    allowed: tuple[str, ...] = RECEIVER_DEFAULT_ORDER,
    cap: dict | None = None,
    learned: dict | None = None,
    durability: dict[str, dict] | None = None,
) -> dict:
    """Which agent should take the next lane round. Returns {agent, source, reason, candidates}."""
    cap = load_capacity() if cap is None else cap
    available = [a for a in allowed if _state(cap, a) != "shed"]
    default = next((a for a in RECEIVER_DEFAULT_ORDER if a in available), None)
    if default is None:
        return {
            "agent": None,
            "source": "none",
            "reason": f"every allowed agent is shed ({', '.join(allowed)})",
            "candidates": [],
            "population": receiver_population(),
        }
    ranks = (learned if learned is not None else (learned_ranks() or {})).get(task_type) or {}
    ordered = sorted((a for a in ranks if a in available), key=lambda a: ranks[a]["rank"])
    if not ordered or ordered[0] == default:
        why = "no learned weights for this task type" if not ordered else "learned order agrees"
        return {
            "agent": default,
            "source": "default",
            "reason": why,
            "candidates": ordered,
            "population": receiver_population(),
        }
    candidate = ordered[0]
    table = merged_durability_by_agent() if durability is None else durability
    cand, base = table.get(candidate, {}), table.get(default, {})
    c_rate, b_rate = cand.get("bad_rate"), base.get("bad_rate")
    if (cand.get("resolved") or 0) < RECEIVER_MIN_N or c_rate is None:
        reason = (
            f"learned top {candidate} has {cand.get('resolved') or 0} resolved merges "
            f"(< {RECEIVER_MIN_N}); default {default} stands"
        )
        return {
            "agent": default,
            "source": "default",
            "reason": reason,
            "candidates": ordered,
            "population": receiver_population(),
        }
    if b_rate is not None and c_rate > b_rate + RECEIVER_DURABILITY_TOLERANCE:
        reason = (
            f"learned top {candidate} breaks later {c_rate:.1%} vs {default} {b_rate:.1%} "
            f"(tolerance {RECEIVER_DURABILITY_TOLERANCE:.0%}); default {default} stands"
        )
        return {
            "agent": default,
            "source": "default",
            "reason": reason,
            "candidates": ordered,
            "population": receiver_population(),
        }
    reason = (
        f"learned top {candidate}: breaks later {c_rate:.1%} over {cand['resolved']} merges"
        + (f" vs {default} {b_rate:.1%}" if b_rate is not None else "")
    )
    return {
        "agent": candidate,
        "source": "learned",
        "reason": reason,
        "candidates": ordered,
        "population": receiver_population(),
    }


def select_remote_agent(
    task_type: str,
    cap: dict,
    *,
    load: dict | None = None,
    learned: dict | None = None,
    high_leverage: bool = False,
):
    """Gate #2: choose which `agent:<X>` label to apply for REMOTE keepalive delegation. Route-table +
    learned-weights + capacity ranking, restricted to keepalive-runnable lanes (KEEPALIVE_AGENTS;
    vibe has no remote lane). RESERVE_AGENTS (claude) are EXCLUDED for routine work — Claude's
    weekly cap is scarce — and used ONLY when `high_leverage=True` or no cheaper keepalive agent has
    capacity (last-resort). Returns the chosen entry {agent, mode, state} or None. The caller hands the
    agent to dispatcher.delegate_remote()."""
    measured_ok_reserves = {
        agent
        for agent in RESERVE_AGENTS
        if _measured_pacing(cap.get("agents", {}).get(agent, {}))
        and cap["agents"][agent]["pacing"]["state"] == "ok"
    }
    pool = (
        KEEPALIVE_AGENTS
        if high_leverage
        else (KEEPALIVE_AGENTS - RESERVE_AGENTS) | measured_ok_reserves
    )
    pick = select_agent(
        task_type,
        cap,
        load=load,
        learned=learned,
        only=pool,
        profile_transport="remote",
    )
    if (
        pick is None or pick["state"] == "shed"
    ) and not high_leverage:  # last resort: nothing cheaper has capacity -> allow reserve
        pick = select_agent(
            task_type,
            cap,
            load=load,
            learned=learned,
            only=KEEPALIVE_AGENTS,
            profile_transport="remote",
        )
    return pick


# ---- Mode choice: LOCAL FIRST, offload to hosted keepalive under load (owner decision 2026-11-08) ----
# How many run locally follows what this machine has left, not a fixed number (owner decision 2026-12-28).
# From 2026-11-08 it was three, read off one table of merge rates by OTHER agents running at start: 71% (0),
# 74% (1), 68% (2), 57% (3), 65% (4+). On the runs since (2026-11-09 to 12-19) it was 75% (0, n=1,117), 81% (1, 866),
# 79% (2, 602) and 81% (3+, 48), with the same median run time (3 min) at every count and every load below the limit,
# so three protected nothing measured while the closer's repairs, which only run here, waited for a slot.
# `local_capacity` now asks each thing that can run out (LOCAL_CHECKS). LOCAL_AGENT_CAP is a fuse, not a target: it
# stops a runaway when a reading is blind. An agent's test run shows in the load average late, so each agent started
# in the last LOCAL_RAMP_S holds LOCAL_START_LOAD of the limit: over 4,008 starts to 2026-12-28 an agent added 0.7 to
# 1.0 to the load in its first 5 minutes and nothing measurable after, so 2 is twice its average.
# Latched-gate check: each check drains without a start happening: load and memory fall as processes exit, the held
# load ends with the clock, storage cleanup frees disk, GitHub's window resets, a claim is released on exit. Each reads
# only what it blocks on, an unreadable one never blocks, and the reason names every short one and what clears it.
LOCAL_AGENT_CAP = 10
LOCAL_START_LOAD = 2.0
LOCAL_RAMP_S = 300
MEMORY_PRESSURE = {
    1: "normal",
    2: "warning",
    4: "critical",
}  # macOS kern.memorystatus_vm_pressure_level
LOCAL_LOAD_PER_CORE = 2
LOCAL_RUN_LIMIT_S = 2 * 3600
# A host with no local agents says so (owner decision 2026-11-24: the hosted GitHub seat runs the SAME lane
# code). lane-seat.yml sets ORCH_LOCAL_AGENT_CAP=0, so the opener offloads every start to hosted keepalive and
# the closer defers local repairs to a local seat, instead of failing toward a local start that cannot run there
# (on a runner the claims file is absent, which reads as "unknown", which fails toward motion: local).
LOCAL_AGENT_CAP_ENV = "ORCH_LOCAL_AGENT_CAP"


def local_agent_cap() -> tuple[int, str]:
    """(cap, source). Unset or unparseable -> LOCAL_AGENT_CAP (an unreadable setting never closes the gate)."""
    raw = os.environ.get(LOCAL_AGENT_CAP_ENV, "").strip()
    if not raw:
        return LOCAL_AGENT_CAP, ""
    try:
        value = int(raw)
    except ValueError:
        print(
            f"router.local_agent_cap: {LOCAL_AGENT_CAP_ENV}={raw!r} is not an integer; using {LOCAL_AGENT_CAP}",
            file=sys.stderr,
        )
        return LOCAL_AGENT_CAP, ""
    return max(value, 0), f"{LOCAL_AGENT_CAP_ENV}={max(value, 0)}"


def memory_short() -> str | None:
    """macOS's own verdict on memory (free pages alone say little: it compresses and swaps by design)."""
    if sys.platform != "darwin":
        return None
    level = int(
        subprocess.run(
            ["/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout
    )
    if level <= 1:
        return None
    return (
        f"memory pressure {MEMORY_PRESSURE.get(level, level)} (clears when macOS reads it normal)"
    )


def disk_short() -> str | None:
    """Free space under the floor storage_lifecycle keeps for a verification run."""
    import storage_lifecycle  # noqa: PLC0415

    free = storage_lifecycle.available(Path.home())
    floor = storage_lifecycle.STRICT_RELEASE_FLOOR
    if free >= floor:
        return None
    gib = storage_lifecycle.GIB
    return f"disk {free / gib:.0f} GB free, floor {floor / gib:.0f} (clears as storage cleanup frees space)"


def github_short() -> str | None:
    """A GitHub budget the shared token has measured as spent. Reads the ledger only: no call is made."""
    import gh_capacity  # noqa: PLC0415

    try:
        stat = gh_capacity.GH_LEDGER.stat()
    except FileNotFoundError:
        return None
    return _github_short(stat.st_mtime_ns, stat.st_size, int(time.time() // 60))


@functools.lru_cache(maxsize=1)
def _github_short(_mtime: int, _size: int, _minute: int) -> str | None:
    """Read once per ledger write or minute: the ledger is 19 MB and a closer round asks once per target."""
    import gh_capacity  # noqa: PLC0415

    for resource in ("core", "graphql"):
        verdict, meta = gh_capacity.state(resource)
        if verdict == gh_capacity.SHED:
            return f"GitHub {resource} {meta['reason']}"
    return None


LOCAL_CHECKS = (memory_short, disk_short, github_short)


def local_shortages() -> list[str]:
    """What this machine is short of, besides load. A check that cannot be read says so and never blocks."""
    short = []
    for check in LOCAL_CHECKS:
        try:
            found = check()
        except Exception as exc:  # noqa: BLE001 - unknown is not short: fail toward motion
            print(
                f"router.{check.__name__}: unreadable ({type(exc).__name__}); not enforced this call",
                file=sys.stderr,
            )
            continue
        if found:
            short.append(found)
    return short


def local_capacity(
    *,
    running: int | None = None,
    load1: float | None = None,
    cores: int | None = None,
    short: list[str] | None = None,
) -> dict:
    """Can one more local coding agent start without running this machine out of anything?

    Yes while load (with what the newest agents have yet to show), memory, disk and the GitHub budget all have
    room (`short` = what is short besides load), under a high fuse on the count.

    `running` = live local delegate claims (claims.active_claims: an agent's claim is released by its
    wrapper when it exits and a dead holder's claim is reaped). Only runs within the wall-clock
    limit count as drainable. Unknown inputs never close the gate (fail toward motion).
    A campaign trial's lease is not counted: it reserves an issue and starts no agent.
    Returns {ok, running, cap, drainable, load1, held_load, load_limit, short, reason}.

    A host configured with no local agents (ORCH_LOCAL_AGENT_CAP=0, the hosted seat) is closed by
    configuration, not by load: nothing here drains it, so the line says drainable 0 and names the setting
    and who runs local-only work instead (a seat with local agents)."""
    cap, source = local_agent_cap()
    if cap == 0:
        return {
            "ok": False,
            "running": 0,
            "cap": 0,
            "drainable": 0,
            "load1": None,
            "load_limit": None,
            "no_local_agents": True,
            "reason": (
                f"no local agents on this host ({source}): local agents 0/0, drainable 0 here; "
                "a seat with local agents runs local-only work"
            ),
        }
    overdue = []
    starting = 0
    if running is None:
        try:
            active = claims.active_claims(include_meta=True)
            # A campaign trial's lease is renewed every opener round for up to 48 h and runs nothing. Counted as an
            # agent, five of them held 5/3 slots all of 2026-12-28 while 57 repairs waited for an exit that no
            # process could make.
            active = {
                target: meta
                for target, meta in active.items()
                if meta.get("agent") != claims.CAMPAIGN_TRIAL_AGENT
            }
            now = time.time()
            for target, meta in active.items():
                # A claim without a usable time has no known age. Read as 0 (which `age_s` also says when `ts` is
                # missing) it would be "just started", and hold load back, for as long as the claim lived.
                age: float | None = next(
                    (
                        now - at
                        for at in (meta.get("started_ts"), meta.get("ts"))
                        if isinstance(at, (int, float))
                        and not isinstance(at, bool)
                        and math.isfinite(at)
                    ),
                    None,
                )
                if age is None:
                    continue
                if age >= LOCAL_RUN_LIMIT_S:
                    overdue.append((target, int(age)))
                starting += 0 <= age < LOCAL_RAMP_S
            running = len(active)
        except Exception as exc:  # unreadable claims: unknown, not full -- but say the cap is off
            print(
                f"router.local_capacity: claims unreadable ({type(exc).__name__}); "
                "local agent cap not enforced this call",
                file=sys.stderr,
            )
            running = None
            overdue.clear()
            starting = 0
    if load1 is None:
        try:
            load1 = os.getloadavg()[0]
        except OSError:
            load1 = None
    cores = cores or os.cpu_count() or 4
    limit = LOCAL_LOAD_PER_CORE * cores
    full = running is not None and running >= cap
    held = starting * LOCAL_START_LOAD
    hot = load1 is not None and load1 + held >= limit
    short = local_shortages() if short is None else short
    agents = f"local agents {'?' if running is None else running}/{cap}"
    load_txt = f"load {'?' if load1 is None else f'{load1:.1f}'}/{limit}"
    drainable = (running or 0) - len(overdue)
    parts = []
    if full or overdue:
        parts.append(f"{agents} (drainable {drainable}: each releases its slot on exit)")
    if overdue:
        parts.append(
            "at or past the local run limit: "
            + ", ".join(
                f"{target} ({age // 3600}h {age % 3600 // 60}m {age % 60}s)"
                for target, age in sorted(overdue)
            )
        )
    if hot:
        parts.append(
            f"{load_txt} (2 x {cores} cores)"
            + (
                f" with {held:.0f} held for {starting} agent(s) started in the last {LOCAL_RAMP_S // 60} min"
                if held
                else ""
            )
        )
    parts += short
    return {
        "ok": not (full or hot or short),
        "running": running,
        "cap": cap,
        "drainable": drainable,
        "load1": load1,
        "held_load": held,
        "load_limit": limit,
        "short": short,
        "reason": "; ".join(parts) or f"{agents}, {load_txt}",
    }


def agent_names() -> set[str]:
    """Every agent the router can start work with: the route table's agents plus agy.

    One definition, read by the start path below and by anything that must recognise an agent's
    work afterwards (the value-chain monitor's issue-branch rule), so a new agent is recognised
    the day it is routed rather than when someone remembers a second list."""
    return {e["agent"] for spec in _ROUTE_TABLE_TYPED.values() for e in spec["agents"]} | {"agy"}


def choose_mode(
    task_type: str,
    cap: dict,
    *,
    tried=(),
    learned: dict | None = None,
    needs_local: str = "",
    local: dict | None = None,
    size_tasks: int | None = None,
) -> dict:
    """Where the next start runs: {agent, mode: 'local'|'remote'|None, reason, local, route_source}.

    `route_source` is select_agent's own attribution ("route_weights_comparative" when the comparative
    ranking changed the pick), passed through so a caller that starts the work can record it: without it
    opener-core starts could not show whether comparative routing ever chose an agent (2026-11-18).

    Local first while `local_capacity` is ok (the local keepalive loop, local_loop.py, gives it the same
    CI-feedback rounds hosted keepalive has). Offload to hosted keepalive when local capacity is out, the
    machine is loaded, or no agent can run locally. `needs_local` (a reason, e.g. a workflow-file edit a
    hosted token cannot push) keeps the work local and waits for a slot instead. The reason is recorded
    on every start so durability can be compared by mode and by why."""
    tried = set(tried)
    local = local or local_capacity()
    route_agents = agent_names()
    # backup seats (BACKUP_AGENTS; none since 2026-11-11) are never auto-selected, local or hosted
    untried = route_agents - tried - BACKUP_AGENTS
    if not local["ok"] and needs_local:
        return {
            "agent": None,
            "mode": None,
            "reason": f"needs local ({needs_local}) but {local['reason']}; waits for a local slot",
            "local": local,
        }
    if local["ok"]:
        pick = (
            select_agent(task_type, cap, learned=learned, only=untried, size_tasks=size_tasks)
            if untried
            else None
        )
        if pick and pick.get("agent") and pick["agent"] not in tried:
            why = f"needs local ({needs_local})" if needs_local else "local first"
            return {
                "agent": pick["agent"],
                "mode": "local",
                "reason": f"{why}: {local['reason']}",
                "local": local,
                "route_source": pick.get("route_source"),
                "route_decision": route_decision_record(pick),
            }
        if needs_local:
            return {
                "agent": None,
                "mode": None,
                "reason": f"needs local ({needs_local}) but no untried local agent has capacity",
                "local": local,
            }
        local_miss = "no untried local agent has capacity"
    else:
        local_miss = local["reason"]
    remote = select_remote_agent(task_type, cap, learned=learned)
    if not remote or not remote.get("agent") or remote["agent"] in tried:
        others = KEEPALIVE_AGENTS - tried - BACKUP_AGENTS
        remote = (
            select_agent(task_type, cap, learned=learned, only=others, profile_transport="remote")
            if others
            else None
        )
    if remote and remote.get("agent") and remote["agent"] not in tried:
        return {
            "agent": remote["agent"],
            "mode": "remote",
            "reason": f"offload to hosted: {local_miss}",
            "local": local,
            "route_source": remote.get("route_source"),
        }
    return {
        "agent": None,
        "mode": None,
        "reason": f"no capacity: local ({local_miss}); hosted (no untried keepalive agent)",
        "local": local,
    }


def _pressure(cap: dict) -> bool:
    """A scarce coding seat is constrained -> review work yields this tick."""
    return any(_state(cap, a) in ("warn", "shed") for a in SCARCE_AGENTS)


def _lane_cap(cap: dict, max_concurrent: int) -> int:
    """How many concurrent lanes capacity allows: non-shed code agents, capped."""
    code_agents = {
        e["agent"]
        for spec in _ROUTE_TABLE_TYPED.values()
        if spec.get("role") != "review"
        for e in spec["agents"]
    }
    available = sum(1 for a in code_agents if _state(cap, a) not in ("shed", "unknown"))
    if available == 0:
        gem = cap.get("agents", {}).get("gemini", {})
        if (
            isinstance(gem, dict)
            and gem.get("policy") in {"weekly-polled-cap", "window-polled-cap"}
            and (gem.get("auth") or {}).get("authenticated") is not False
        ):
            import agy_fallback

            if agy_fallback.select() or agy_fallback.select(purpose="partner"):
                available = 1
    if available == 0 and any(_pacing_shed_fallback(cap, a) for a in code_agents):
        available = 1
    return max(1, min(max_concurrent, available)) if available else 0


def plan(
    backlog: list[dict],
    cap: dict,
    *,
    max_concurrent: int = MAX_CONCURRENT_DEFAULT,
    dry_run: bool = False,
    learned: dict | None = None,
    capability_records: dict | None = None,
    now: int | None = None,
) -> dict:
    """Build the dispatch plan. backlog item = {target, task_type, lane}. `learned` (optional) =
    {task_type: {agent: rank}} from the feedback store; reorders within capacity tiers when present.
    """
    if not dry_run:
        reaped = claims.reap_stale()
    else:
        reaped = []
    if capability_records is None:
        try:
            capability_records = capabilities.load(create=False)
        except (OSError, ValueError, json.JSONDecodeError):
            capability_records = {}

    code_items = [b for b in backlog if ROUTE_TABLE.get(b["task_type"], {}).get("role") != "review"]
    review_items = [
        b for b in backlog if ROUTE_TABLE.get(b["task_type"], {}).get("role") == "review"
    ]

    cap_lanes = _lane_cap(cap, max_concurrent)
    pressure = _pressure(cap)
    active_claim_map = claims.active_claims()
    in_flight = set(active_claim_map.keys())
    assignments: list[dict] = []
    rejections: list[dict] = []
    claimed_by: dict[str, str] = {
        target: str((meta or {}).get("agent") or "unknown")
        for target, meta in active_claim_map.items()
    }
    capacity_rejections: list[dict] = []
    already_routed: list[dict] = []
    load: dict[str, int] = {}  # per-agent assignments THIS tick (spread)
    notes: list[str] = []
    if reaped:
        notes.append(f"reaped stale claims: {reaped}")

    def _assign(items: list[dict], *, allow_warn: bool) -> None:
        for b in items:
            if len(assignments) >= cap_lanes:
                notes.append(f"lane cap {cap_lanes} reached; deferred remaining work")
                rejections.append(
                    {
                        "target": b.get("target"),
                        "task_type": b.get("task_type"),
                        "reason": "lane_cap_reached",
                        "lane_cap": cap_lanes,
                    }
                )
                continue
            tgt = b["target"]
            holder = active_claim_map.get(tgt)
            if holder is not None:
                holder_agent = str((holder or {}).get("agent") or "unknown")
                claimed_by[tgt] = holder_agent
                row = {
                    "target": tgt,
                    "task_type": b.get("task_type"),
                    "reason": "claimed",
                    "claimed_by": holder_agent,
                }
                rejections.append(row)
                continue
            if tgt in in_flight:
                row = {
                    "target": tgt,
                    "task_type": b.get("task_type"),
                    "reason": "already_routed",
                }
                already_routed.append(row)
                rejections.append(row)
                continue
            profile_seed = execution_profiles.seed_from_text(
                f"{b.get('target')}|{b.get('task_type')}|{execution_profiles.PROFILE_POLICY_VERSION}"
            )
            entry = select_agent(
                b["task_type"],
                cap,
                allow_warn=allow_warn,
                load=load,
                learned=(learned or {}).get(b["task_type"]),
                profile_seed=profile_seed,
                causal_context={
                    "target": b.get("target"),
                    **({"subject_id": b["subject_id"]} if b.get("subject_id") else {}),
                    **({"arm_id": b["arm_id"]} if b.get("arm_id") else {}),
                },
            )
            if not entry:
                notes.append(f"no capacity for {b['task_type']} target {tgt}")
                row = {
                    "target": tgt,
                    "task_type": b.get("task_type"),
                    "reason": "capacity_rejected",
                    "capacity_states": {
                        agent: (meta or {}).get("state", "unknown")
                        for agent, meta in sorted((cap.get("agents") or {}).items())
                    },
                }
                capacity_rejections.append(row)
                rejections.append(row)
                continue
            route_agent = entry["agent"]
            if entry["agent"] == "agy":
                entry = {**entry, "agent": "gemini", "routing_alias": "agy"}
            got = True if dry_run else claims.claim(tgt, entry["agent"])
            if not got:
                race_holder = claims.holder(tgt) or {}
                holder_agent = str(race_holder.get("agent") or "unknown")
                claimed_by[tgt] = holder_agent
                rejections.append(
                    {
                        "target": tgt,
                        "task_type": b.get("task_type"),
                        "reason": "claim_race_lost",
                        "claimed_by": holder_agent,
                    }
                )
                continue
            in_flight.add(tgt)
            load[route_agent] = load.get(route_agent, 0) + 1
            policy = entry.get("capacity_policy") or ""
            capacity_tag = f"{entry['state']}/{policy}" if policy else entry["state"]
            capability_seed = int.from_bytes(
                hashlib.sha256(
                    f"{tgt}|{b['task_type']}|{b.get('lane')}|{capabilities.CAPABILITY_POLICY_VERSION}".encode()
                ).digest()[:8],
                "big",
            )
            capability_decision = capabilities.capability_routing_decision(
                {
                    "target": tgt,
                    "repository": tgt.split("#", 1)[0],
                    "task_type": b["task_type"],
                    "lane": b.get("lane") or "opener",
                },
                capabilities_by_id=capability_records,
                seed=capability_seed,
                now=now,
            )
            assignments.append(
                {
                    "agent": entry["agent"],
                    "mode": entry["mode"],
                    "target": tgt,
                    "task_type": b["task_type"],
                    "lane": b.get("lane"),
                    "route_source": entry.get("route_source"),
                    "pacing_decision": entry.get("pacing_decision"),
                    "capacity_state": entry["state"],
                    "capacity_policy": policy,
                    "reason": f"{b['task_type']}→{entry['agent']}/{entry['mode']} ({capacity_tag})"
                    f"{(' via ' + entry.get('exploration_mode', 'epsilon-greedy') + ' exploration') if entry.get('exploration') else ''}",
                    "exploration": bool(entry.get("exploration")),
                    "exploration_mode": entry.get("exploration_mode") or "",
                    "selected_profile_id": entry.get("selected_profile_id"),
                    "requested_model": entry.get("requested_model"),
                    "reasoning_effort": entry.get("reasoning_effort"),
                    "permission_mode": entry.get("permission_mode"),
                    "transport": entry.get("transport"),
                    "candidate_profile_ids": entry.get("candidate_profile_ids") or [],
                    "profile_policy_version": entry.get("profile_policy_version"),
                    "profile_assignment_probability": entry.get("profile_assignment_probability"),
                    "profile_rng_seed": entry.get("profile_rng_seed"),
                    "profile_decision": entry.get("profile_decision"),
                    "capability_decision": capability_decision,
                    "eligible_capability_ids": capability_decision["eligible_capability_ids"],
                    "capability_rejection_reasons": capability_decision["rejection_reasons"],
                    "selected_capability_id": capability_decision["selected_capability_id"],
                    "selected_capability_version_id": capability_decision[
                        "selected_capability_version_id"
                    ],
                    "capability_policy_version": capability_decision["policy_version"],
                    "capability_rng_seed": capability_decision["seed"],
                    "capability_assignment_probability": capability_decision["propensity"],
                    "capability_fallback": capability_decision["fallback"],
                    # Selection is routing metadata only; exercised pairs are admitted only after
                    # invoke_compiled_target (or infrastructure-specific evidence) in dispatcher.
                    "capability_ids": [],
                    "capability_version_ids": [],
                }
            )

    if cap_lanes == 0:
        notes.append("no non-shed coding capacity; nothing dispatched")
        for item in code_items + (review_items if not pressure else []):
            row = {
                "target": item.get("target"),
                "task_type": item.get("task_type"),
                "reason": "capacity_rejected",
                "capacity_states": {
                    agent: (meta or {}).get("state", "unknown")
                    for agent, meta in sorted((cap.get("agents") or {}).items())
                },
            }
            capacity_rejections.append(row)
            rejections.append(row)
    else:
        _assign(code_items, allow_warn=True)  # coding first
        if pressure:
            notes.append("scarce seat under pressure → review tasks dropped this tick")
        else:
            _assign(review_items, allow_warn=False)  # review only on idle capacity

    actionable = len(code_items) + (0 if pressure else len(review_items))
    backoff_ticks = 1 if actionable == 0 else 0  # empty backlog → idle backoff hint

    return {
        "generated_at": int(time.time()),
        "dry_run": dry_run,
        "assignments": assignments,
        "lane_cap": cap_lanes,
        "pressure": pressure,
        "backoff_ticks": backoff_ticks,
        "shed": [a for a in cap.get("agents", {}) if _state(cap, a) == "shed"],
        "notes": notes,
        "selected_count": len(backlog),
        "assigned_count": len(assignments),
        "dispatched_count": 0,
        "rejections": rejections,
        "claimed_by": claimed_by,
        "capacity_rejections": capacity_rejections,
        "already_routed": already_routed,
    }


def _overlay_live_holds(cap: dict) -> dict:
    """Agents held by a live shed marker are unavailable regardless of capacity.json age."""
    try:
        import capacity as capacity_mod  # noqa: PLC0415
    except Exception:
        return cap
    agents = cap.get("agents")
    if not isinstance(agents, dict) or not agents:
        return cap
    overlaid = False
    new_agents: dict = {}
    for name, row in agents.items():
        if not isinstance(row, dict):
            new_agents[name] = row
            continue
        if capacity_mod._shed(name):
            if row.get("state") != "shed":
                new_agents[name] = {**row, "state": "shed"}
                overlaid = True
            else:
                new_agents[name] = row
        else:
            new_agents[name] = row
    if not overlaid:
        return cap
    return {**cap, "agents": new_agents}


def load_capacity() -> dict:
    try:
        cap = json.loads(CAPACITY_JSON.read_text())
    except Exception:
        cap = {"agents": {}}
    return _overlay_live_holds(cap)


def load_backlog() -> list[dict]:
    """Backlog is produced by the gh-backed discovery step (decoupled from planning).

    TODO(discovery): wire the opener/closer discovery to write backlog.json:
      [{target, task_type, lane}]. Until then this reads the file if present, else [].
    """
    try:
        data = json.loads(BACKLOG_JSON.read_text())
        # THE BARE-LIST FORM IS THE ONE THE DOCSTRING PROMISES, and it was the one that could
        # never work: `.get` on a list raises AttributeError, the broad `except` below swallows
        # it, and the function returns [] -- "no work" -- for a perfectly valid backlog. Latent
        # today (the live file is the {"items": [...]} dict form), which is exactly why it is
        # worth closing now: the day discovery starts writing the documented shape, the symptom
        # is SILENCE, and an empty backlog reads as nothing to do rather than as a parse failure.
        # The dict branch is unchanged, fallback included.
        if isinstance(data, list):
            return data
        return data.get("items", data) if isinstance(data, dict) else []
    except Exception:
        return []


def backlog_generated_at() -> int | None:
    """When `backlog.json` was written, from its own `generated_at` (epoch seconds), or None.

    None means "cannot tell" (file absent, unreadable, a bare-list payload that carries no stamp, a
    non-numeric or non-positive value) and is never read as a measured age of zero."""
    try:
        data = json.loads(BACKLOG_JSON.read_text())
    except Exception:
        return None
    stamp = data.get("generated_at") if isinstance(data, dict) else None
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)) or stamp <= 0:
        return None
    return int(stamp)


# ---------------------------------------------------------------------------
def _selftest_gemini_policy() -> None:
    from unittest.mock import patch

    entry: RouteEntry = {"agent": "gemini", "mode": "full", "late": False}
    with (
        patch.dict(os.environ, {"ORCH_GEMINI_MAX_TIER": "mid"}),
        patch.object(
            adapters,
            "advertised_models",
            return_value=list(adapters.MODEL_TIERS["gemini"].values()),
        ),
    ):
        assert {p["requested_model"] for p in _automatic_profiles(entry, transport="local")} == {
            "gemini-4-hydrogen-high"
        }, "automatic profiles must obey the effective ceiling"
    with patch.object(adapters, "model_health", return_value={"resolvable": False, "model": None}):
        assert not _automatic_profiles(entry, transport="local"), "unresolved models must refuse"


def _selftest() -> None:
    import copy
    import tempfile

    _selftest_gemini_policy()
    execution_profiles._selftest()

    tmp = tempfile.mkdtemp(prefix="router-selftest-")
    old_state_dir = os.environ.get("ORCH_STATE_DIR")
    os.environ["HANDOFF_DIR"] = tmp
    os.environ["ORCH_STATE_DIR"] = tmp
    _COMPARATIVE_EXPORT_CACHE.clear()
    old_exploration_rate = os.environ.get("ORCH_EXPLORATION_RATE")
    old_exploration_mode = os.environ.get("ORCH_EXPLORATION_MODE")
    os.environ["ORCH_EXPLORATION_RATE"] = "0"
    os.environ["ORCH_EXPLORATION_MODE"] = EXPLORATION_MODE_DEFAULT
    # point claims at the same temp dir
    claims._handoff_dir = lambda: Path(tmp)  # type: ignore
    try:

        def cap(states: dict) -> dict:
            return {"agents": {a: {"state": s} for a, s in states.items()}}

        all_ok = cap(
            {
                "cursor": "ok",
                "vibe": "ok",
                "codex": "ok",
                "claude": "ok",
                "gemini": "ok",
            }
        )
        bk = [
            {"target": "r/Repo#1", "task_type": "mechanical", "lane": "closer"},
            {"target": "r/Repo#2", "task_type": "implement", "lane": "opener"},
            {"target": "r/Repo#3", "task_type": "review", "lane": "closer"},
        ]
        p = plan(bk, all_ok, dry_run=True)
        by_t = {a["target"]: a for a in p["assignments"]}
        assert by_t["r/Repo#1"]["agent"] == "cursor", by_t[
            "r/Repo#1"
        ]  # mechanical → composer leads (cheap lane)
        assert by_t["r/Repo#1"]["mode"] == "composer"
        assert by_t["r/Repo#2"]["agent"] == "claude", by_t[
            "r/Repo#2"
        ]  # implement → claude leads (hand-set prior)
        assert by_t["r/Repo#3"]["task_type"] == "review"  # review runs (no pressure)

        # Selection is routing metadata only: exercised lists stay empty until
        # dispatcher invoke_compiled_target (or infrastructure evidence) admits them.
        selected_cap = capabilities._blank_capability("selftest-selected")
        selected_cap.update(
            {
                "status": "active",
                "matcher": {"field": "task_type", "value": "implement"},
                "capability_version_id": "version:selftest-selected",
                "artifact_hash": "hash:selftest-selected",
                "lifecycle_policy_hash": "policy:selftest-selected",
                "routing_prior": {"posterior": 0.9},
            }
        )
        sel = plan(
            [{"target": "owner/repo#23", "task_type": "implement", "lane": "opener"}],
            all_ok,
            dry_run=True,
            capability_records={"selftest-selected": selected_cap},
        )
        sel_a = sel["assignments"][0]
        assert sel_a["selected_capability_id"] == "selftest-selected", sel_a
        # Break demo: restoring [selected_capability_id] into capability_ids here
        # must fail this assertion (selection must not earn consumption credit).
        assert sel_a["capability_ids"] == [] and sel_a["capability_version_ids"] == [], sel_a

        # injected clock: a row expiring exactly at `now` is rejected as
        # expired with the baseline fallback, and planning must not mutate
        # the caller's capability records (no sweep on the read path).
        clock_now = 1_700_000_000
        expiring = capabilities._blank_capability("expiring")
        expiring.update(
            {
                "status": "active",
                "matcher": {"repository": "owner/repo", "task_types": ["implement"]},
                "expiry": clock_now,
                "capability_version_id": "capability-version:expiring",
                "artifact_hash": "sha256:artifact",
                "lifecycle_policy_hash": "sha256:policy",
            }
        )
        expired_records = {"expiring": expiring}
        expired_before = copy.deepcopy(expired_records)
        expired_plan = plan(
            [{"target": "owner/repo#99", "task_type": "implement", "lane": "opener"}],
            all_ok,
            dry_run=True,
            capability_records=expired_records,
            now=clock_now,
        )
        expired_assignment = expired_plan["assignments"][0]
        assert expired_assignment["selected_capability_id"] is None, expired_assignment
        assert expired_assignment["capability_fallback"] == "baseline", expired_assignment
        assert expired_assignment["capability_rejection_reasons"]["expiring"] == [
            "expired"
        ], expired_assignment
        assert expired_records == expired_before, "plan must leave capability records unchanged"
        live = copy.deepcopy(expiring)
        live["expiry"] = clock_now + 1
        live_plan = plan(
            [{"target": "owner/repo#99", "task_type": "implement", "lane": "opener"}],
            all_ok,
            dry_run=True,
            capability_records={"expiring": live},
            now=clock_now,
        )
        assert live_plan["assignments"][0]["selected_capability_id"] == "expiring", live_plan[
            "assignments"
        ]

        # learned-weights wiring: a learned rank reorders WITHIN the capacity tier (feedback loop closing)
        assert (
            select_agent("implement", all_ok, learned={"cursor": 0, "claude": 1})["agent"]
            == "cursor"
        ), "learned weights should reorder cursor ahead of claude"
        assert (
            select_agent("implement", all_ok)["agent"] == "claude"
        ), "no learned data => hand-set prior unchanged"
        assert (
            select_agent("testgen", all_ok)["agent"] == "codex"
        ), "testgen lane should not default to claude"
        assert (
            select_agent("epic", all_ok)["agent"] == "gemini"
        ), "epic lane should default to Gemini/AGY, not Claude"
        assert (
            select_agent("cross_repo", all_ok)["agent"] == "gemini"
        ), "cross_repo lane should default to Gemini/AGY"
        assert (
            select_agent("runtime_ac", all_ok)["agent"] == "gemini"
        ), "runtime_ac lane should default to Gemini/AGY"
        assert (
            select_agent("codemod", all_ok)["agent"] == "cursor"
        ), "codemod lane should default to composer"
        assert (
            select_agent("codemod", all_ok)["mode"] == "composer"
        ), "codemod lane should use cursor composer"
        learned_meta = {
            "claude": {"rank": 0, "n_obs": 9},
            "codex": {"rank": 1, "n_obs": 0},
            "gemini": {"rank": 2, "n_obs": 4},
            "cursor": {"rank": 3, "n_obs": 2},
            "vibe": {"rank": 4, "n_obs": 1},
            "muse": {"rank": 5, "n_obs": 0},
        }
        explore = select_agent(
            "implement", all_ok, learned=learned_meta, exploration_rate=1.0, rng=random.Random(7)
        )
        assert explore["exploration"] is True, explore
        assert explore["exploration_mode"] == "epsilon-greedy", explore
        assert explore["agent"] == "codex", explore
        assert (
            explore["agent"] != "muse"
        ), "exploration must not jump to a late/paygo tier while non-late is available"
        epsilon_explore = select_agent(
            "implement",
            all_ok,
            learned=learned_meta,
            exploration_rate=1.0,
            exploration_mode="epsilon-greedy",
            rng=random.Random(7),
        )
        assert (
            epsilon_explore["agent"] == "codex" and epsilon_explore["exploration"] is True
        ), epsilon_explore
        assert epsilon_explore["exploration_mode"] == "epsilon-greedy", epsilon_explore
        assert _exploration_mode("thompson") == "thompson-hybrid"
        assert _exploration_mode("invalid") == "epsilon-greedy"
        # balanced (owner decision 2026-12-08): each draw takes the arm further behind in recorded
        # runs, and records THAT arm, never "balanced".
        assert _exploration_mode("balanced") == EXPLORATION_MODE_BALANCED
        import exploration_review as _er

        def _two_epsilon_runs(window_days: int = 120, *, since_ts: int | None = None) -> dict:
            return {"mode_counts": [{"mode": "epsilon-greedy", "runs": 2}]}

        _real_evidence = _er._recorded_exploration_evidence
        try:
            setattr(_er, "_recorded_exploration_evidence", _two_epsilon_runs)
            bal = select_agent(
                "implement",
                all_ok,
                learned=learned_meta,
                exploration_rate=1.0,
                exploration_mode="balanced",
                rng=random.Random(7),
                simulate=True,
            )
            assert bal["exploration"] is True, bal
            assert bal["exploration_mode"] == "thompson-hybrid", bal
            bal_record = route_decision_record(bal)
            assert bal_record and bal_record["exploration_mode"] == "thompson-hybrid", bal
        finally:
            setattr(_er, "_recorded_exploration_evidence", _real_evidence)
        assert (
            _learned_posterior_score(
                {"edge": {"posterior": 1.0, "score": 1.0, "n_obs": 2}}, "edge", 0.5
            )[0]
            == 0.999
        )
        edge_row: ScoredRow = (
            (0, 0, 0, 0, 0),
            {"agent": "edge"},
            "ok",
            0,
        )
        edge_sample = _thompson_sample(
            edge_row,
            {"edge": {"posterior": 1.0, "score": 1.0, "n_obs": 2}},
            random.Random(0),
            total_candidates=1,
        )
        assert edge_sample >= 0.0, edge_sample
        thompson_learned = {
            "claude": {"rank": 0, "n_obs": 20, "posterior": 0.80, "score": 0.80},
            "codex": {"rank": 1, "n_obs": 1, "posterior": 0.78, "score": 0.78},
            "gemini": {"rank": 2, "n_obs": 1, "posterior": 0.40, "score": 0.40},
            "cursor": {"rank": 3, "n_obs": 1, "posterior": 0.35, "score": 0.35},
            "vibe": {"rank": 4, "n_obs": 1, "posterior": 0.30, "score": 0.30},
            "muse": {"rank": 5, "n_obs": 0, "posterior": 0.95, "score": 0.95},
        }
        th = select_agent(
            "implement",
            all_ok,
            learned=thompson_learned,
            exploration_rate=1.0,
            exploration_mode="thompson-hybrid",
            rng=random.Random(11),
        )
        assert th["exploration"] is True and th["exploration_mode"] == "thompson-hybrid", th
        assert th["agent"] in {"codex", "gemini", "cursor", "vibe"}, th
        assert (
            th["agent"] != "muse"
        ), "Thompson hybrid must stay in the winner's non-late policy tier"

        # gate #2: select_remote_agent restricts to keepalive lanes AND reserves claude (weekly-cap scarce)
        all_keep = cap({"cursor": "ok", "codex": "ok", "claude": "ok", "gemini": "ok"})
        assert (
            select_remote_agent("testgen", all_keep)["agent"] == "codex"
        ), "remote testgen uses non-reserve lane"
        assert (
            select_remote_agent("epic", all_keep)["agent"] == "gemini"
        ), "remote epic uses Gemini/AGY, not Claude"
        assert (
            select_remote_agent("cross_repo", all_keep)["agent"] == "gemini"
        ), "remote cross_repo uses Gemini/AGY"
        assert (
            select_remote_agent("runtime_ac", all_keep)["agent"] == "gemini"
        ), "remote runtime_ac uses Gemini/AGY"
        assert (
            select_remote_agent("codemod", all_keep)["agent"] == "cursor"
        ), "remote codemod uses cheap cursor, not Claude"
        rr = select_remote_agent("implement", all_keep)
        assert rr["agent"] in (KEEPALIVE_AGENTS - RESERVE_AGENTS), rr  # routine: NOT claude
        assert rr["agent"] == "codex", rr  # codex leads the non-reserve implement pool
        assert (
            select_remote_agent("implement", all_keep, high_leverage=True)["agent"] == "claude"
        ), "high-leverage allows claude"
        claude_only = cap({"claude": "ok", "cursor": "shed", "codex": "shed", "gemini": "shed"})
        assert (
            select_remote_agent("implement", claude_only)["agent"] == "claude"
        ), "last-resort: claude when nothing cheaper"
        vibe_only = cap(
            {"vibe": "ok", "cursor": "shed", "codex": "shed", "claude": "shed", "gemini": "shed"}
        )
        assert (
            select_remote_agent("implement", vibe_only) is None
        ), "vibe is local-only, not keepalive-runnable"
        assert (
            select_remote_agent("implement", all_keep, learned={"gemini": 0})["agent"] == "gemini"
        ), "learned weights reorder within the non-reserve pool"

        # sequencing: claude shed → implement falls to codex
        p2 = plan(
            [bk[1]],
            cap({"claude": "shed", "codex": "ok", "cursor": "ok", "vibe": "ok"}),
            dry_run=True,
        )
        assert p2["assignments"][0]["agent"] == "codex", p2["assignments"]
        profile_assignment = p2["assignments"][0]
        assert profile_assignment["selected_profile_id"] in execution_profiles.PROFILE_REGISTRY
        replayed = replay_profile_choice(profile_assignment)
        assert (
            replayed
            and replayed["selected_profile_id"] == profile_assignment["selected_profile_id"]
        )
        assert replayed["rng_seed"] == profile_assignment["profile_rng_seed"]
        assert replayed["policy_version"] == profile_assignment["profile_policy_version"]

        # mechanical with composer+vibe shed → codex (mid)
        p3 = plan(
            [bk[0]],
            cap({"cursor": "shed", "vibe": "shed", "codex": "ok"}),
            dry_run=True,
        )
        assert (
            p3["assignments"][0]["agent"] == "codex" and p3["assignments"][0]["mode"] == "mid"
        ), p3["assignments"]

        # everything shed for mechanical -> nothing auto-fills (no late or backup seat remains there)
        cap_all_shed = cap({"cursor": "shed", "vibe": "shed", "codex": "shed", "claude": "shed"})
        p3b = plan([bk[0]], cap_all_shed, dry_run=True)
        assert not p3b["assignments"], p3b["assignments"]

        # priority: scarce seat (codex) warn → review dropped, code still runs
        p4 = plan(
            bk,
            cap({"cursor": "ok", "vibe": "ok", "codex": "warn", "claude": "ok"}),
            dry_run=True,
        )
        assert p4["pressure"] is True
        assert all(a["task_type"] != "review" for a in p4["assignments"]), p4["assignments"]
        assert any(a["task_type"] == "mechanical" for a in p4["assignments"])

        # review never pushes a NON-scarce agent into warn: composer(cursor)=warn is skipped
        # (allow_warn=False); vibe shed; codex/claude idle (no pressure) → review falls to codex.
        # (codex=warn here would instead trigger the pressure rule and drop review — covered by p4.)
        p4b = plan(
            [bk[2]],
            cap({"cursor": "warn", "vibe": "shed", "codex": "ok", "claude": "ok"}),
            dry_run=True,
        )
        assert p4b["assignments"] and p4b["assignments"][0]["agent"] == "codex", p4b["assignments"]

        # load-spread: 4 implement tasks must FAN OUT across ranked agents, not dogpile
        # claude (the integration-test bug). With all ok: claude, codex, gemini, cursor/vibe.
        four_impl = [
            {"target": f"i/Repo#{i}", "task_type": "implement", "lane": "opener"} for i in range(4)
        ]
        ps = plan(four_impl, all_ok, dry_run=True)
        agents_used = [a["agent"] for a in ps["assignments"]]
        assert (
            len(set(agents_used)) == 4
        ), f"4 implement tasks must spread to 4 agents, got {agents_used}"
        assert (
            agents_used[0] == "claude"
        ), agents_used  # highest-priority task still gets the best agent (hand-set prior)
        # cap also prevents dogpiling: 2 implement tasks but only claude up -> lane_cap=1, so
        # ONE runs this tick (claude), the other waits — no two concurrent claude rounds.
        ps2 = plan(
            four_impl[:2],
            cap({"claude": "ok", "codex": "shed", "cursor": "shed", "vibe": "shed"}),
            dry_run=True,
        )
        assert [a["agent"] for a in ps2["assignments"]] == ["claude"] and ps2["lane_cap"] == 1, ps2[
            "assignments"
        ]

        # concurrency: real claims prevent double-assigning an in-flight target
        claims.claim("r/Repo#1", "someone")
        p5 = plan(bk, all_ok, dry_run=False)
        assert all(
            a["target"] != "r/Repo#1" for a in p5["assignments"]
        ), "claimed target must be skipped"
        assert any(a["target"] == "r/Repo#2" for a in p5["assignments"])
        assert p5["claimed_by"]["r/Repo#1"] == "someone", p5
        assert any(
            row["target"] == "r/Repo#1" and row["reason"] == "claimed" for row in p5["rejections"]
        ), p5

        duplicate_item = {
            "target": "r/Repo#duplicate",
            "task_type": "implement",
            "lane": "opener",
        }
        duplicate = plan([duplicate_item, dict(duplicate_item)], all_ok, dry_run=True)
        assert duplicate["assigned_count"] == 1, duplicate
        assert duplicate["already_routed"] == [
            {
                "target": "r/Repo#duplicate",
                "task_type": "implement",
                "reason": "already_routed",
            }
        ], duplicate

        # lane cap bounds concurrency
        many = [
            {"target": f"r/Repo#{i}", "task_type": "mechanical", "lane": "closer"}
            for i in range(20)
        ]
        claims.reap_stale()
        for t in list(claims.active_claims()):
            claims.release(t)
        p6 = plan(many, all_ok, max_concurrent=3, dry_run=False)
        assert (
            len(p6["assignments"]) == 3
        ), f"lane cap should bound to 3, got {len(p6['assignments'])}"

        # gemini (Antigravity) is routable when ok; existing tests leave it unset (=>unknown=>skipped),
        # so it only participates when capacity explicitly says ok — here it's the only one available.
        gem = cap(
            {
                "cursor": "shed",
                "vibe": "shed",
                "codex": "shed",
                "claude": "shed",
                "gemini": "ok",
            }
        )
        pg = plan(
            [{"target": "g/r#1", "task_type": "implement", "lane": "opener"}], gem, dry_run=True
        )
        assert pg["assignments"] and pg["assignments"][0]["agent"] == "gemini", pg["assignments"]

        # Gemini Policy routing tests
        # 1. Promotion during drain: gemini is chosen ahead of claude/codex
        cap_drain = {
            "agents": {
                "claude": {"state": "ok"},
                "codex": {"state": "ok"},
                "gemini": {"state": "ok", "policy": "drain"},
                "cursor": {"state": "ok"},
                "vibe": {"state": "ok"},
            }
        }
        pg_prom = plan(
            [{"target": "g/r#1", "task_type": "implement", "lane": "opener"}],
            cap_drain,
            dry_run=True,
        )
        assert pg_prom["assignments"] and pg_prom["assignments"][0]["agent"] == "gemini", pg_prom[
            "assignments"
        ]
        assert pg_prom["assignments"][0]["capacity_policy"] == "drain", pg_prom["assignments"][0]
        assert (
            select_agent("testgen", cap_drain)["agent"] != "gemini"
        ), "testgen must not route to gemini even when draining AGY"
        assert (
            select_agent("review", cap_drain)["agent"] == "gemini"
        ), "drain should spend AGY on reasoning review"

        # 2. Demotion during reserve: gemini is deferred behind non-late agents
        cap_reserve = {
            "agents": {
                "claude": {"state": "shed"},
                "codex": {"state": "shed"},
                "gemini": {"state": "ok", "policy": "reserve"},
                "cursor": {"state": "ok"},
                "vibe": {"state": "ok"},
            }
        }
        pg_dem = plan(
            [{"target": "g/r#1", "task_type": "implement", "lane": "opener"}],
            cap_reserve,
            dry_run=True,
        )
        assert pg_dem["assignments"] and pg_dem["assignments"][0]["agent"] in (
            "cursor",
            "vibe",
        ), pg_dem["assignments"]

        # 3. Reserve remains a fallback before paygo/late capacity for good-fit work.
        cap_reserve_late = {
            "agents": {
                "claude": {"state": "shed"},
                "codex": {"state": "shed"},
                "gemini": {"state": "ok", "policy": "reserve"},
                "cursor": {"state": "ok"},
                "vibe": {"state": "shed"},
            }
        }
        pick_last = select_agent("implement", cap_reserve_late, load={"cursor": 1})
        assert (
            pick_last["agent"] == "gemini" and pick_last["capacity_policy"] == "reserve"
        ), pick_last

        # empty backlog → backoff hint, no assignments
        p7 = plan([], all_ok, dry_run=True)
        assert p7["assignments"] == [] and p7["backoff_ticks"] == 1, p7

        # all shed → nothing dispatched
        p8 = plan(
            bk,
            cap(
                {
                    "cursor": "shed",
                    "vibe": "shed",
                    "codex": "shed",
                    "claude": "shed",
                }
            ),
            dry_run=True,
        )
        assert p8["assignments"] == [] and p8["lane_cap"] == 0, p8
        assert p8["selected_count"] == len(bk) and p8["assigned_count"] == 0, p8

        # 16(e) continuous drain urgency: unused expiring quota near refresh reads as cheaper;
        # fresh windows and field-less (flat) seats contribute 0 — ranking unchanged for them.
        urgent = {
            "agents": {
                "gemini": {
                    "state": "ok",
                    "soft_units_5h": 8.0,
                    "estimated_units_5h": 0.0,
                    "minutes_to_window_refresh": 30,
                }
            }
        }
        fresh = {
            "agents": {
                "gemini": {
                    "state": "ok",
                    "soft_units_5h": 8.0,
                    "estimated_units_5h": 0.0,
                    "minutes_to_window_refresh": 290,
                }
            }
        }
        spent = {
            "agents": {
                "gemini": {
                    "state": "ok",
                    "soft_units_5h": 8.0,
                    "estimated_units_5h": 8.0,
                    "minutes_to_window_refresh": 30,
                }
            }
        }
        assert _drain_urgency("gemini", urgent) < _drain_urgency("gemini", fresh) <= 0, (
            _drain_urgency("gemini", urgent),
            _drain_urgency("gemini", fresh),
        )
        assert _drain_urgency("gemini", spent) == 0.0
        assert _drain_urgency("cursor", urgent) == 0.0, "field-less seats unaffected"

        # ---- BACKLOG PAYLOAD SHAPES. The bare list is the shape load_backlog's own docstring
        # promises ("[{target, task_type, lane}]"), and it returned [] for its whole life: `.get`
        # on a list raises AttributeError and the broad `except` turns that into "no work". This
        # asserts the DISTINCTION that matters -- a populated backlog must never read as empty --
        # because an empty list is also what a genuine parse failure returns, so only a non-empty
        # payload can tell the two apart. Written by breaking it: restoring the old one-liner
        # fails the first assertion below.
        backlog_path = Path(tmp) / "backlog.json"
        old_backlog = BACKLOG_JSON
        try:
            globals()["BACKLOG_JSON"] = backlog_path
            listed = [{"target": "o/r#1", "task_type": "implement", "lane": "opener"}]
            backlog_path.write_text(json.dumps(listed))
            assert load_backlog() == listed, ("bare list payload must survive", load_backlog())

            backlog_path.write_text(json.dumps({"items": listed}))
            assert load_backlog() == listed, "dict-with-items is unchanged"

            wrapped = {"generated_at": 1, "scope": "x"}
            backlog_path.write_text(json.dumps(wrapped))
            assert load_backlog() == wrapped, "dict without items keeps its existing fallback"

            backlog_path.write_text("{not json")
            assert load_backlog() == [], "unparseable payload still degrades to empty"
        finally:
            globals()["BACKLOG_JSON"] = old_backlog

        # muse (#612; un-backed 2026-11-11): a routine LATE seat. With the non-late implement lanes up
        # it is not chosen; with them all shed it fills the implement slot. No backup seats remain.
        all_ok_muse = cap(
            {**{a: "ok" for a in ("cursor", "vibe", "codex", "claude", "gemini")}, "muse": "ok"}
        )
        for _tt in ("implement", "review"):
            _pick = select_agent(_tt, all_ok_muse)
            assert _pick is not None and _pick["agent"] != "muse", (_tt, _pick)
        only_muse_up = cap(
            {**{a: "shed" for a in ("cursor", "vibe", "codex", "claude", "gemini")}, "muse": "ok"}
        )
        _late = select_agent("implement", only_muse_up)
        assert _late and _late["agent"] == "muse", _late
        assert not BACKUP_AGENTS

        print(
            "router.py selftest: OK (route-table prior, capacity sequencing, code>review "
            "priority, ε/Thompson-hybrid exploration, only-if-idle review, claims-gated concurrency, "
            "lane cap, idle backoff)"
        )
    finally:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)
        os.environ.pop("HANDOFF_DIR", None)
        _COMPARATIVE_EXPORT_CACHE.clear()
        if old_state_dir is None:
            os.environ.pop("ORCH_STATE_DIR", None)
        else:
            os.environ["ORCH_STATE_DIR"] = old_state_dir
        if old_exploration_rate is None:
            os.environ.pop("ORCH_EXPLORATION_RATE", None)
        else:
            os.environ["ORCH_EXPLORATION_RATE"] = old_exploration_rate
        if old_exploration_mode is None:
            os.environ.pop("ORCH_EXPLORATION_MODE", None)
        else:
            os.environ["ORCH_EXPLORATION_MODE"] = old_exploration_mode


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="router.py",
        description=(
            "Plan agent dispatch from capacity, backlog, claims, and learned route weights."
        ),
    )
    parser.add_argument(
        "--selftest",
        action="store_true",
        help="Run the offline self-test suite and exit.",
    )
    parser.add_argument(
        "--recommend-receiver",
        metavar="TASK_TYPE",
        help="Print JSON receiver recommendation for TASK_TYPE and exit.",
    )
    parser.add_argument(
        "--allowed",
        metavar="AGENTS",
        help="Comma-separated agent allowlist for --recommend-receiver.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the dispatch plan without claiming targets or writing routing-decision.json.",
    )
    return parser


def main(argv: list[str]) -> int:
    args = _build_parser().parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    if args.recommend_receiver is not None:
        task_type = args.recommend_receiver
        allowed: tuple[str, ...] = RECEIVER_DEFAULT_ORDER
        if args.allowed is not None:
            allowed = tuple(a.strip() for a in args.allowed.split(",") if a.strip())
        print(json.dumps(recommend_receiver(task_type, allowed=allowed), indent=2))
        return 0
    dry = args.dry_run
    cap = load_capacity()
    backlog = load_backlog()
    try:
        mx = int(os.environ.get("ORCH_MAX_CONCURRENT", "") or MAX_CONCURRENT_DEFAULT)
    except ValueError:
        mx = MAX_CONCURRENT_DEFAULT
    decision = plan(
        backlog, cap, max_concurrent=mx, dry_run=dry, learned=learned_ranks()
    )  # learning reorders within tiers; ORCH_MAX_CONCURRENT=1 throttles the first supervised tick
    if dry:
        print(json.dumps(decision, indent=2))
    else:
        HANDOFF.mkdir(parents=True, exist_ok=True)
        DECISION_JSON.write_text(json.dumps(decision, indent=2) + "\n")
        print(json.dumps(decision, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
