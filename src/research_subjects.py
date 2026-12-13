#!/usr/bin/env python3
"""Durable subject identity and acquisition controls for Orchestrator research.

The tables live in feedback._conn()'s SQLite database so subject selection is
joined to the existing Brain without inventing identities for legacy runs. This
module owns the additive schema while feedback.py is integrated independently.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from typing import Any, TypeVar

import feedback

DEFAULT_COOLDOWN_HOURS = int(os.environ.get("ORCH_RESEARCH_SUBJECT_COOLDOWN_HOURS", "168"))
DEFAULT_UNEVALUATED_CAP = int(os.environ.get("ORCH_RESEARCH_UNEVALUATED_CAP", "25"))
DEFAULT_PER_SUBJECT_CAP = int(os.environ.get("ORCH_RESEARCH_PER_SUBJECT_CAP", "1"))
# THE EVALUATION WINDOW, DEFINED ONCE AND CONSUMED TWICE. `exp_abcd.followup` defaults its
# `max_age_days` to this value, and `unevaluated_experiment_ids` bounds its count by it, so the
# window the cap MEASURES and the window the drain can REACH are the same number by construction.
#
# They were not, and that deadlocked the whole research arm for five weeks. The cap counted every
# experiment lacking an `evaluations` row over ALL TIME (a raw Brain query), while `followup` could
# only ever pick up experiments younger than 14 days that still had their on-disk artifacts. So an
# experiment that aged out, or whose directory was reclaimed, counted against the cap FOREVER with
# no path to leave it. Measured 2026-08-21: 128 unevaluated against a cap of 25, **0 of them within
# 30 days** (range 50.9–67.5 days old) and **0 with an on-disk directory**, so the drain was 0 and
# the block was permanent. The research arm therefore planned nothing from ~2026-07-15 onward —
# which is exactly when objective anchors stopped (last anchor 2026-07-15 21:44) and why
# `human_calibration` has taken no new row since.
#
# Seventh instance of this project's signature bug: a gate whose clear path is blocked by the very
# thing it measures. The fix is NOT to weaken the cap — a genuinely pending experiment still counts,
# and that is what the cap is for.
EVALUABLE_WINDOW_DAYS = int(os.environ.get("ORCH_RESEARCH_EVALUABLE_WINDOW_DAYS", "14"))
OPEN_LIFECYCLES = {"planned", "active", "evaluable"}
LIFECYCLES = OPEN_LIFECYCLES | {"evaluated", "failed", "skipped"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS research_subjects (
  subject_id TEXT PRIMARY KEY,
  subject_family_id TEXT NOT NULL,
  canonical_target TEXT NOT NULL,
  task_type TEXT NOT NULL,
  spec_hash TEXT NOT NULL,
  base_sha TEXT,
  arm_set_hash TEXT NOT NULL,
  arms_json TEXT NOT NULL,
  profiles_json TEXT,
  lifecycle TEXT NOT NULL,
  exp_id TEXT,
  created_ts INTEGER NOT NULL,
  updated_ts INTEGER NOT NULL,
  cooldown_until INTEGER,
  evaluable_ts INTEGER,
  evaluated_ts INTEGER,
  last_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_research_subjects_family_lifecycle
  ON research_subjects(subject_family_id, lifecycle, cooldown_until);
CREATE INDEX IF NOT EXISTS idx_research_subjects_target
  ON research_subjects(canonical_target, task_type);
CREATE TABLE IF NOT EXISTS research_subject_experiments (
  exp_id TEXT PRIMARY KEY,
  subject_id TEXT NOT NULL,
  subject_family_id TEXT NOT NULL,
  lifecycle TEXT NOT NULL,
  created_ts INTEGER NOT NULL,
  updated_ts INTEGER NOT NULL,
  cooldown_until INTEGER,
  last_reason TEXT
);
CREATE INDEX IF NOT EXISTS idx_research_subject_experiments_subject
  ON research_subject_experiments(subject_id, lifecycle, cooldown_until);
CREATE INDEX IF NOT EXISTS idx_research_subject_experiments_family
  ON research_subject_experiments(subject_family_id, lifecycle);
CREATE TABLE IF NOT EXISTS research_subject_events (
  event_id TEXT PRIMARY KEY,
  ts INTEGER NOT NULL,
  subject_id TEXT,
  subject_family_id TEXT,
  canonical_target TEXT,
  task_type TEXT,
  decision TEXT NOT NULL,
  reason TEXT,
  exp_id TEXT,
  metadata_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_research_subject_events_decision_ts
  ON research_subject_events(decision, ts);
"""


def ensure_schema(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:
        # `executescript` COMMITs first, which would persist a caller's unfinished work. The schema
        # is idempotent DDL with no semicolon inside a statement, so run it statement by statement
        # inside the caller's transaction instead.
        for statement in SCHEMA.split(";"):
            if statement.strip():
                conn.execute(statement)
        return
    conn.executescript(SCHEMA)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def canonical_target(target: str) -> str:
    text = str(target or "").strip()
    if "#" not in text:
        return text.lower()
    repo, number = text.rsplit("#", 1)
    return f"{repo.strip().lower()}#{number.strip()}"


def normalize_spec(spec: str | None) -> str:
    lines = []
    for line in str(spec or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        normalized = re.sub(r"[ \t]+", " ", line.strip())
        if normalized:
            lines.append(normalized)
    return "\n".join(lines)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def subject_identity(
    target: str,
    task_type: str,
    spec: str | None,
    base_sha: str | None,
    arms: list[str] | tuple[str, ...],
    profiles: dict | list | None = None,
) -> dict:
    return subject_identity_from_hash(
        target,
        task_type,
        _hash(normalize_spec(spec)),
        base_sha,
        arms,
        profiles,
    )


def subject_identity_from_hash(
    target: str,
    task_type: str,
    spec_hash: str,
    base_sha: str | None,
    arms: list[str] | tuple[str, ...],
    profiles: dict | list | None = None,
) -> dict:
    """Canonical identity when safe event producers retain only a spec hash."""
    target_key = canonical_target(target)
    task_key = str(task_type or "implement").strip().lower()
    spec_hash = str(spec_hash or "").strip().lower()
    if spec_hash.startswith("sha256:"):
        spec_hash = spec_hash.split(":", 1)[1]
    if not re.fullmatch(r"[a-f0-9]{64}", spec_hash):
        raise ValueError("spec_hash must be a SHA-256 hex digest")
    base_key = str(base_sha or "unknown").strip().lower() or "unknown"
    arm_set = sorted({str(arm).strip().lower() for arm in arms if str(arm).strip()})
    profile_value = profiles or {}
    profile_json = json.dumps(profile_value, sort_keys=True, separators=(",", ":"))
    arm_payload = json.dumps(
        {"arms": arm_set, "profiles": profile_value},
        sort_keys=True,
        separators=(",", ":"),
    )
    arm_set_hash = _hash(arm_payload)
    family_payload = "|".join((target_key, task_key, spec_hash, base_key))
    family_id = f"subject-family:{_hash(family_payload)[:24]}"
    subject_payload = f"{family_payload}|{arm_set_hash}"
    return {
        "subject_id": f"subject:{_hash(subject_payload)[:24]}",
        "subject_family_id": family_id,
        "canonical_target": target_key,
        "task_type": task_key,
        "spec_hash": spec_hash,
        "base_sha": None if base_key == "unknown" else base_key,
        "arm_set_hash": arm_set_hash,
        "arms": arm_set,
        "arms_json": json.dumps(arm_set, separators=(",", ":")),
        "profiles_json": profile_json if profile_value else None,
    }


def completion_observation_id(
    subject_id: str | None, run_id: str, canonical_attempt_id: str | None
) -> str:
    """Stable across phase events; changes when subject/run/worker attempt changes."""
    return "sha256:" + _hash(f"{subject_id}|{run_id}|{canonical_attempt_id or 'unresolved'}")


def unevaluated_experiment_ids(
    conn: sqlite3.Connection,
    *,
    window_days: int | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Experiments still PENDING evaluation — lacking evaluation rows AND still reachable.

    Bounded by `EVALUABLE_WINDOW_DAYS` (see the constant for the deadlock this fixes): an
    experiment older than the window can never be picked up by `exp_abcd.followup`, so counting it
    as pending measures something unreachable and latches the cap shut.

    FAILS SAFE toward the cap: an experiment whose newest run carries NO timestamp has unknown age
    and is COUNTED. Unknown age must not silently unblock the arm — the conservative direction here
    is to keep the cap honest, not to widen it.

    Returns a dict with:
    - 'ids': set of experiment IDs that are pending (have meta.json, no evaluation row, within window)
    - 'unreadable': count of experiments with unreadable meta.json
    - 'drainable': count of experiments that exp_abcd.followup can evaluate (meta.json + spec.md
      present, no eval-maps.json, no followup-skip.json)
    - 'total': total count of pending experiments (ids only, for backward compatibility with len())
    """
    window = EVALUABLE_WINDOW_DAYS if window_days is None else int(window_days)
    cutoff = (time.time() if now is None else float(now)) - max(0, window) * 86400.0

    # Import exp_abcd here to avoid circular import
    import exp_abcd

    try:
        # Get all experiment IDs from runs table with their max timestamp
        rows = conn.execute(
            "SELECT r.experiment_id, MAX(r.ts) FROM runs r "
            "WHERE r.experiment_id IS NOT NULL AND r.experiment_id<>'' "
            "AND NOT EXISTS (SELECT 1 FROM evaluations e WHERE e.experiment_id=r.experiment_id) "
            "AND NOT EXISTS (SELECT 1 FROM evaluations_v2 e WHERE e.experiment_id=r.experiment_id) "
            "GROUP BY r.experiment_id"
        ).fetchall()

        unreadable_count = 0
        drainable_count = 0
        pending_ids = set()

        for row in rows:
            exp_id = str(row[0])
            ts = row[1]

            # FAIL SAFE: experiments with None timestamp have unknown age and MUST be counted
            # Skip only if timestamp is not None and is too old
            if ts is not None and float(ts) < cutoff:
                continue

            # Check if meta.json exists
            exp_path = exp_abcd.exp_paths(exp_id)
            meta_path = exp_path / "meta.json"

            if not meta_path.exists():
                # No meta.json, not a valid A/B experiment - don't count
                continue

            # Try to read meta.json
            try:
                with open(meta_path, "r") as f:
                    json.load(f)  # Validate JSON
                # Drainable = exp_abcd.followup will attempt it (its own predicate, not a copy).
                is_drainable = exp_abcd.followup_will_attempt(exp_path)

                pending_ids.add(exp_id)
                if is_drainable:
                    drainable_count += 1
            except (ValueError, OSError):
                # ValueError covers JSONDecodeError and UnicodeDecodeError (invalid UTF-8): one corrupt
                # meta.json must count as unreadable, never fall through to the outer fail-open handler.
                # Unreadable meta.json - count as pending but track separately
                pending_ids.add(exp_id)
                unreadable_count += 1

        return {
            "ids": pending_ids,
            "unreadable": unreadable_count,
            "drainable": drainable_count,
            "total": len(pending_ids),
        }
    except (sqlite3.Error, TypeError, ValueError):
        return {
            "ids": set(),
            "unreadable": 0,
            "drainable": 0,
            "total": 0,
        }


DOMAIN_PREFIX = "domain/"


def domain_target(slug: str) -> str:
    """Canonical target for research that is not about a repository. Pure; selftested.

    Every research producer derives its target from a repo/issue, so research the owner actually
    runs most often -- a topic study, a tool comparison, a technique to learn -- has no target
    shape and therefore cannot be registered as a subject at all. `domain/<slug>` gives it one.

    The payoff is retrieval before learning: a registered domain subject makes prior research
    addressable by a later session, which is what "you have access to the research project showing
    how to use Luminar, don't you?" was asking for and not getting.
    """
    text = re.sub(r"[^a-z0-9]+", "-", str(slug or "").strip().lower()).strip("-")
    if not text:
        raise ValueError("domain research slug must contain at least one alphanumeric character")
    return f"{DOMAIN_PREFIX}{text}"


def is_domain_target(target: str) -> bool:
    """True when a canonical target names domain research rather than a repository."""
    return str(target or "").strip().lower().startswith(DOMAIN_PREFIX)


def record_domain_research(
    slug: str,
    spec: str,
    arms: list[str] | tuple[str, ...],
    *,
    exp_id: str,
    task_type: str = "research",
    profiles: dict | list | None = None,
    lifecycle: str = "active",
    reason: str = "domain_research",
    conn: sqlite3.Connection | None = None,
) -> dict:
    """Register a non-repo research project as a subject and return its identity.

    `spec` is the real scope of the study -- the question asked, the rubric, the brief -- and is
    hashed, never stored raw. `arms` are the agents that actually did the work; a single-agent
    study is one arm and must not be padded to look comparative.

    Deliberately NO score or outcome is written here. There is no un-gameable success label for
    "was this research any good", and inventing one would corrupt the learner far more than the
    missing record does. Capture and retrieval only.
    """
    identity = subject_identity(domain_target(slug), task_type, spec, None, arms, profiles)
    record_subject(identity, lifecycle=lifecycle, exp_id=exp_id, reason=reason, conn=conn)
    return identity


def research_round_id(area: str, kind: str, date: str) -> str:
    """Stable id for one multi-agent research round, e.g. `stranske/Workflows:audit:2026-08-16`.

    Mirrors the shape UX-review panels already use, because audits have the same structure: one
    scope, several agents working it in parallel. The round id is what binds those agents into ONE
    subject with a real arm set -- without it each offloaded agent is an unrelated run against an
    ephemeral temp path, which is why thousands of offload runs across six agents produced nothing
    the learner could compare.
    """
    area = str(area or "").strip().lower()
    kind = re.sub(r"[^a-z0-9]+", "-", str(kind or "").strip().lower()).strip("-")
    date = str(date or "").strip()
    if not area or not kind or not date:
        raise ValueError("research round needs area, kind and date")
    return f"{area}:{kind}:{date}"


def record_research_round(
    area: str,
    kind: str,
    date: str,
    spec: str,
    arms: list[str] | tuple[str, ...],
    *,
    task_type: str | None = None,
    base_sha: str | None = None,
    profiles: dict | list | None = None,
    lifecycle: str = "active",
    target: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> tuple[str, dict]:
    """Register a multi-agent research round as ONE subject. Returns (round_id, identity).

    `arms` must be the agents that actually did the work. An audit round fanned out to four agents
    is four arms and is comparable evidence; a round done by one agent is one arm and must not be
    padded, because a forged arm set manufactures independence the evidence does not have.

    `target` names the subject's canonical target when it is not the round's `area`; the round id
    is always cut from `area`, so a caller can move a round's subject into the `domain/` namespace
    without renaming the round. The research program's non-repo units do this: a sweep across fleet
    issues is cut from no commit, so `base_sha` is inapplicable there exactly as it is for domain
    research, and the completion adapter accepts it only in that namespace.
    """
    arm_list = [str(a).strip() for a in arms if str(a).strip()]
    if not arm_list:
        raise ValueError("a research round needs at least one arm")
    round_id = research_round_id(area, kind, date)
    identity = subject_identity(
        target or area, task_type or kind, spec, base_sha, arm_list, profiles
    )
    record_subject(
        identity, lifecycle=lifecycle, exp_id=round_id, reason=f"{kind}_round", conn=conn
    )
    return round_id, identity


def round_identity(round_id: str, *, conn: sqlite3.Connection | None = None) -> dict | None:
    """The subject identity a round is registered under, or None when it is unregistered.

    One reader, three callers (the two finding recorders and the CLI). The join was written out by
    hand in `main()` and again in `feedback._record_completion_identity`; a third hand-rolled copy
    is how two seams end up disagreeing about which subject a round belongs to.
    """
    db = conn or feedback._conn()
    close = conn is None
    try:
        ensure_schema(db)
        return read_round_identity(db, round_id)
    finally:
        if close:
            db.close()


def read_round_identity(db: sqlite3.Connection, round_id: str) -> dict | None:
    """`round_identity` without creating the schema, for a caller inside a transaction.

    `ensure_schema` is an `executescript`, which COMMITS whatever transaction is open: the Brain's
    one-time data migrations run under BEGIN IMMEDIATE with their marker written in the same
    transaction, and a commit in the middle would split the two. Absent tables mean no round."""
    if not (
        _table_exists(db, "research_subject_experiments") and _table_exists(db, "research_subjects")
    ):
        return None
    row = db.execute(
        "SELECT s.subject_id, s.subject_family_id, s.canonical_target, s.task_type "
        "FROM research_subject_experiments x "
        "JOIN research_subjects s ON s.subject_id=x.subject_id WHERE x.exp_id=?",
        (round_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "subject_id": row[0],
        "subject_family_id": row[1],
        "canonical_target": row[2],
        "task_type": row[3],
    }


def round_base_sha(round_id: str, *, conn: sqlite3.Connection | None = None) -> str | None:
    """The base commit a registered round was cut from, or None (unregistered, or none recorded).

    A round is re-registered on every attempt, because its arm set is part of its identity, so a
    caller that pins the base to the FIRST attempt reads it back from here rather than keeping a
    second copy that could disagree with the Brain."""
    db = conn or feedback._conn()
    close = conn is None
    try:
        if not (
            _table_exists(db, "research_subject_experiments")
            and _table_exists(db, "research_subjects")
        ):
            return None
        row = db.execute(
            "SELECT s.base_sha FROM research_subject_experiments x "
            "JOIN research_subjects s ON s.subject_id=x.subject_id WHERE x.exp_id=?",
            (round_id,),
        ).fetchone()
        return (str(row[0]).strip().lower() or None) if row and row[0] else None
    finally:
        if close:
            db.close()


ROUND_RESULT_PRODUCER = "research_round"


def record_round_result(
    run_id: str,
    *,
    passed: bool,
    validator: str,
    notes: str | None = None,
    artifact_id: str | None = None,
    artifact_path: str | os.PathLike | None = None,
    artifact_kind: str = "research-document",
) -> dict:
    """Write one research arm's result as the phases a completion episode needs, in phase order.

    WHY THIS EXISTS. A research round's arm delivers a document, not a pull request, and the only
    writer of the `artifact` phase was `record_outcome`'s merged-PR branch. On 2026-12-13 none of
    the 807 runs bound to a research subject had an artifact event, the outcome's verification
    named no gate, and none had a durability event. So no research run could ever form the
    seven-phase episode the pattern miner assembles, which is the population the miner exists for.

    Written here, in order (the miner refuses a non-monotonic episode):
      1. `artifact` -- only when a fresh artifact exists: its id and the SHA-256 of its bytes,
         status `pass` when the validator accepted it and `fail` when it rejected it. A rejected
         document is real negative evidence; a run that wrote nothing gets no artifact event and
         its episode stays incomplete, which is right for an infra failure.
      2. `verification` -- the validator's verdict, NAMED by `validator` in `acceptance_gate_ids`
         (the miner refuses an unnamed verification, and it should: "it passed" is the gameable
         label). It outranks `record_outcome`'s own unnamed verification row in the export.
      3. `outcome` -- `feedback.record_outcome`, the row every learner already reads.
      4. `durability` -- status `pending`. It claims nothing: the miner reads it as
         `no_durable_result`, never positive. It is written so the episode is COMPLETE and its
         missing durability is a named reason, rather than an absent phase that hides every other
         verdict. `judge_research_durability` writes the verdict later, under its own producer,
         once the round's filed findings have been implemented and their merges judged.

    Returns the event ids written. Never computes a verdict itself: `passed` is the caller's
    validator, and `validator` must say which one.
    """
    validator = str(validator or "").strip()
    if not validator:
        raise ValueError("record_round_result needs the validator's name")
    verdict = "PASS" if passed else "FAIL"
    written: dict[str, str] = {}
    if artifact_path is not None:
        data = open(artifact_path, "rb").read()
        ref_id = str(artifact_id or os.path.basename(os.fspath(artifact_path)))
        event = feedback.record_completion_event(
            run_id,
            event_type="completion",
            phase="artifact",
            producer=ROUND_RESULT_PRODUCER,
            status="pass" if passed else "fail",
            payload={
                "artifact_refs": [
                    {
                        "artifact_id": ref_id,
                        "kind": artifact_kind,
                        "content_hash": "sha256:" + hashlib.sha256(data).hexdigest(),
                        "ref_class": "delivery",
                    }
                ],
            },
        )
        written["artifact"] = event["event_id"]
    verification = {"verifier_verdict": verdict, "adjudicated_verdict": verdict}
    event = feedback.record_completion_event(
        run_id,
        event_type="verification",
        phase="verification",
        producer=ROUND_RESULT_PRODUCER,
        status=verdict.lower(),
        payload={
            "verification": verification,
            "acceptance_gate_ids": [validator],
            "result": {"outcome_verdict": verdict},
        },
    )
    written["verification"] = event["event_id"]
    feedback.record_outcome(
        run_id, verifier_verdict=verdict, adjudicated_verdict=verdict, notes=notes
    )
    event = feedback.record_completion_event(
        run_id,
        event_type="durability",
        phase="durability",
        producer=ROUND_RESULT_PRODUCER,
        status="pending",
        payload={"durability": {"status": "pending"}},
    )
    written["durability"] = event["event_id"]
    return written


def round_arm_evidence(round_id: str, *, conn: sqlite3.Connection | None = None) -> dict:
    """The arms a round can HONESTLY claim, split by which record admits each one.

    Two independent facts, and neither of them is a caller's declaration:

    * `registered` -- the arm set stored on the round's subject by `record_subject`.
    * `attempted`  -- the agents that actually have a run bound to this round by `experiment_id`,
      which is what `dispatcher.offload(research_round=...)` writes.

    ONE READER FOR THE MEMBERSHIP RULE, because the rule already exists at a second seam:
    `completion_event_adapter` rejects an envelope whose `arm_id` falls outside its subject's arm
    set (`selected_arm_not_in_subject_set`). A second hand-rolled copy of that test is how two
    seams drift into disagreeing about who was in a round -- and an arm set is exactly the kind of
    thing that must not be judged differently in two places, because the learner treats each arm
    as independent evidence.
    """
    db = conn or feedback._conn()
    close = conn is None
    try:
        ensure_schema(db)
        registered: list[str] = []
        if _table_exists(db, "research_subjects") and _table_exists(
            db, "research_subject_experiments"
        ):
            row = db.execute(
                "SELECT s.arms_json FROM research_subject_experiments x "
                "JOIN research_subjects s ON s.subject_id=x.subject_id WHERE x.exp_id=?",
                (round_id,),
            ).fetchone()
            if row is not None:
                try:
                    registered = sorted(
                        {
                            str(arm).strip().lower()
                            for arm in json.loads(row[0] or "[]")
                            if str(arm).strip()
                        }
                    )
                except (TypeError, ValueError):
                    registered = []
        attempted: list[str] = []
        if _table_exists(db, "runs"):
            attempted = sorted(
                {
                    str(agent).strip().lower()
                    for (agent,) in db.execute(
                        "SELECT DISTINCT agent FROM runs WHERE experiment_id=?", (round_id,)
                    ).fetchall()
                    if str(agent or "").strip()
                }
            )
        return {
            "round_id": round_id,
            "registered": registered,
            "attempted": attempted,
            "arms": sorted(set(registered) | set(attempted)),
        }
    finally:
        if close:
            db.close()


def _validated_issue_run(conn: sqlite3.Connection, canonical_issue: str, run_id: str) -> str:
    """A run may be bound to an issue only if the Brain says that run targeted that issue.

    The binding is the causal claim, so it is the thing that has to be checked. Accepting an
    unverified run id would replace one inference (newest run on the target) with a worse one (a
    caller's assertion about a run nobody looked up).
    """
    rid = str(run_id or "").strip()
    if not rid:
        raise ValueError("an implementation run id cannot be empty")
    row = conn.execute("SELECT LOWER(target) FROM runs WHERE run_id=?", (rid,)).fetchone()
    if row is None:
        raise ValueError(f"unknown implementation run {rid!r}")
    recorded = str(row[0] or "")
    if recorded != canonical_issue:
        raise ValueError(
            f"run {rid!r} targeted {recorded!r}, not {canonical_issue!r}; "
            "a binding may not re-target a finding"
        )
    return rid


FINDING_FILED = "finding_filed"
FINDING_IMPLEMENTED = "finding_implemented"


def record_finding_issue(
    round_id: str,
    issue_target: str,
    *,
    arm: str,
    identity: dict,
    finding_ref: str | None = None,
    implementation_run_id: str | None = None,
    conn: sqlite3.Connection | None = None,
) -> str:
    """Record that one arm's audit finding became a real issue. THE linkage B was missing.

    Everything downstream of here already exists: an issue becomes a PR, a merged PR gets a
    durability label from `durability_sweep`, and `influence_edges` already back-propagates that
    label over accepted edges. What did not exist was the fact "round R, arm A produced issue N" --
    and it cannot be inferred, because the only written trace is a free-form prose line
    (`_Surfaced by the maint-69 outage investigated in #3007._`). Parsing that into a causal edge
    would attribute work to an agent on the strength of a sentence, and a wrong attribution trains
    the learner on a fiction. So the filer records it as a fact at filing time.

    WHY THIS LABEL IS UN-GAMEABLE, which is the whole reason B is worth doing: the agent that found
    the defect decides neither of the two things that score it. Whether the finding is filed is
    decided by the filer's prove-before-file check, and whether the fix HOLDS is decided months
    later by real work landing on top of it. An audit finding that was wrong gets falsified by
    the codebase itself -- a better terminal signal than production delivery has.

    THE ARM IS VALIDATED, NOT TRUSTED. `arm` decides which agent inherits the issue's durability
    and which run becomes the source of an accepted influence edge, so an unchecked caller-supplied
    value could attribute one agent's finding to another -- and the learner would then train on the
    fiction, which is the one failure this linkage exists to avoid. Membership is read from
    `round_arm_evidence`: the round's registered arm set, or a run actually bound to the round.
    Both are records; neither is a claim made at filing time.

    `implementation_run_id` is optional and almost always unknown here -- an issue is filed BEFORE
    anything implements it. Use `record_finding_implementation` when the delivering run exists.
    """
    db = conn or feedback._conn()
    close = conn is None
    try:
        ensure_schema(db)
        arm_key = str(arm or "").strip().lower()
        if not arm_key:
            raise ValueError("a filed finding needs the arm that produced it")
        evidence = round_arm_evidence(round_id, conn=db)
        if not evidence["arms"]:
            # FAIL LOUD, NOT SILENT: with no arm set there is nothing to validate against, and
            # accepting the filing would record an attribution no record can support.
            raise ValueError(
                f"round {round_id!r} has no registered or attempted arm; register the round "
                "before filing its findings"
            )
        if arm_key not in evidence["arms"]:
            raise ValueError(
                f"arm_not_in_subject_set: {arm_key!r} is not an arm of round {round_id!r} "
                f"(registered={evidence['registered']}, attempted={evidence['attempted']})"
            )
        metadata = {
            "issue_target": canonical_target(issue_target),
            "arm": arm_key,
            "finding_ref": finding_ref,
        }
        if implementation_run_id:
            metadata["implementation_run_id"] = _validated_issue_run(
                db, str(metadata["issue_target"]), implementation_run_id
            )
        return record_event(
            FINDING_FILED,
            identity=identity,
            reason=f"{arm_key}_finding_filed",
            exp_id=round_id,
            metadata=metadata,
            conn=db,
        )
    finally:
        if close:
            db.close()


CLOSURE_SOURCES = frozenset({"github:closedByPullRequestsReferences"})


def record_finding_implementation(
    round_id: str,
    issue_target: str,
    implementation_run_id: str,
    *,
    identity: dict | None = None,
    closed_by: str | None = None,
    closure_source: str | None = None,
    conn: sqlite3.Connection | None = None,
    commit: bool = True,
) -> str:
    """Bind a filed finding to THE run that implemented it. The causal half of the linkage.

    `record_finding_issue` can only be called when the issue is filed, which is necessarily BEFORE
    any run exists to implement it -- so the delivering run cannot be persisted at filing time, and
    `resolve_round_durability` used to guess it with `ORDER BY r.ts DESC LIMIT 1` over every run
    that had ever targeted the issue. That is not a causal association: a later review, audit or
    unrelated run on the same target silently REPLACED the implementation outcome and rewrote both
    `per_arm_durability` and the accepted influence edge, so an arm's measured durability depended
    on whatever touched its issue most recently.

    This is the drain for the `ambiguous_outcome_runs` count `resolve_round_durability` reports. It
    records a statement -- this run delivered that issue -- and validates it against the Brain: the
    run must exist and must have targeted that issue. The ARM IS INHERITED from the filing rather
    than accepted as an argument, so a binding can never re-attribute a finding to another agent.

    Same event log, one more `decision`. A second table for "which run delivered this" would be the
    parallel store the learning-loop rules forbid.

    THE FLEET IMPLEMENTS ISSUES THROUGH PULL REQUESTS, AND THE BRAIN RECORDS THOSE RUNS BY PR. Every
    keepalive run targets `owner/repo#<PR>`, never the issue, so for a fleet-delivered finding the
    validator above could only ever refuse -- measured 2026-09-20: 145 of 162 audit findings were
    closed by a merged PR and not one could be bound. `closed_by` names that PR and the run must
    have targeted IT; `closure_source` names where the issue->PR fact came from (GitHub's own
    closing reference, never a title match or a timestamp guess), and both are recorded on the
    event so the binding stays a declared, auditable fact. A `closed_by` without its source is
    refused: an unnamed source would let a heuristic wear the validator's clothes.
    """
    db = conn or feedback._conn()
    close = conn is None
    try:
        ensure_schema(db)
        issue_key = canonical_target(issue_target)
        closed_key: str | None = None
        if closed_by:
            if str(closure_source or "") not in CLOSURE_SOURCES:
                raise ValueError(
                    f"closed_by requires closure_source in {sorted(CLOSURE_SOURCES)}; "
                    f"got {closure_source!r}"
                )
            closed_key = canonical_target(closed_by)
            if closed_key == issue_key:
                raise ValueError("closed_by must name the pull request, not the issue itself")
        filed_arm: str | None = None
        for (blob,) in db.execute(
            "SELECT metadata_json FROM research_subject_events "
            "WHERE exp_id=? AND decision=? ORDER BY ts",
            (round_id, FINDING_FILED),
        ).fetchall():
            try:
                meta = json.loads(blob or "{}")
            except (TypeError, ValueError):
                continue
            if str(meta.get("issue_target") or "") == issue_key:
                filed_arm = str(meta.get("arm") or "").strip().lower() or None
        if filed_arm is None:
            raise ValueError(
                f"no filed finding for {issue_key!r} in round {round_id!r}; "
                "record the filing before binding its implementation"
            )
        run_id = _validated_issue_run(db, closed_key or issue_key, implementation_run_id)
        metadata: dict = {
            "issue_target": issue_key,
            "arm": filed_arm,
            "implementation_run_id": run_id,
        }
        if closed_key:
            metadata["closed_by"] = closed_key
            metadata["closure_source"] = str(closure_source)
        return record_event(
            FINDING_IMPLEMENTED,
            identity=identity or round_identity(round_id, conn=db) or {},
            reason=f"{filed_arm}_finding_implemented",
            exp_id=round_id,
            metadata=metadata,
            conn=db,
            commit=commit,
        )
    finally:
        if close:
            db.close()


def resolve_round_durability(
    round_id: str, *, conn: sqlite3.Connection | None = None, apply_edges: bool = False
) -> dict:
    """Inherit the downstream durability of the issues a round's findings produced.

    Reads only recorded facts: the `finding_filed` events for this round, the `finding_implemented`
    binding that names each issue's delivering run, and the durability that run's outcome already
    carries. It computes nothing about quality itself.

    WITH NO BINDING IT RESOLVES ONLY AN UNAMBIGUOUS TARGET -- exactly one run with an outcome. Two
    or more and the finding stays unresolved as `ambiguous_outcome_runs`, because picking among them
    is a guess: whichever heuristic chose (newest, first, "looks like an implement") would let a
    later review or audit run on the same issue rewrite the arm's durability. An honest gap beats a
    plausible mis-attribution, and the gap has a named drain.

    `apply_edges` writes the linkage into `influence_edges` as an `experiment` edge from the arm's
    round run to the implementing run, so the EXISTING propagation carries the label rather than a
    second durability path growing beside it. Off by default: reading is safe, writing is a change.

    Reports resolved AND unresolved counts together. "3 durable" alone would read as a verdict on
    the round when 40 findings are still unlanded; the pair is the honest statement.
    """
    db = conn or feedback._conn()
    close = conn is None
    try:
        ensure_schema(db)
        rows = db.execute(
            "SELECT metadata_json FROM research_subject_events "
            "WHERE exp_id=? AND decision=? ORDER BY ts",
            (round_id, FINDING_FILED),
        ).fetchall()
        filed: list[dict] = []
        bound: dict[str, str] = {}
        for (blob,) in rows:
            try:
                meta = json.loads(blob or "{}")
            except (TypeError, ValueError):
                continue
            if meta.get("issue_target"):
                filed.append(meta)
                # A filing that already knew its delivering run carries it; almost never the case,
                # since an issue is filed before anything implements it.
                if meta.get("implementation_run_id"):
                    bound[str(meta["issue_target"])] = str(meta["implementation_run_id"])
        # EXPLICIT BINDINGS WIN. A `finding_implemented` event is a recorded, Brain-validated
        # statement that one run delivered one issue. The latest statement per issue is the one in
        # force, so a correction can replace a mistake; that is a declaration being superseded, not
        # a causal fact being inferred from run order.
        for (blob,) in db.execute(
            "SELECT metadata_json FROM research_subject_events "
            "WHERE exp_id=? AND decision=? ORDER BY ts",
            (round_id, FINDING_IMPLEMENTED),
        ).fetchall():
            try:
                meta = json.loads(blob or "{}")
            except (TypeError, ValueError):
                continue
            if meta.get("issue_target") and meta.get("implementation_run_id"):
                bound[str(meta["issue_target"])] = str(meta["implementation_run_id"])
        # The round's own arm runs, bound by `experiment_id` when the round was dispatched.
        arm_runs: dict[str, str] = {}
        for run_id, agent in db.execute(
            "SELECT run_id, agent FROM runs WHERE experiment_id=?", (round_id,)
        ).fetchall():
            arm_runs.setdefault(str(agent or "").lower(), str(run_id))
        per_arm: dict[str, dict[str, int]] = {}
        unresolved = 0
        unresolved_reasons: Counter = Counter()
        edges_written = 0
        for meta in filed:
            arm = str(meta.get("arm") or "").lower()
            target = meta["issue_target"]
            # LOWER() on both sides: `canonical_target` lowercases the recorded issue while
            # `runs.target` keeps the repo's real casing, so a literal compare silently found
            # nothing and every finding looked unlanded.
            #
            # NO `ORDER BY r.ts DESC LIMIT 1`, WHICH IS THE WHOLE POINT. Taking the newest outcome
            # run on a target is not a causal association -- a later review, audit or unrelated run
            # on the same issue would silently replace the implementation outcome and rewrite this
            # arm's durability. So: an explicit binding if one was recorded, otherwise exactly one
            # candidate, otherwise UNRESOLVED. Ambiguity is reported, never guessed away.
            bound_run = bound.get(target)
            if bound_run:
                candidates = db.execute(
                    "SELECT r.run_id, COALESCE(o.durability,'pending') FROM runs r "
                    "JOIN outcomes o ON o.run_id=r.run_id WHERE r.run_id=?",
                    (bound_run,),
                ).fetchall()
                if not candidates:
                    # The delivering run is named but has not been scored yet. Pending, not absent.
                    unresolved += 1
                    unresolved_reasons["bound_run_has_no_outcome"] += 1
                    continue
            else:
                candidates = db.execute(
                    "SELECT r.run_id, COALESCE(o.durability,'pending') FROM runs r "
                    "JOIN outcomes o ON o.run_id=r.run_id WHERE LOWER(r.target)=? "
                    "ORDER BY r.run_id",
                    (target,),
                ).fetchall()
                if not candidates:
                    unresolved += 1
                    unresolved_reasons["no_outcome_run"] += 1
                    continue
                if len(candidates) > 1:
                    unresolved += 1
                    unresolved_reasons["ambiguous_outcome_runs"] += 1
                    continue
            target_run, durability = str(candidates[0][0]), str(candidates[0][1])
            bucket = per_arm.setdefault(arm, {})
            bucket[durability] = bucket.get(durability, 0) + 1
            if apply_edges and arm in arm_runs:
                try:
                    feedback.record_influence_edge(
                        target_run_id=target_run,
                        influence_type="experiment",
                        influence_id=round_id,
                        accepted=True,
                        source_run_id=arm_runs[arm],
                        allow_unlinked=True,
                        metadata={"audit_round": round_id, "arm": arm, "issue": target},
                    )
                    edges_written += 1
                except Exception:  # noqa: BLE001 - reported via the counts, never fatal
                    pass
        return {
            "round_id": round_id,
            "findings_filed": len(filed),
            "per_arm_durability": per_arm,
            # BLOCKING AND DRAINABLE IN ONE PLACE: a resolved count without its unresolved twin
            # reads as a verdict on the round when most findings simply have not landed yet.
            "resolved": len(filed) - unresolved,
            "unresolved": unresolved,
            "unresolved_by_reason": dict(sorted(unresolved_reasons.items())),
            # THE BLOCKING QUANTITY AND ITS DRAIN IN THE SAME PLACE. `unresolved: 12` reads as "be
            # patient" whatever the cause; the split says which. `no_outcome_run` drains when the
            # work lands and `bound_run_has_no_outcome` when the run is scored -- both happen on
            # their own. `ambiguous_outcome_runs` drains through NOTHING but an explicit binding,
            # so it is the one number that can sit still forever, and it names its own command.
            "drainable_by_binding": int(unresolved_reasons.get("ambiguous_outcome_runs", 0)),
            "drain": (
                "research_subjects.py finding-implemented --round-id <round> "
                "--issue <owner/repo#N> --run-id <run>"
            ),
            "arms_with_runs": sorted(arm_runs),
            "edges_written": edges_written,
        }
    finally:
        if close:
            db.close()


# --- RESEARCH-DOCUMENT DURABILITY -------------------------------------------------------------
# Owner decision 2026-12-13 ("audit findings upheld", strict rule). A research round's arm now
# writes a complete episode (`record_round_result`), but its durability phase stayed `pending`
# for ever, because nothing judged whether a research document held up -- so the pattern miner
# read every research episode as `no_durable_result` and could never emit a candidate.
#
# WHAT JUDGES IT, and why that is un-gameable (CLAUDE.md §2): an audit's findings become issues;
# OTHER agents implement them; GitHub says which merged PR closed each issue; and
# `durability_sweep` judges, days later, whether that merge held. The arm that wrote the document
# decides none of those three. Measured 2026-12-13 on the 71 audit rounds with recorded filings:
# 258 issues, 251 closed by a merged PR, 237 of those judged durable and 4 broken; under the
# strict rule below 63 rounds read durable, 4 failed and 4 had no verdict.
#
# The rest of the chain already existed and is reused, not rebuilt: `record_finding_issue` (the
# filing fact), `record_finding_implementation` (the GitHub-sourced binding), and the run's own
# outcome durability written by `durability_sweep`. What was missing was a LIVE caller of the
# binding (it ran once, as a backfill, on 2026-09-21) and a writer of the episode's durability
# phase. That writer is `judge_research_durability`, run by the tick right after the sweep.
RESEARCH_DURABILITY_PRODUCER = "research_durability"
RESEARCH_DURABILITY_SWITCH = "ORCH_RESEARCH_DURABILITY"
RESEARCH_DURABILITY_RULE = "findings-upheld-strict-v1"
# THE STOP RULE, NOT THE DRAIN. A finding's verdict is drained by the fleet (the issue closes) and
# by `durability_sweep` (the merge is judged); the horizon only guarantees the arm is judged even
# when one finding never lands, on what has resolved by then. Without it one open issue would hold
# the arm pending for ever: a gate closed by the very thing it waits for.
RESEARCH_DURABILITY_HORIZON_S = 30 * 86400
# Severity order: the worst regressed fix names the arm's failure.
FINDING_REGRESSED = ("reverted", "reopened", "broke_later", "reworked")
# A finding closed as not planned was judged, by someone other than its author, not worth doing.
FINDING_NOT_UPHELD = "abandoned"
_ISSUE_FATE_QUERY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
    "issue(number:$number){state stateReason closedAt "
    "closedByPullRequestsReferences(first:100,includeClosedPrs:true)"
    "{pageInfo{hasNextPage} nodes{number merged mergedAt repository{nameWithOwner}}}}}}"
)


def _closing_pr_target(ref: Mapping[str, Any], issue_repo: str) -> str | None:
    """Canonical `owner/repo#N` for a closing reference; None when its number is missing."""
    if not isinstance(ref, dict):
        return None
    number = ref.get("number")
    if number is None:
        return None
    where = ref.get("repository")
    where = where if isinstance(where, dict) else {}
    ref_repo = issue_repo
    if isinstance(where.get("nameWithOwner"), str):
        ref_repo = str(where["nameWithOwner"])
    else:
        owner = where.get("owner")
        owner = owner if isinstance(owner, dict) else {}
        if owner and where.get("name"):
            ref_repo = f"{owner.get('login')}/{where['name']}"
    return canonical_target(f"{ref_repo}#{number}")


def research_durability_enabled() -> bool:
    """Kill switch: `ORCH_RESEARCH_DURABILITY=0` stops every write; reading stays available."""
    return os.environ.get(RESEARCH_DURABILITY_SWITCH, "1").strip() != "0"


def issue_fate(
    issue: Mapping[str, Any], *, slack_s: int | None = None, issue_repo: str | None = None
) -> dict:
    """Classify GitHub's answer about one finding's issue. Pure, so the rule is testable offline.

    A PR closed the issue only if it MERGED by the time the issue closed: GitHub also lists PRs
    that link the issue later, which cannot have closed it (`outcomes.CLOSING_PR_MERGE_SLACK_SECONDS`,
    the same rule the outcome judge applies). `closing_prs` carries fully qualified canonical targets
    in GitHub's reference order — never sorted by number, which would let an earlier merged sibling
    reference win over the closure GitHub listed first.
    """
    if slack_s is None:
        import outcomes  # local: outcomes is heavy and this is its one constant

        slack_s = int(outcomes.CLOSING_PR_MERGE_SLACK_SECONDS)
    state = str(issue.get("state") or "").upper()
    if state == "OPEN":
        return {"fate": "open", "closing_prs": []}
    if state != "CLOSED":
        return {"fate": "unanswered", "closing_prs": []}
    if str(issue.get("stateReason") or "").upper() == "NOT_PLANNED":
        return {"fate": "not_planned", "closing_prs": []}
    closed_ts = _iso_ts(issue.get("closedAt"))
    repo_for_ref = str(issue_repo or "").strip() or "unknown/repo"
    references = issue.get("closedByPullRequestsReferences") or {}
    if (references.get("pageInfo") or {}).get("hasNextPage") is True:
        # A truncated reference list cannot prove that exactly one PR closed the issue: a second
        # qualifying PR may sit on the unread page. Unknown, so the finding stays pending.
        return {"fate": "unanswered", "closing_prs": [], "truncated": True}
    refs = references.get("nodes") or []
    closing: list[str] = []
    for ref in refs:
        if not isinstance(ref, dict) or ref.get("merged") is not True or closed_ts is None:
            continue
        merged_ts = _iso_ts(ref.get("mergedAt"))
        if merged_ts is None or merged_ts > closed_ts + slack_s:
            continue
        target = _closing_pr_target(ref, repo_for_ref)
        if target:
            closing.append(target)
    if closing:
        return {"fate": "closed_by_merged_pr", "closing_prs": closing}
    return {"fate": "closed_without_merged_pr", "closing_prs": []}


def _iso_ts(value: Any) -> int | None:
    import datetime as _dt

    try:
        return int(_dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp())
    except (TypeError, ValueError):
        return None


def read_issue_fate(issue_target: str) -> dict | None:
    """GitHub's answer about one filed finding's issue; None when GitHub did not answer.

    Unanswered is unknown, never "nobody delivered": the finding stays pending and is asked again
    by the next sweep, until the horizon closes the arm on what did resolve.
    """
    repo, _, number = canonical_target(issue_target).partition("#")
    owner, _, name = repo.partition("/")
    if not (owner and name and number.isdigit()):
        return None
    import subprocess

    try:
        proc = subprocess.run(
            [
                "gh",
                "api",
                "graphql",
                "-f",
                f"query={_ISSUE_FATE_QUERY}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
                "-F",
                f"number={number}",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        issue = json.loads(proc.stdout)["data"]["repository"]["issue"]
    except (TypeError, ValueError, KeyError):
        return None
    return issue_fate(issue, issue_repo=repo) if isinstance(issue, dict) else None


def _implementing_run(db: sqlite3.Connection, pr_target: str) -> tuple[str | None, str]:
    """THE run that delivered a merged PR, or None with the reason it cannot be named.

    Several runs can target one PR (keepalive rounds, a closure run). They are one delivery, so
    they must agree: two different judged labels is ambiguity, reported and never guessed away.
    """
    rows = db.execute(
        "SELECT r.run_id, COALESCE(o.durability,'pending'), COALESCE(o.merged,0) FROM runs r "
        "JOIN outcomes o ON o.run_id=r.run_id WHERE LOWER(r.target)=? ORDER BY r.run_id",
        (canonical_target(pr_target),),
    ).fetchall()
    if not rows:
        return None, "no_implementing_run"
    pool = [row for row in rows if row[2]] or rows
    judged = [row for row in pool if row[1] != "pending"]
    if len({row[1] for row in judged}) > 1:
        return None, "ambiguous_implementing_runs"
    return str((judged or pool)[0][0]), "bound"


def _delivery_status(db: sqlite3.Connection, run_id: str) -> str:
    """A finding's status from EVERY run of the PR its bound run delivered, never that run alone.

    A delivery is one PR; its runs (keepalive rounds, a closure run) are judged separately by
    `durability_sweep`. Reading only the bound run would let `durable` on one hide `broke_later` on
    another. So: the merged runs of the bound run's PR are pooled; any regression among their judged
    labels names the finding's status (worst first); other disagreement is `unresolved`, which the
    strict rule never counts as positive; one shared label is that label; none judged is pending.
    """
    row = db.execute("SELECT target FROM runs WHERE run_id=?", (run_id,)).fetchone()
    target = canonical_target(str(row[0])) if row and row[0] else ""
    if target:
        rows = db.execute(
            "SELECT COALESCE(o.durability,'pending'), COALESCE(o.merged,0) FROM runs r "
            "JOIN outcomes o ON o.run_id=r.run_id WHERE LOWER(r.target)=?",
            (target,),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT COALESCE(durability,'pending'), COALESCE(merged,0) FROM outcomes "
            "WHERE run_id=?",
            (run_id,),
        ).fetchall()
    pool = [r for r in rows if r[1]] or rows
    labels = {str(r[0]) for r in pool if str(r[0]) != "pending"}
    if not labels:
        return "pending"
    for label in FINDING_REGRESSED:
        if label in labels:
            return label
    if len(labels) > 1:
        return "unresolved"
    return _finding_status(next(iter(labels)))


def _any_run_of(db: sqlite3.Connection, pr_target: str) -> str:
    row = db.execute(
        "SELECT run_id FROM runs WHERE LOWER(target)=? ORDER BY run_id LIMIT 1",
        (canonical_target(pr_target),),
    ).fetchone()
    return str(row[0]) if row else ""


def _finding_status(durability: str) -> str:
    if durability == "durable":
        return "durable"
    if durability in FINDING_REGRESSED:
        return durability
    if durability == "pending":
        return "pending"
    return "unresolved"  # unjudgeable, abandoned, unknown: the merge says nothing either way


def strict_arm_verdict(statuses: list[str], *, age_s: int) -> str | None:
    """The owner's strict rule, as one pure function. None means: not judged yet.

    * any finding whose fix regressed -> the worst regression (a terminal failure for the miner);
    * else any finding closed not planned -> `abandoned` (not positive);
    * else, while any finding is still pending and the horizon has not passed -> wait;
    * else >=1 durable fix -> `durable`, and none -> `unjudgeable` (nothing resolved could say).
    A round that filed nothing has nothing to uphold and is never judged here.
    """
    if not statuses:
        return None
    for label in FINDING_REGRESSED:
        if label in statuses:
            return label
    if FINDING_NOT_UPHELD in statuses:
        return FINDING_NOT_UPHELD
    if "pending" in statuses and age_s < RESEARCH_DURABILITY_HORIZON_S:
        return None
    return "durable" if "durable" in statuses else "unjudgeable"


def judge_research_durability(
    *,
    round_id: str | None = None,
    apply: bool = False,
    fate_reader=None,
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """Judge each research arm's document by whether its filed findings held up. See the block
    comment above for why this label is un-gameable.

    Population: runs bound to a round whose document passed its validator (`record_round_result`
    wrote a `pass` artifact). Only those runs carry a complete episode, so only they can use a
    verdict; older runs are left alone. For each arm with filed findings: bind every unbound
    finding to the merged PR that GitHub says closed its issue (`record_finding_implementation`,
    source `github:closedByPullRequestsReferences`), read that delivery's swept durability, and
    apply `strict_arm_verdict`. With `apply` the verdict is written as the run's `durability`
    completion event under its own producer, which the export ranks above the `pending` one.

    Re-judged every sweep until the horizon, so a fix that breaks after a durable verdict turns it
    into a failure, a bound finding reopened or closed as not planned invalidates a prior durable
    verdict, and an arm that returns to waiting has its verdict retracted to `pending`; past the
    horizon a judged arm is frozen and costs no GitHub read.

    Transactions: without `conn` the judge owns its connection and commits only when writing (a
    read-only run never commits). With `conn` every write goes to that store and the CALLER commits.
    Reports the blocking quantity (findings still pending) beside what drains it.
    """
    now = int(now or time.time())
    reader = fate_reader or read_issue_fate
    writing = apply and research_durability_enabled()
    if conn is not None:
        db = conn
    elif writing:
        db = feedback._conn()
    else:
        db = sqlite3.connect(feedback.DB_PATH.resolve().as_uri() + "?mode=ro", uri=True)
    close = conn is None
    report: dict = {
        "rule": RESEARCH_DURABILITY_RULE,
        "applied": writing,
        "kill_switch": f"{RESEARCH_DURABILITY_SWITCH}=0",
        "rounds": 0,
        "arms": 0,
        "verdicts": {},
        "written": 0,
        "bindings_written": 0,
        "frozen": 0,
        "no_findings": 0,
        "waiting": 0,
        "findings": {},
        "unbound_reasons": {},
        "unanswered": 0,
        "retracted": 0,
    }
    writes: list[tuple[str, str, dict]] = []
    try:
        if writing:
            ensure_schema(db)
        params: list = []
        where = ""
        if round_id:
            where = " AND r.experiment_id=?"
            params.append(round_id)
        episode_runs = db.execute(
            "SELECT r.experiment_id, LOWER(COALESCE(r.agent,'')), r.run_id, COALESCE(r.ts,0) "
            "FROM runs r JOIN completion_events ce ON ce.run_id=r.run_id "
            "WHERE ce.producer=? AND ce.phase='artifact' AND ce.status='pass' "
            "AND r.experiment_id IS NOT NULL" + where + " ORDER BY r.experiment_id, r.run_id",
            [ROUND_RESULT_PRODUCER, *params],
        ).fetchall()
        by_arm: dict[tuple[str, str], list[tuple[str, int]]] = defaultdict(list)
        for exp_id, agent, run_id, ts in episode_runs:
            by_arm[(str(exp_id), str(agent))].append((str(run_id), int(ts)))
        # Judged = this producer wrote a verdict. A `pending` retraction is not a verdict, so it
        # neither freezes the arm nor counts as judged.
        judged_runs = {
            str(run_id)
            for (run_id,) in db.execute(
                "SELECT run_id FROM completion_events WHERE producer=? AND phase='durability' "
                "AND status<>'pending'",
                (RESEARCH_DURABILITY_PRODUCER,),
            ).fetchall()
        }
        report["rounds"] = len({key[0] for key in by_arm})
        finding_counts: Counter = Counter()
        unbound: Counter = Counter()
        verdicts: Counter = Counter()
        for (exp_id, arm), runs in sorted(by_arm.items()):
            report["arms"] += 1
            age_s = now - min(ts for _run, ts in runs)
            if age_s >= RESEARCH_DURABILITY_HORIZON_S and all(r in judged_runs for r, _ in runs):
                report["frozen"] += 1
                continue
            filed: list[str] = []
            bound: dict[str, str] = {}
            for decision, blob in db.execute(
                "SELECT decision, metadata_json FROM research_subject_events "
                "WHERE exp_id=? AND decision IN (?,?) ORDER BY ts",
                (exp_id, FINDING_FILED, FINDING_IMPLEMENTED),
            ).fetchall():
                try:
                    meta = json.loads(blob or "{}")
                except (TypeError, ValueError):
                    continue
                issue = str(meta.get("issue_target") or "")
                if not issue:
                    continue
                if decision == FINDING_FILED and str(meta.get("arm") or "").lower() == arm:
                    if issue not in filed:
                        filed.append(issue)
                    if meta.get("implementation_run_id"):
                        bound[issue] = str(meta["implementation_run_id"])
                elif decision == FINDING_IMPLEMENTED and meta.get("implementation_run_id"):
                    bound[issue] = str(meta["implementation_run_id"])
            if not filed:
                report["no_findings"] += 1
                continue
            statuses: list[str] = []
            for issue in filed:
                run = bound.get(issue)
                bound_status = _delivery_status(db, run) if run is not None else None
                if bound_status is not None and bound_status in FINDING_REGRESSED:
                    statuses.append(bound_status)
                    continue
                # Re-check issue fate on every sweep until the horizon (past the horizon a judged
                # arm is already frozen above). A bound issue reopened or closed as not planned
                # must invalidate a prior durable verdict rather than reusing the original PR's
                # label.
                fate = reader(issue)
                if fate is None:
                    report["unanswered"] += 1
                    statuses.append("pending")
                    continue
                kind = fate.get("fate")
                if kind == "open":
                    statuses.append("pending")
                    continue
                if kind == "not_planned":
                    statuses.append(FINDING_NOT_UPHELD)
                    continue
                if bound_status is not None:
                    if kind not in {"closed_by_merged_pr", "closed_without_merged_pr"} and not (
                        kind == "unanswered" and fate.get("truncated")
                    ):
                        statuses.append("pending")
                        continue
                    statuses.append(bound_status)
                    continue
                if kind != "closed_by_merged_pr":
                    statuses.append("pending" if kind == "unanswered" else "unresolved")
                    continue
                closers = list(fate.get("closing_prs") or [])
                if len(closers) != 1:
                    if len(closers) > 1:
                        unbound["ambiguous_closing_prs"] += 1
                    else:
                        unbound["no_closing_pr_resolved"] += 1
                    statuses.append("pending")
                    continue
                pr_target = closers[0]
                candidate, reason = _implementing_run(db, pr_target)
                run = candidate
                if candidate is None and reason == "ambiguous_implementing_runs":
                    # The runs disagree, so none is bound; the delivery's pooled labels still
                    # judge the finding, and a regression among them must not be hidden.
                    unbound[reason] += 1
                    statuses.append(_delivery_status(db, _any_run_of(db, pr_target)))
                    continue
                if writing and candidate:
                    record_finding_implementation(
                        exp_id,
                        issue,
                        candidate,
                        closed_by=pr_target,
                        closure_source="github:closedByPullRequestsReferences",
                        conn=db,
                        # The caller's connection is the caller's transaction.
                        commit=conn is None,
                    )
                    report["bindings_written"] += 1
                if run is None:
                    unbound[reason] += 1
                    statuses.append("pending")
                    continue
                statuses.append(_delivery_status(db, run))
            finding_counts.update(statuses)
            verdict = strict_arm_verdict(statuses, age_s=age_s)
            if verdict is None:
                report["waiting"] += 1
                # An arm judged earlier can return to waiting (a later finding is filed and still
                # open). Its old verdict must not keep feeding the miner while the rule says wait:
                # retract it to `pending` (same event id, so it replaces the verdict). A later
                # sweep writes the verdict again once the findings resolve. Never-judged arms are
                # left without an event, as before.
                if any(r in judged_runs for r, _ in runs):
                    report["retracted"] += 1
                    for run_id, _ts in runs:
                        writes.append(
                            (
                                run_id,
                                "pending",
                                {"durability": {"status": "pending", "checked_ts": now}},
                            )
                        )
                continue
            verdicts[verdict] += 1
            for run_id, _ts in runs:
                writes.append(
                    (
                        run_id,
                        verdict,
                        # The completion schema bounds this phase to status + checked_ts, and
                        # it should: the evidence is the round's finding events, not a copy here.
                        {"durability": {"status": verdict, "checked_ts": now}},
                    )
                )
        report["verdicts"] = dict(sorted(verdicts.items()))
        report["findings"] = dict(sorted(finding_counts.items()))
        report["unbound_reasons"] = dict(sorted(unbound.items()))
        if writing and conn is not None:
            # A caller-supplied connection is the caller's transaction: every write goes to that
            # store, and the caller commits (or rolls back) — the judge never commits its work.
            for run_id, verdict, payload in writes:
                feedback._record_completion_event_in_conn(
                    db,
                    run_id,
                    event_type="durability",
                    phase="durability",
                    producer=RESEARCH_DURABILITY_PRODUCER,
                    status=verdict,
                    payload=payload,
                )
                report["written"] += 1
        elif writing:
            db.commit()  # the judge's own connection: commit its bindings, nothing else's
    finally:
        if close:
            db.close()
    if writing and conn is None:
        for run_id, verdict, payload in writes:
            feedback.record_completion_event(
                run_id,
                event_type="durability",
                phase="durability",
                producer=RESEARCH_DURABILITY_PRODUCER,
                status=verdict,
                payload=payload,
            )
            report["written"] += 1
    # BLOCKING AND DRAINABLE TOGETHER. `pending` findings drain when the fleet closes the issue and
    # `durability_sweep` judges the merge; the horizon closes whatever is left. `unresolved` never
    # blocks: it is excluded from the verdict, not waited on.
    report["blocking_findings"] = int(report["findings"].get("pending", 0))
    report["drain"] = (
        "issue closure by a merged PR + durability_sweep's verdict on it; "
        f"horizon {RESEARCH_DURABILITY_HORIZON_S // 86400} d from the arm's run"
    )
    return report


def research_durability_headline(report: Mapping[str, Any]) -> str:
    """One tick-log line. Prints the zero case in words, so a drained run cannot read as broken."""
    verdicts = report.get("verdicts") or {}
    judged = ", ".join(f"{k} {v}" for k, v in verdicts.items()) or "none judged"
    return (
        f"research durability ({report.get('rule')}): {report.get('arms', 0)} arm(s) in "
        f"{report.get('rounds', 0)} round(s); {judged}; written {report.get('written', 0)}, "
        f"bindings {report.get('bindings_written', 0)}; waiting {report.get('waiting', 0)} "
        f"(blocking findings {report.get('blocking_findings', 0)}, drain: {report.get('drain')}); "
        f"no findings {report.get('no_findings', 0)}, frozen {report.get('frozen', 0)}, "
        f"unanswered {report.get('unanswered', 0)}, retracted {report.get('retracted', 0)}"
        + ("" if report.get("applied") else " [read only]")
    )


def _effective_lifecycle(conn: sqlite3.Connection, row: tuple) -> str:
    lifecycle, exp_id = str(row[0]), row[1]
    if exp_id:
        evaluated = conn.execute(
            "SELECT 1 FROM evaluations WHERE experiment_id=? LIMIT 1", (exp_id,)
        ).fetchone()
        if evaluated:
            return "evaluated"
    return lifecycle


def prior_experiment_count(identity: dict, *, conn: sqlite3.Connection | None = None) -> int:
    """Independent subject-selection history, separate from quality outcomes."""
    db = conn or feedback._conn()
    close = conn is None
    if not _table_exists(db, "research_subject_experiments"):
        if close:
            db.close()
        return 0
    if identity.get("base_sha") is None:
        count = db.execute(
            "SELECT COUNT(*) FROM research_subject_experiments x "
            "JOIN research_subjects s ON s.subject_id=x.subject_id "
            "WHERE s.canonical_target=? AND s.task_type=? AND s.spec_hash=?",
            (
                identity["canonical_target"],
                identity["task_type"],
                identity["spec_hash"],
            ),
        ).fetchone()[0]
    else:
        count = db.execute(
            "SELECT COUNT(*) FROM research_subject_experiments WHERE subject_family_id=?",
            (identity["subject_family_id"],),
        ).fetchone()[0]
    if close:
        db.close()
    return int(count or 0)


def assess_candidate(
    *,
    target: str,
    task_type: str,
    spec: str | None,
    base_sha: str | None,
    arms: list[str] | tuple[str, ...],
    profiles: dict | list | None = None,
    conn: sqlite3.Connection | None = None,
    now: int | None = None,
    unevaluated_cap: int = DEFAULT_UNEVALUATED_CAP,
    per_subject_cap: int = DEFAULT_PER_SUBJECT_CAP,
) -> dict:
    """Read-only admission decision with explicit, machine-readable blockers."""
    identity = subject_identity(target, task_type, spec, base_sha, arms, profiles)
    db = conn or feedback._conn()
    close = conn is None
    now = int(now or time.time())
    try:
        # `now` is threaded through deliberately: this function already takes an injected clock, and
        # a window computed from the REAL clock while the rest of the decision uses the injected one
        # is two clocks disagreeing — the same shape as the two windows this whole fix is about.
        backlog = unevaluated_experiment_ids(db, now=now)
        backlog_count = backlog["total"]
        backlog_drainable = backlog["drainable"]
        backlog_unreadable = backlog["unreadable"]
        # THE GATE MUST REPORT ITS OWN DRAIN, not just its blocker. `backlog_count` is now the
        # REACHABLE count (bounded by EVALUABLE_WINDOW_DAYS); `backlog_total` is every unevaluated
        # experiment including the ones past the drain's reach. Reporting one number is what let
        # this gate sit at "128 of 25" for five weeks reading as ordinary backpressure — the pair
        # `reachable 0 / total 128` names the deadlock on sight. See ~/.claude/skills/latched-gate-check.
        backlog_total_result = unevaluated_experiment_ids(db, window_days=10**9, now=now)
        backlog_total = backlog_total_result["total"]
        if max(0, int(unevaluated_cap)) <= backlog_count:
            return {
                **identity,
                "eligible": False,
                "reason": f"unevaluated {backlog_count}/{max(0, int(unevaluated_cap))}, drainable {backlog_drainable}",
                "unevaluated_backlog": backlog_count,
                "unevaluated_backlog_total": backlog_total,
                "unevaluated_backlog_drainable": backlog_drainable,
                "unevaluated_backlog_unreadable": backlog_unreadable,
                "unevaluated_cap": max(0, int(unevaluated_cap)),
            }
        if not _table_exists(db, "research_subjects"):
            return {
                **identity,
                "eligible": True,
                "reason": "admitted",
                "unevaluated_backlog": backlog_count,
                "unevaluated_backlog_total": backlog_total,
                "unevaluated_backlog_drainable": backlog_drainable,
                "unevaluated_backlog_unreadable": backlog_unreadable,
                "unevaluated_cap": max(0, int(unevaluated_cap)),
            }
        if identity.get("base_sha") is None:
            exact = db.execute(
                "SELECT x.lifecycle,x.exp_id,x.cooldown_until FROM research_subject_experiments x "
                "JOIN research_subjects s ON s.subject_id=x.subject_id "
                "WHERE s.canonical_target=? AND s.task_type=? AND s.spec_hash=? "
                "AND s.arm_set_hash=? ORDER BY x.updated_ts DESC LIMIT 1",
                (
                    identity["canonical_target"],
                    identity["task_type"],
                    identity["spec_hash"],
                    identity["arm_set_hash"],
                ),
            ).fetchone()
        else:
            exact = db.execute(
                "SELECT lifecycle,exp_id,cooldown_until FROM research_subject_experiments "
                "WHERE subject_id=? ORDER BY updated_ts DESC LIMIT 1",
                (identity["subject_id"],),
            ).fetchone()
        if exact:
            lifecycle = _effective_lifecycle(db, exact[:2])
            if lifecycle in OPEN_LIFECYCLES:
                return {
                    **identity,
                    "eligible": False,
                    "reason": f"subject_{lifecycle}",
                    "existing_exp_id": exact[1],
                    "unevaluated_backlog": backlog_count,
                    "unevaluated_backlog_total": backlog_total,
                    "unevaluated_backlog_drainable": backlog_drainable,
                    "unevaluated_backlog_unreadable": backlog_unreadable,
                    "unevaluated_cap": max(0, int(unevaluated_cap)),
                }
            if int(exact[2] or 0) > now:
                return {
                    **identity,
                    "eligible": False,
                    "reason": "subject_cooldown",
                    "cooldown_until": int(exact[2]),
                    "existing_exp_id": exact[1],
                    "unevaluated_backlog": backlog_count,
                    "unevaluated_backlog_total": backlog_total,
                    "unevaluated_backlog_drainable": backlog_drainable,
                    "unevaluated_backlog_unreadable": backlog_unreadable,
                    "unevaluated_cap": max(0, int(unevaluated_cap)),
                }
        # THE COOLDOWN IS PER ISSUE, not per arm set (2026-10-12). Keyed on the arm set alone, a
        # new random arm mix on the same issue passed the cooldown as soon as the previous
        # experiment was evaluated: Workflows#2710 was launched 123 times. The spec is left out
        # too, so an edited issue body does not reopen it.
        family_cooldown = db.execute(
            "SELECT MAX(x.cooldown_until), x.exp_id FROM research_subject_experiments x "
            "JOIN research_subjects s ON s.subject_id=x.subject_id "
            "WHERE s.canonical_target=? AND s.task_type=?",
            (identity["canonical_target"], identity["task_type"]),
        ).fetchone()
        if family_cooldown and int(family_cooldown[0] or 0) > now:
            return {
                **identity,
                "eligible": False,
                "reason": "subject_cooldown",
                "cooldown_until": int(family_cooldown[0]),
                "existing_exp_id": family_cooldown[1],
                "unevaluated_backlog": backlog_count,
                "unevaluated_backlog_total": backlog_total,
                "unevaluated_backlog_drainable": backlog_drainable,
                "unevaluated_backlog_unreadable": backlog_unreadable,
                "unevaluated_cap": max(0, int(unevaluated_cap)),
            }
        family_open = 0
        if identity.get("base_sha") is None:
            family_rows = db.execute(
                "SELECT x.lifecycle,x.exp_id FROM research_subject_experiments x "
                "JOIN research_subjects s ON s.subject_id=x.subject_id "
                "WHERE s.canonical_target=? AND s.task_type=? AND s.spec_hash=?",
                (
                    identity["canonical_target"],
                    identity["task_type"],
                    identity["spec_hash"],
                ),
            ).fetchall()
        else:
            family_rows = db.execute(
                "SELECT lifecycle,exp_id FROM research_subject_experiments "
                "WHERE subject_family_id=?",
                (identity["subject_family_id"],),
            ).fetchall()
        for lifecycle, exp_id in family_rows:
            if _effective_lifecycle(db, (lifecycle, exp_id)) in OPEN_LIFECYCLES:
                family_open += 1
        if family_open >= max(1, int(per_subject_cap)):
            return {
                **identity,
                "eligible": False,
                "reason": "subject_backlog_cap",
                "subject_open_backlog": family_open,
                "per_subject_cap": max(1, int(per_subject_cap)),
                "unevaluated_backlog": backlog_count,
                "unevaluated_backlog_total": backlog_total,
                "unevaluated_backlog_drainable": backlog_drainable,
                "unevaluated_backlog_unreadable": backlog_unreadable,
                "unevaluated_cap": max(0, int(unevaluated_cap)),
            }
        return {
            **identity,
            "eligible": True,
            "reason": "admitted",
            "unevaluated_backlog": backlog_count,
            "unevaluated_backlog_total": backlog_total,
            "unevaluated_backlog_drainable": backlog_drainable,
            "unevaluated_backlog_unreadable": backlog_unreadable,
            "unevaluated_cap": max(0, int(unevaluated_cap)),
        }
    finally:
        if close:
            db.close()


def record_event(
    decision: str,
    *,
    identity: dict | None = None,
    target: str | None = None,
    task_type: str | None = None,
    reason: str | None = None,
    exp_id: str | None = None,
    metadata: dict | None = None,
    conn: sqlite3.Connection | None = None,
    ts: int | None = None,
    commit: bool = True,
) -> str:
    """Append one subject event. `commit=False` leaves a supplied connection's transaction open
    for its caller to commit (the default keeps the historical commit-on-write)."""
    db = conn or feedback._conn()
    close = conn is None
    ensure_schema(db)
    ts = int(ts or time.time())
    identity = identity or {}
    target_key = identity.get("canonical_target") or canonical_target(target or "")
    task_key = identity.get("task_type") or str(task_type or "implement")
    raw = "|".join(
        str(value or "")
        for value in (
            ts,
            decision,
            identity.get("subject_id"),
            target_key,
            task_key,
            reason,
            exp_id,
            json.dumps(metadata or {}, sort_keys=True),
        )
    )
    event_id = f"subject-event:{_hash(raw)[:24]}"
    db.execute(
        "INSERT OR REPLACE INTO research_subject_events VALUES (?,?,?,?,?,?,?,?,?,?)",
        (
            event_id,
            ts,
            identity.get("subject_id"),
            identity.get("subject_family_id"),
            target_key or None,
            task_key or None,
            str(decision),
            reason,
            exp_id,
            json.dumps(metadata, sort_keys=True) if metadata else None,
        ),
    )
    if commit or close:
        db.commit()
    if close:
        db.close()
    return event_id


def record_subject(
    identity: dict,
    *,
    lifecycle: str,
    exp_id: str,
    cooldown_hours: int = DEFAULT_COOLDOWN_HOURS,
    reason: str | None = None,
    conn: sqlite3.Connection | None = None,
    now: int | None = None,
) -> None:
    lifecycle = str(lifecycle)
    if lifecycle not in LIFECYCLES:
        raise ValueError(f"invalid research subject lifecycle: {lifecycle}")
    db = conn or feedback._conn()
    close = conn is None
    ensure_schema(db)
    now = int(now or time.time())
    cooldown_until = now + max(0, int(cooldown_hours)) * 3600
    existing = db.execute(
        "SELECT created_ts FROM research_subjects WHERE subject_id=?",
        (identity["subject_id"],),
    ).fetchone()
    db.execute(
        "INSERT OR REPLACE INTO research_subjects "
        "(subject_id,subject_family_id,canonical_target,task_type,spec_hash,base_sha,"
        "arm_set_hash,arms_json,profiles_json,lifecycle,exp_id,created_ts,updated_ts,"
        "cooldown_until,evaluable_ts,evaluated_ts,last_reason) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            identity["subject_id"],
            identity["subject_family_id"],
            identity["canonical_target"],
            identity["task_type"],
            identity["spec_hash"],
            identity.get("base_sha"),
            identity["arm_set_hash"],
            identity["arms_json"],
            identity.get("profiles_json"),
            lifecycle,
            exp_id,
            int(existing[0]) if existing else now,
            now,
            cooldown_until,
            now if lifecycle == "evaluable" else None,
            now if lifecycle == "evaluated" else None,
            reason,
        ),
    )
    db.execute(
        "INSERT OR REPLACE INTO research_subject_experiments "
        "(exp_id,subject_id,subject_family_id,lifecycle,created_ts,updated_ts,"
        "cooldown_until,last_reason) VALUES (?,?,?,?,?,?,?,?)",
        (
            exp_id,
            identity["subject_id"],
            identity["subject_family_id"],
            lifecycle,
            now,
            now,
            cooldown_until,
            reason,
        ),
    )
    record_event(
        "launched" if lifecycle in OPEN_LIFECYCLES else lifecycle,
        identity=identity,
        reason=reason,
        exp_id=exp_id,
        conn=db,
        ts=now,
    )
    db.commit()
    if close:
        db.close()


def mark_lifecycle(
    exp_id: str,
    lifecycle: str,
    *,
    reason: str | None = None,
    conn: sqlite3.Connection | None = None,
    now: int | None = None,
) -> bool:
    if lifecycle not in LIFECYCLES:
        raise ValueError(f"invalid research subject lifecycle: {lifecycle}")
    db = conn or feedback._conn()
    close = conn is None
    if not _table_exists(db, "research_subject_experiments"):
        if close:
            db.close()
        return False
    now = int(now or time.time())
    db.execute(
        "UPDATE research_subjects SET lifecycle=?,updated_ts=?,last_reason=?,"
        "evaluable_ts=CASE WHEN ?='evaluable' THEN ? ELSE evaluable_ts END,"
        "evaluated_ts=CASE WHEN ?='evaluated' THEN ? ELSE evaluated_ts END "
        "WHERE exp_id=?",
        (lifecycle, now, reason, lifecycle, now, lifecycle, now, exp_id),
    )
    db.execute(
        "UPDATE research_subject_experiments SET lifecycle=?,updated_ts=?,last_reason=? "
        "WHERE exp_id=?",
        (lifecycle, now, reason, exp_id),
    )
    changed = db.execute("SELECT changes()").fetchone()[0] > 0
    if changed:
        row = db.execute(
            "SELECT s.subject_id,s.subject_family_id,s.canonical_target,s.task_type "
            "FROM research_subject_experiments x JOIN research_subjects s "
            "ON s.subject_id=x.subject_id WHERE x.exp_id=?",
            (exp_id,),
        ).fetchone()
        identity = {
            "subject_id": row[0],
            "subject_family_id": row[1],
            "canonical_target": row[2],
            "task_type": row[3],
        }
        record_event(lifecycle, identity=identity, reason=reason, exp_id=exp_id, conn=db, ts=now)
    db.commit()
    if close:
        db.close()
    return changed


# GENERIC OVER THE MEMBER TYPE, and that is not incidental. The two callers key on different
# things -- `effective_evidence_weights` below groups run-id STRINGS, while
# `capability_propensity.usefulness` groups verdict INDICES (ints) -- so a `dict[str, float]`
# return was simply too narrow, not a description of one caller being wrong. It was narrow
# enough to make the int-keyed lookup look like a defect: draining capability_propensity's
# mypy findings first produced two `type: ignore`s at that call site, which would have
# suppressed a false positive AND blinded the real check. The runtime was always correct.
_Member = TypeVar("_Member")


def reciprocal_evidence_weights(
    groups: Mapping[Any, Collection[_Member]],
) -> dict[_Member, float]:
    """THE correlated-arm discount, in one place: n observations in a group are worth ONE.

    `groups` maps a correlation key -> the observation ids that share it. Each member gets
    `1/n`, so a group's total contribution is 1.0 however many times it was observed. That is
    what makes `n_eff` a count of INDEPENDENT observations rather than of rows.

    Extracted from `effective_evidence_weights` (which keys on `(agent, subject_family)`) so a
    second consumer cannot invent a second scheme. `capability_propensity.usefulness()` needs
    exactly this rule for usefulness verdicts — repeated verdicts from one judge answering one
    question about one capability are not independent evidence — and `CLAUDE.md` §2 forbids
    treating correlated arms as independent. One function, so the two cannot drift apart: a
    shared name cannot, a matching pair of formulas will.
    """
    return {
        member: 1.0 / len(members) for members in groups.values() if members for member in members
    }


def effective_evidence_weights(
    *, conn: sqlite3.Connection | None = None, task_type: str | None = None
) -> dict[str, float]:
    """Return weights for explicitly linked research runs; legacy rows are omitted."""
    db = conn or feedback._conn()
    close = conn is None
    if not _table_exists(db, "research_subjects"):
        if close:
            db.close()
        return {}
    query = (
        "SELECT r.run_id,r.agent,x.subject_family_id FROM runs r "
        "JOIN research_subject_experiments x ON x.exp_id=r.experiment_id "
        "WHERE r.experiment_id IS NOT NULL"
    )
    params: list = []
    if task_type is not None:
        query += " AND r.task_type=?"
        params.append(task_type)
    rows = db.execute(query, params).fetchall()
    by_agent_subject: dict[tuple[str, str], list[str]] = defaultdict(list)
    for run_id, agent, family_id in rows:
        by_agent_subject[(str(agent or "unknown"), str(family_id))].append(str(run_id))
    # ONE scheme, shared with `capability_propensity`. See `reciprocal_evidence_weights`.
    weights = reciprocal_evidence_weights(by_agent_subject)
    if close:
        db.close()
    return weights


def summary(
    *, conn: sqlite3.Connection | None = None, window_days: int = 90, now: int | None = None
) -> dict:
    db = conn or feedback._conn()
    close = conn is None
    now = int(now or time.time())
    since = now - max(1, int(window_days)) * 86400
    unevaluated = unevaluated_experiment_ids(db)
    if not _table_exists(db, "research_subjects"):
        if close:
            db.close()
        return {
            "window_days": window_days,
            "registered_subjects": 0,
            "independent_subjects": 0,
            "unevaluated_backlog": unevaluated["total"],
            "unevaluated_backlog_drainable": unevaluated["drainable"],
            "unevaluated_backlog_unreadable": unevaluated["unreadable"],
            "unevaluated_cap": DEFAULT_UNEVALUATED_CAP,
            "unevaluated_backlog_cap_reached": unevaluated["total"] >= DEFAULT_UNEVALUATED_CAP,
            "lifecycle_counts": {},
            "true_task_type_distribution": {},
            "duplicate_rejections": 0,
            "rejections_by_reason": {},
            "research_production_collisions": 0,
            "effective_sample_count": 0.0,
            "registered_run_count": 0,
        }
    rows = db.execute("SELECT subject_family_id,task_type FROM research_subjects").fetchall()
    experiment_rows = db.execute(
        "SELECT subject_family_id,lifecycle,exp_id FROM research_subject_experiments"
    ).fetchall()
    lifecycle_counts: Counter = Counter()
    task_counts: Counter = Counter()
    families = set()
    for family_id, task_type in rows:
        families.add(str(family_id))
        task_counts[str(task_type)] += 1
    for _family_id, lifecycle, exp_id in experiment_rows:
        lifecycle_counts[_effective_lifecycle(db, (lifecycle, exp_id))] += 1
    event_rows = db.execute(
        "SELECT decision,COALESCE(reason,'') FROM research_subject_events WHERE ts>=?",
        (since,),
    ).fetchall()
    rejection_reasons = Counter(reason for decision, reason in event_rows if decision == "rejected")
    duplicate_reasons = {
        "duplicate_candidate_in_plan",
        "subject_active",
        "subject_evaluable",
        "subject_planned",
        "subject_cooldown",
        "subject_backlog_cap",
    }
    weights = effective_evidence_weights(conn=db)
    result = {
        "window_days": window_days,
        "registered_subjects": len(rows),
        "registered_experiments": len(experiment_rows),
        "independent_subjects": len(families),
        "unevaluated_backlog": unevaluated["total"],
        "unevaluated_backlog_drainable": unevaluated["drainable"],
        "unevaluated_backlog_unreadable": unevaluated["unreadable"],
        "unevaluated_cap": DEFAULT_UNEVALUATED_CAP,
        "unevaluated_backlog_cap_reached": unevaluated["total"] >= DEFAULT_UNEVALUATED_CAP,
        "lifecycle_counts": dict(sorted(lifecycle_counts.items())),
        "true_task_type_distribution": dict(sorted(task_counts.items())),
        "duplicate_rejections": sum(
            count for reason, count in rejection_reasons.items() if reason in duplicate_reasons
        ),
        "rejections_by_reason": dict(sorted(rejection_reasons.items())),
        "research_production_collisions": sum(
            1
            for decision, reason in event_rows
            if decision == "rejected" and reason == "production_reserved"
        ),
        "effective_sample_count": round(sum(weights.values()), 6),
        "registered_run_count": len(weights),
    }
    if close:
        db.close()
    return result


def _selftest() -> None:
    """Run the selftest against a temporary experiments directory, never the live one."""
    import tempfile
    from pathlib import Path

    import exp_abcd

    saved = exp_abcd.EXP_DIR
    with tempfile.TemporaryDirectory(prefix="research-subjects-selftest-") as tmp:
        exp_abcd.EXP_DIR = Path(tmp) / "experiments"
        try:
            _selftest_body()
        finally:
            exp_abcd.EXP_DIR = saved


def _selftest_body() -> None:
    conn = sqlite3.connect(":memory:")
    conn.executescript(feedback.SCHEMA)
    feedback._migrate_schema(conn)
    ensure_schema(conn)
    now = 2_000_000_000
    one = subject_identity("Owner/Repo#1", "testgen", "A  spec\n", "ABC", ["codex", "cursor"])
    same = subject_identity("owner/repo#1", "testgen", "A spec", "abc", ["cursor", "codex"])
    assert one["subject_id"] == same["subject_id"], (one, same)
    first = assess_candidate(
        target="Owner/Repo#1",
        task_type="testgen",
        spec="A spec",
        base_sha="abc",
        arms=["cursor", "codex"],
        conn=conn,
        now=now,
        unevaluated_cap=99,
    )
    assert first["eligible"] and first["reason"] == "admitted", first

    # THE UNEVALUATED CAP MUST COUNT ONLY WHAT THE DRAIN CAN REACH. Regression for the deadlock
    # measured 2026-08-21: 128 unevaluated experiments (all 50.9-67.5 days old, none with on-disk
    # artifacts) held the cap of 25 shut permanently, because `followup` can only pick up
    # experiments inside EVALUABLE_WINDOW_DAYS. The cap counted over all time, so the number could
    # never fall and the research arm planned nothing for five weeks.
    cap_now = now
    # Create experiments directories with meta.json files for A/B experiments
    import json

    import exp_abcd

    # Ensure the experiments directory exists
    exp_abcd.EXP_DIR.mkdir(parents=True, exist_ok=True)

    # Create exp-fresh (within window, should be counted)
    exp_fresh_dir = exp_abcd.EXP_DIR / "exp-fresh"
    exp_fresh_dir.mkdir(exist_ok=True)
    (exp_fresh_dir / "meta.json").write_text(json.dumps({"experiment_id": "exp-fresh"}))

    # Create exp-stale (past window, should NOT be counted)
    exp_stale_dir = exp_abcd.EXP_DIR / "exp-stale"
    exp_stale_dir.mkdir(exist_ok=True)
    (exp_stale_dir / "meta.json").write_text(json.dumps({"experiment_id": "exp-stale"}))

    # Create exp-nots (no timestamp, FAIL SAFE should be counted)
    exp_nots_dir = exp_abcd.EXP_DIR / "exp-nots"
    exp_nots_dir.mkdir(exist_ok=True)
    (exp_nots_dir / "meta.json").write_text(json.dumps({"experiment_id": "exp-nots"}))

    conn.execute(
        "INSERT INTO runs (run_id,ts,agent,task_type,target,experiment_id) VALUES (?,?,?,?,?,?)",
        ("run-fresh", cap_now - 2 * 86400, "codex", "testgen", "Owner/Repo#9", "exp-fresh"),
    )
    conn.execute(
        "INSERT INTO runs (run_id,ts,agent,task_type,target,experiment_id) VALUES (?,?,?,?,?,?)",
        ("run-stale", cap_now - 60 * 86400, "codex", "testgen", "Owner/Repo#8", "exp-stale"),
    )
    conn.execute(
        "INSERT INTO runs (run_id,ts,agent,task_type,target,experiment_id) VALUES (?,?,?,?,?,?)",
        ("run-nots", None, "codex", "testgen", "Owner/Repo#7", "exp-nots"),
    )
    pending = unevaluated_experiment_ids(conn, now=cap_now)
    pending_ids = pending["ids"]
    # The 2-day-old one is genuinely pending and MUST still count — the cap is not being weakened.
    assert "exp-fresh" in pending_ids, pending_ids
    # The 60-day-old one is past the drain's reach; counting it is what latched the gate.
    assert "exp-stale" not in pending_ids, pending_ids
    # FAIL SAFE: unknown age counts, so a missing timestamp can never silently unblock the arm.
    assert "exp-nots" in pending_ids, pending_ids
    # THE GATE MUST NAME ITS OWN DRAIN. Reporting only the blocker is what made a five-week
    # deadlock read as ordinary backpressure; the pair reachable-vs-total names it on sight.
    verdict = assess_candidate(
        target="Owner/Repo#42",
        task_type="testgen",
        spec="s",
        base_sha="f0",
        arms=["codex", "cursor"],
        conn=conn,
        now=cap_now,
        unevaluated_cap=99,
    )
    assert verdict["unevaluated_backlog_total"] >= verdict["unevaluated_backlog"], verdict
    # With the new meta.json requirement: exp-fresh and exp-nots are reachable (both have meta.json),
    # exp-stale is not reachable (past window). Total includes all three.
    assert (
        verdict["unevaluated_backlog_total"] >= 2
    ), verdict  # includes exp-stale which is past window
    assert verdict["unevaluated_backlog"] == 2, verdict  # reachable: fresh + unknown-age only
    # ...and an evaluated experiment leaves the count by the original path, unchanged.
    conn.execute(
        "INSERT INTO evaluations (experiment_id,implementer,evaluator,score,ts) VALUES (?,?,?,?,?)",
        ("exp-fresh", "codex", "cursor", 7.0, cap_now),
    )
    assert (
        "exp-fresh" not in unevaluated_experiment_ids(conn, now=cap_now)["ids"]
    ), "evaluated must clear"
    # THE TWO WINDOWS ARE ONE NUMBER BY CONSTRUCTION, not by comment: followup defaults to it.
    import inspect as _inspect

    import exp_abcd as _exp_abcd

    assert (
        _inspect.signature(_exp_abcd.followup).parameters["max_age_days"].default
        == EVALUABLE_WINDOW_DAYS
    ), "followup window drifted from the cap window"
    record_subject(one, lifecycle="active", exp_id="exp-one", conn=conn, now=now)
    second = assess_candidate(
        target="owner/repo#1",
        task_type="testgen",
        spec="A spec",
        base_sha="abc",
        arms=["codex", "cursor"],
        conn=conn,
        now=now + 1,
        unevaluated_cap=99,
    )
    assert not second["eligible"] and second["reason"] == "subject_active", second

    identities = [one]
    for index in (2, 3):
        identity = subject_identity(
            f"owner/repo#{index}", "testgen", f"spec {index}", "abc", ["codex"]
        )
        identities.append(identity)
        record_subject(identity, lifecycle="evaluated", exp_id=f"exp-{index}", conn=conn, now=now)
    for index in range(20):
        conn.execute(
            "INSERT INTO runs (run_id,ts,target,task_type,agent,experiment_id,assignment) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"corr-{index}", now, "o/r#1", "testgen", "codex", "exp-one", "experimental"),
        )
    for index in (2, 3):
        conn.execute(
            "INSERT INTO runs (run_id,ts,target,task_type,agent,experiment_id,assignment) "
            "VALUES (?,?,?,?,?,?,?)",
            (
                f"ind-{index}",
                now,
                f"o/r#{index}",
                "testgen",
                "codex",
                f"exp-{index}",
                "experimental",
            ),
        )
        conn.execute(
            "INSERT INTO evaluations (experiment_id,implementer,evaluator,score,rank,verdict,ts) "
            "VALUES (?,?,?,?,?,?,?)",
            (f"exp-{index}", "codex", "judge", 8.0, 1, None, now),
        )
    weights = effective_evidence_weights(conn=conn, task_type="testgen")
    assert len(weights) == 22 and abs(sum(weights.values()) - 3.0) < 1e-9, weights
    # THE SHARED SCHEME, asserted on its own so a second consumer cannot silently diverge:
    # a group of n correlated observations totals 1.0, and an empty group contributes nobody.
    shared = reciprocal_evidence_weights({("a", "s"): ["r1", "r2", "r3"], ("b", "s"): ["r4"]})
    assert shared == {"r1": 1 / 3, "r2": 1 / 3, "r3": 1 / 3, "r4": 1.0}, shared
    assert abs(sum(shared.values()) - 2.0) < 1e-9, shared
    assert reciprocal_evidence_weights({("c", "s"): []}) == {}
    # A legacy experiment remains usable elsewhere but receives no invented subject mapping.
    conn.execute(
        "INSERT INTO runs (run_id,ts,target,task_type,agent,experiment_id,assignment) "
        "VALUES ('legacy',?,?,?,?,?,?)",
        (now, "o/r#legacy", "testgen", "codex", "legacy-exp", "experimental"),
    )
    assert "legacy" not in effective_evidence_weights(conn=conn)
    report = summary(conn=conn, now=now)
    assert report["effective_sample_count"] == 3.0, report
    assert report["registered_run_count"] == 22, report
    conn.close()

    # --- domain research namespace (line C): non-repo research must be registrable ---
    assert domain_target("  Luminar Editing!! ") == "domain/luminar-editing"
    assert domain_target("SBA Portfolio") == "domain/sba-portfolio"
    for bad in ("", "   ", "!!!", None):
        try:
            # DELIBERATELY the wrong type: this loop's whole point is that None and blank
            # strings are REJECTED. Wrapping it in str() made None into the valid slug
            # "None", the rejection never fired, and the selftest failed — a type fix that
            # changed behaviour. A narrow ignore is the honest answer for a bad-input probe.
            domain_target(bad)  # type: ignore[arg-type]
        except ValueError:
            pass
        else:  # a blank slug must not become the target "domain/"
            raise AssertionError(f"blank slug accepted: {bad!r}")
    assert is_domain_target("domain/luminar-editing")
    assert not is_domain_target("stranske/Ready#1")
    dconn = sqlite3.connect(":memory:")
    ensure_schema(dconn)
    dident = record_domain_research(
        "SBA Portfolio",
        "history + portfolio construction",
        ["codex", "claude"],
        exp_id="domain:sba-2026-08-21",
        conn=dconn,
    )
    assert dident["canonical_target"] == "domain/sba-portfolio", dident
    assert dident["arms"] == ["claude", "codex"], dident
    drow = dconn.execute(
        "SELECT s.canonical_target, s.task_type, x.exp_id FROM research_subject_experiments x "
        "JOIN research_subjects s ON s.subject_id = x.subject_id"
    ).fetchone()
    assert drow == ("domain/sba-portfolio", "research", "domain:sba-2026-08-21"), drow
    # A one-agent study is ONE arm; padding it would forge comparative evidence.
    solo = record_domain_research(
        "Luminar Editing",
        "curves tool",
        ["claude"],
        exp_id="domain:luminar-1",
        conn=dconn,
    )
    assert solo["arms"] == ["claude"], solo
    assert solo["subject_id"] != dident["subject_id"], "distinct topics must be distinct subjects"
    dconn.close()

    # --- multi-agent research rounds (line B): audits fan out to several agents ---
    assert (
        research_round_id("stranske/Workflows", "Audit", "2026-08-16")
        == "stranske/workflows:audit:2026-08-16"
    )
    for bad_round in (("", "audit", "2026-01-01"), ("a", "", "2026-01-01"), ("a", "audit", "")):
        try:
            research_round_id(*bad_round)
        except ValueError:
            pass
        else:
            raise AssertionError(f"incomplete round id accepted: {bad}")
    rconn = sqlite3.connect(":memory:")
    ensure_schema(rconn)
    rid, rident = record_research_round(
        "stranske/Workflows",
        "audit",
        "2026-08-16",
        "8 audit categories",
        ["codex", "gemini", "cursor", "vibe"],
        conn=rconn,
    )
    assert rid == "stranske/workflows:audit:2026-08-16", rid
    # Every arm retained: an audit fanned out to four agents is FOUR arms of comparable evidence.
    assert rident["arms"] == ["codex", "cursor", "gemini", "vibe"], rident
    assert rconn.execute(
        "SELECT x.exp_id FROM research_subject_experiments x JOIN research_subjects s "
        "ON s.subject_id = x.subject_id WHERE s.canonical_target='stranske/workflows'"
    ).fetchone() == (rid,), "round must join exp_id -> subject"
    # A solo round is ONE arm and must not be padded into false independence.
    _, solo_round = record_research_round(
        "local/Reader",
        "audit",
        "2026-08-09",
        "scope",
        ["claude"],
        conn=rconn,
    )
    assert solo_round["arms"] == ["claude"], solo_round
    for empty in ([], ["", "  "]):
        try:
            record_research_round("a/b", "audit", "2026-01-01", "s", empty, conn=rconn)
        except ValueError:
            pass
        else:
            raise AssertionError("a round with no real arm was accepted")
    rconn.close()

    # --- FINDING LINKAGE: the arm is VALIDATED, and durability is never inferred from run order.
    fconn = sqlite3.connect(":memory:")
    fconn.executescript(feedback.SCHEMA)
    ensure_schema(fconn)
    frid, frident = record_research_round(
        "stranske/Findings", "audit", "2026-08-23", "scope", ["codex", "cursor"], conn=fconn
    )
    # A second round, so "a real agent that is an arm SOMEWHERE" is a case the test actually has.
    record_research_round("stranske/Other", "audit", "2026-08-23", "s", ["gemini"], conn=fconn)
    record_finding_issue(frid, "stranske/Findings#1", arm="codex", identity=frident, conn=fconn)
    # AN UNKNOWN ARM AND A REAL AGENT FROM ANOTHER ROUND ARE BOTH REFUSED. Either would let one
    # agent's finding train the learner as another agent's work, and the accepted influence edge
    # would then come from a run that produced nothing.
    for bogus in ("nobody", "gemini"):
        try:
            record_finding_issue(
                frid, "stranske/Findings#2", arm=bogus, identity=frident, conn=fconn
            )
        except ValueError as exc:
            assert "arm_not_in_subject_set" in str(exc), exc
        else:
            raise AssertionError(f"arm outside the round's set accepted: {bogus}")
    try:
        record_finding_issue(
            "no/such:audit:2026-08-23",
            "stranske/Findings#3",
            arm="codex",
            identity=frident,
            conn=fconn,
        )
    except ValueError as exc:
        assert "no registered or attempted arm" in str(exc), exc
    else:
        raise AssertionError("a finding was filed against an unregistered round")

    def _scored_run(run_id: str, target: str, agent: str, durability: str, ts: int) -> None:
        fconn.execute(
            "INSERT INTO runs (run_id,ts,target,task_type,agent) VALUES (?,?,?,?,?)",
            (run_id, ts, target, "implement", agent),
        )
        fconn.execute(
            "INSERT INTO outcomes (run_id,verifier_verdict,merged,durability) VALUES (?,?,?,?)",
            (run_id, "PASS", 1, durability),
        )
        fconn.commit()

    # ONE scored run on the issue is unambiguous, so it resolves with no binding needed.
    _scored_run("impl-1", "stranske/Findings#1", "claude", "durable", 1000)
    one = resolve_round_durability(frid, conn=fconn)
    assert one["per_arm_durability"] == {"codex": {"durable": 1}}, one
    assert (one["resolved"], one["unresolved"], one["drainable_by_binding"]) == (1, 0, 0), one

    # A LATER REVIEW RUN ON THE SAME ISSUE MUST NOT REWRITE THE ARM'S DURABILITY. Under
    # `ORDER BY r.ts DESC LIMIT 1` this one extra row silently turned `durable` into `reverted`.
    _scored_run("review-1", "stranske/Findings#1", "codex", "reverted", 2000)
    amb = resolve_round_durability(frid, conn=fconn)
    assert amb["per_arm_durability"] == {}, amb
    assert amb["unresolved_by_reason"] == {"ambiguous_outcome_runs": 1}, amb
    # The blocking number and its drain in one place: 1 unresolved, 1 of them drainable HERE.
    assert (amb["unresolved"], amb["drainable_by_binding"]) == (1, 1), amb

    # THE DRAIN: naming the delivering run resolves it, and to the run NAMED -- not the newest.
    record_finding_implementation(frid, "stranske/Findings#1", "impl-1", conn=fconn)
    fixed = resolve_round_durability(frid, conn=fconn)
    assert fixed["per_arm_durability"] == {"codex": {"durable": 1}}, fixed
    assert (fixed["unresolved"], fixed["drainable_by_binding"]) == (0, 0), fixed

    # A BINDING IS VALIDATED AGAINST THE BRAIN, so the fix cannot degrade into a caller's
    # assertion: an unknown run and a run that targeted a different issue are both refused.
    _scored_run("impl-elsewhere", "stranske/Findings#7", "claude", "durable", 3000)
    for bad_run in ("no-such-run", "impl-elsewhere"):
        try:
            record_finding_implementation(frid, "stranske/Findings#1", bad_run, conn=fconn)
        except ValueError:
            pass
        else:
            raise AssertionError(f"unvalidated implementation run accepted: {bad_run}")
    # A binding needs a filing to bind to; inventing one would create an arm-less attribution.
    try:
        record_finding_implementation(frid, "stranske/Findings#7", "impl-elsewhere", conn=fconn)
    except ValueError as exc:
        assert "no filed finding" in str(exc), exc
    else:
        raise AssertionError("an implementation was bound to a finding nobody filed")
    fconn.close()

    # --- RESEARCH-DOCUMENT DURABILITY: the owner's strict rule and the late-link guard, offline.
    horizon = RESEARCH_DURABILITY_HORIZON_S
    assert strict_arm_verdict(["durable", "broke_later"], age_s=1) == "broke_later"
    assert strict_arm_verdict(["durable", FINDING_NOT_UPHELD], age_s=1) == FINDING_NOT_UPHELD
    assert strict_arm_verdict(["durable", "pending"], age_s=1) is None
    assert strict_arm_verdict(["durable", "pending"], age_s=horizon) == "durable"
    assert strict_arm_verdict(["unresolved"], age_s=1) == "unjudgeable"
    late_link = {
        "state": "CLOSED",
        "stateReason": "COMPLETED",
        "closedAt": "2026-12-10T12:00:00Z",
        "closedByPullRequestsReferences": {
            "nodes": [{"number": 8, "merged": True, "mergedAt": "2026-12-11T00:00:00Z"}]
        },
    }
    assert issue_fate(late_link, slack_s=10)["fate"] == "closed_without_merged_pr"
    not_planned_after_merge = {
        "state": "CLOSED",
        "stateReason": "NOT_PLANNED",
        "closedAt": "2026-12-11T12:00:00Z",
        "closedByPullRequestsReferences": {
            "nodes": [{"number": 8, "merged": True, "mergedAt": "2026-12-10T11:59:00Z"}]
        },
    }
    assert issue_fate(not_planned_after_merge, slack_s=10)["fate"] == "not_planned"

    # A bound finding must still re-check issue fate before the horizon: reopening and closing as
    # not planned turns a prior `durable` arm into `abandoned` rather than reusing the bound PR.
    jconn = sqlite3.connect(":memory:")
    jconn.executescript(feedback.SCHEMA)
    ensure_schema(jconn)
    jrid, jrident = record_research_round(
        "stranske/Reopened", "audit", "2026-12-10", "scope", ["codex"], conn=jconn
    )
    jconn.execute(
        "INSERT INTO runs (run_id,ts,target,task_type,agent,experiment_id) VALUES (?,?,?,?,?,?)",
        ("audit-codex-1", 1000, "stranske/Reopened", "audit", "codex", jrid),
    )
    feedback._record_completion_event_in_conn(
        jconn,
        "audit-codex-1",
        event_type="completion",
        phase="artifact",
        producer=ROUND_RESULT_PRODUCER,
        status="pass",
        payload={"artifact_refs": [{"artifact_id": "doc.md"}]},
    )
    record_finding_issue(jrid, "stranske/Reopened#1", arm="codex", identity=jrident, conn=jconn)
    jconn.execute(
        "INSERT INTO runs (run_id,ts,target,task_type,agent) VALUES (?,?,?,?,?)",
        ("impl-reopened-1", 1010, "stranske/Reopened#101", "implement", "claude"),
    )
    jconn.execute(
        "INSERT INTO outcomes (run_id,verifier_verdict,merged,durability) VALUES (?,?,?,?)",
        ("impl-reopened-1", "PASS", 1, "durable"),
    )
    record_finding_implementation(
        jrid,
        "stranske/Reopened#1",
        "impl-reopened-1",
        closed_by="stranske/Reopened#101",
        closure_source="github:closedByPullRequestsReferences",
        conn=jconn,
    )
    jconn.commit()
    bound_not_planned = judge_research_durability(
        round_id=jrid,
        apply=False,
        fate_reader=lambda _issue: issue_fate(not_planned_after_merge, slack_s=10),
        now=1000 + 86400,
        conn=jconn,
    )
    assert bound_not_planned["verdicts"] == {FINDING_NOT_UPHELD: 1}, bound_not_planned
    still_closed = {
        "state": "CLOSED",
        "stateReason": "COMPLETED",
        "closedAt": "2026-12-10T12:00:00Z",
        "closedByPullRequestsReferences": {
            "nodes": [{"number": 101, "merged": True, "mergedAt": "2026-12-10T11:59:00Z"}]
        },
    }
    bound_still_durable = judge_research_durability(
        round_id=jrid,
        apply=False,
        fate_reader=lambda _issue: issue_fate(
            still_closed, slack_s=10, issue_repo="stranske/Reopened"
        ),
        now=1000 + 86400,
        conn=jconn,
    )
    assert bound_still_durable["verdicts"] == {"durable": 1}, bound_still_durable
    jconn.close()

    print(
        "research_subjects.py selftest: OK (canonical identity, active/cooldown gate, "
        "legacy-safe provenance, independent-subject effective sample count, "
        "domain research namespace, multi-agent research rounds, validated finding arms, "
        "bound-not-inferred issue durability, research-document durability rule)"
    )


def rounds_report(
    window_days: int = 30, *, conn: sqlite3.Connection | None = None, now: int | None = None
) -> dict:
    """BOTH quantities for round-bound offload evidence: how many offload runs in the window carry a
    research round (their `experiment_id`), how many of those are SCORED (an outcome row), and which
    round ids are not registered subjects. Written 2026-09-20, the day a count showed 3,285 offload
    runs over four months with zero outcome rows and no line anywhere that said so — the learner's
    test bed had been producing unrelated runs, exactly as `dispatcher.offload`'s docstring warns.
    """
    db = conn or feedback._conn()
    close = conn is None
    try:
        ensure_schema(db)
        now = int(now or time.time())
        since = now - int(window_days) * 86400
        rows = db.execute(
            "SELECT r.experiment_id, r.agent, o.run_id IS NOT NULL, o.adjudicated_verdict, "
            "COALESCE(o.failure_class,'') FROM runs r LEFT JOIN outcomes o ON o.run_id=r.run_id "
            "WHERE r.mode='offload' AND r.ts>=? AND r.experiment_id IS NOT NULL AND r.experiment_id!=''",
            (since,),
        ).fetchall()
        offload_runs = db.execute(
            "SELECT COUNT(*) FROM runs WHERE mode='offload' AND ts>=?", (since,)
        ).fetchone()[0]
        registered: set[str] = set()
        if _table_exists(db, "research_subject_experiments"):
            registered = {
                str(x[0]) for x in db.execute("SELECT exp_id FROM research_subject_experiments")
            }
        kinds: dict[str, dict] = {}
        rounds: set[str] = set()
        scored = passed = failed = infra = 0
        for exp_id, agent, has_outcome, verdict, failure_class in rows:
            rounds.add(str(exp_id))
            parts = str(exp_id).split(":")
            kind = parts[1] if len(parts) == 3 else "other"
            cell = kinds.setdefault(
                kind, {"runs": 0, "scored": 0, "pass": 0, "fail": 0, "infra": 0, "agents": {}}
            )
            cell["runs"] += 1
            cell["agents"][str(agent)] = cell["agents"].get(str(agent), 0) + 1
            if has_outcome:
                scored += 1
                cell["scored"] += 1
                if failure_class == "transient_infra":
                    infra += 1
                    cell["infra"] += 1
                elif str(verdict or "").upper() == "PASS":
                    passed += 1
                    cell["pass"] += 1
                elif str(verdict or "").upper() == "FAIL":
                    failed += 1
                    cell["fail"] += 1
        return {
            "window_days": int(window_days),
            "offload_runs": int(offload_runs),
            "bound_runs": len(rows),
            "rounds": len(rounds),
            "scored": scored,
            "pass": passed,
            "fail": failed,
            "infra": infra,
            "unscored": len(rows) - scored,
            "unregistered_rounds": sorted(r for r in rounds if r not in registered),
            "by_kind": kinds,
        }
    finally:
        if close:
            db.close()


def summary_for_report(window_days: int = 30) -> dict:
    """The periodic report's section: the rounds report, or the reason it could not be measured."""
    try:
        return rounds_report(window_days)
    except Exception as exc:  # the report must print the absence, never die on it
        return {"window_days": int(window_days), "error": f"{type(exc).__name__}: {exc}"}


def render_report_lines(section: dict) -> list[str]:
    if section.get("error"):
        return [f"ROUNDS: UNMEASURABLE — {section['error']}"]
    return [rounds_headline(section).strip()]


def rounds_headline(report: dict) -> str:
    """One line, both quantities, and a zero that says what would clear it."""
    w = report["window_days"]
    if not report["bound_runs"]:
        return (
            f"  ROUNDS ({w}d): none of {report['offload_runs']} offload runs carries a research round"
            " — nothing here is comparable evidence (bind with dispatcher.offload(research_round=...))"
        )
    kinds = ", ".join(
        f"{k} {v['runs']} runs/{v['scored']} scored" for k, v in sorted(report["by_kind"].items())
    )
    unreg = report["unregistered_rounds"]
    tail = f"; {len(unreg)} round id(s) unregistered" if unreg else ""
    return (
        f"  ROUNDS ({w}d): {report['rounds']} rounds over {report['bound_runs']} of "
        f"{report['offload_runs']} offload runs; scored {report['scored']} (PASS {report['pass']}, "
        f"FAIL {report['fail']}, infra {report['infra']}), unscored {report['unscored']}{tail} — {kinds}"
    )


def main(argv: list[str] | None = None) -> int:
    """CLI so the ISSUE FILER can record a linkage without importing this module.

    The filer is `file-agent-issue`, invoked by an agent in its own session; a subprocess call is
    the only seam it has. Without a caller `record_finding_issue` would be one more fully-built
    dormant feature, which is this project's dominant defect class, not a bug.
    """
    import argparse

    argv = sys.argv[1:] if argv is None else argv
    if "--selftest" in argv:
        _selftest()
        return 0
    parser = argparse.ArgumentParser(prog="research_subjects.py")
    sub = parser.add_subparsers(dest="cmd")
    filed = sub.add_parser("finding-filed", help="record that a round's finding became an issue")
    filed.add_argument("--round-id", required=True)
    filed.add_argument("--issue", required=True, help="owner/repo#N the finding became")
    filed.add_argument("--arm", required=True, help="the agent that produced the finding")
    filed.add_argument("--finding-ref", help="stable id of the finding inside the round")
    filed.add_argument(
        "--implementation-run-id",
        help="the run that delivered the issue, when it is already known (rarely, at filing time)",
    )
    impl = sub.add_parser(
        "finding-implemented",
        help="bind a filed finding to THE run that implemented it (drains ambiguity)",
    )
    impl.add_argument("--round-id", required=True)
    impl.add_argument("--issue", required=True, help="owner/repo#N the finding became")
    impl.add_argument("--run-id", required=True, help="the run that delivered that issue")
    impl.add_argument(
        "--closed-by-pr",
        help="owner/repo#N of the merged PR that closed the issue, when the run targeted the PR "
        "(the fleet's keepalive runs always do); requires --closure-source",
    )
    impl.add_argument(
        "--closure-source",
        choices=sorted(CLOSURE_SOURCES),
        help="where the issue->PR fact came from",
    )
    dur = sub.add_parser("round-durability", help="inherit downstream durability for a round")
    dur.add_argument("--round-id", required=True)
    dur.add_argument(
        "--apply-edges",
        action="store_true",
        help="write the linkage into influence_edges (default: read only)",
    )
    jd = sub.add_parser(
        "judge-durability",
        help="judge research arms' documents by whether their filed findings held up",
    )
    jd.add_argument("--round-id", help="judge one round (default: every round with an episode)")
    jd.add_argument(
        "--apply",
        action="store_true",
        help=f"write bindings and verdicts (default: read only; {RESEARCH_DURABILITY_SWITCH}=0 "
        "turns writing off)",
    )
    jd.add_argument("--json", action="store_true")
    rr = sub.add_parser(
        "rounds-report",
        help="round-bound offload evidence: bound runs AND scored runs, so silence cannot pass as patience",
    )
    rr.add_argument("--window-days", type=int, default=30)
    rr.add_argument("--json", action="store_true")
    rr.add_argument("--headline", action="store_true", help="one report line for the tick log")
    args = parser.parse_args(argv)
    if args.cmd == "judge-durability":
        verdict_report = judge_research_durability(round_id=args.round_id, apply=args.apply)
        print(
            json.dumps(verdict_report, sort_keys=True)
            if args.json
            else research_durability_headline(verdict_report)
        )
        return 0
    if args.cmd == "rounds-report":
        report = rounds_report(args.window_days)
        print(
            json.dumps(report, sort_keys=True)
            if args.json and not args.headline
            else rounds_headline(report)
        )
        return 0
    if args.cmd == "finding-filed":
        conn = feedback._conn()
        try:
            ensure_schema(conn)
            identity = round_identity(args.round_id, conn=conn)
            if identity is None:
                # FAIL LOUD, NOT SILENT. An unregistered round means the linkage would hang off no
                # subject and inherit nothing; saying so is the difference between a fixable
                # mistake and a fact that quietly never existed.
                print(
                    json.dumps(
                        {"recorded": False, "reason": f"no registered round {args.round_id}"}
                    )
                )
                return 1
            try:
                event_id = record_finding_issue(
                    args.round_id,
                    args.issue,
                    arm=args.arm,
                    identity=identity,
                    finding_ref=args.finding_ref,
                    implementation_run_id=args.implementation_run_id,
                    conn=conn,
                )
            except ValueError as exc:
                # A REFUSED ATTRIBUTION IS A RESULT, NOT A CRASH. The filer is a subprocess seam;
                # a named reason and a non-zero exit is what it can act on.
                print(json.dumps({"recorded": False, "reason": str(exc)}))
                return 1
        finally:
            conn.close()
        print(
            json.dumps(
                {
                    "recorded": True,
                    "event_id": event_id,
                    "round_id": args.round_id,
                    "issue": args.issue,
                    "arm": args.arm,
                }
            )
        )
        return 0
    if args.cmd == "finding-implemented":
        conn = feedback._conn()
        try:
            ensure_schema(conn)
            try:
                event_id = record_finding_implementation(
                    args.round_id,
                    args.issue,
                    args.run_id,
                    closed_by=args.closed_by_pr,
                    closure_source=args.closure_source,
                    conn=conn,
                )
            except ValueError as exc:
                print(json.dumps({"recorded": False, "reason": str(exc)}))
                return 1
        finally:
            conn.close()
        print(
            json.dumps(
                {
                    "recorded": True,
                    "event_id": event_id,
                    "round_id": args.round_id,
                    "issue": args.issue,
                    "implementation_run_id": args.run_id,
                }
            )
        )
        return 0
    if args.cmd == "round-durability":
        print(
            json.dumps(
                resolve_round_durability(args.round_id, apply_edges=args.apply_edges),
                indent=2,
                sort_keys=True,
            )
        )
        return 0
    print(json.dumps(summary(), indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
