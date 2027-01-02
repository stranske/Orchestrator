#!/usr/bin/env python3
"""feedback.py — the orchestrator's LEARNING STORE (the long-term feedback loop's spine).

The orchestrator only gets better if every decision and its consequences are RETAINED and
re-examined as the dataset grows — not processed once and forgotten. This is that store.

Three data planes, joined by run_id / PR (design doc: PR #2350):
  1. DECISIONS  — what the orchestrator chose, and why (table `runs`).
  2. EXECUTION  — cost/tokens/latency + trace refs, pulled from LangSmith (tables `costs`,
                  `execution_traces`).
  3. OUTCOME    — did it succeed *to the user's goal* (table `outcomes`): the AC-anchored
                  verifier verdict (adjudicated), merged?, and — the un-gameable part —
                  DURABILITY, updated DAYS LATER (reverted / reworked / reopened / broke).
Plus `route_weights` (versioned learned priors → posteriors, so changes to the orchestrator
are catalogued and their effect attributable) and `evaluations` (the A/B/C/D cross-eval
matrix) and `human_calibration` (periodic human ground-truth that re-anchors the proxy).

LEARNING: `relearn()` does a Beta-Binomial prior→posterior update per (task_type, agent):
the hand-set route table is the PRIOR; accumulating verified-durable outcomes move the
posterior; with little data the prior dominates, as the dataset develops evidence wins.
Routing score = posterior_success / cost_per_success (capacity-per-verified-success).

SQLite at ~/.codex/orchestrator/feedback/orchestrator.db. `--selftest` runs offline.
"""

from __future__ import annotations

import functools
import hashlib
import inspect
import json
import math
import os
import re
import sqlite3
import sys
import threading
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Callable
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import execution_profiles
import paths
import utc_epoch

ORCH = Path(__file__).resolve().parent
# The live SQLite store stays on LOCAL disk — Dropbox can corrupt a DB written mid-sync. The CODE lives
# in Code/Orchestrator (Dropbox); snapshot_json() writes a reviewable copy of the dataset INTO the project.
LOCAL_RUNTIME = Path(os.environ.get("ORCH_LOCAL_RUNTIME", Path.home() / ".codex" / "orchestrator"))
# Named once, for the same two consumers as `capabilities.LEDGER_PATH_ENV`.
DB_PATH_ENV = "ORCH_FEEDBACK_DB"
DB_PATH = Path(os.environ.get(DB_PATH_ENV, LOCAL_RUNTIME / "feedback" / "orchestrator.db"))

# Instrumented built-in paths, independently of compiled target selection:
# dispatcher._exercised_capability_ids, record_role_run (proposal + backend),
# exp_abcd.prepare_arms/promotion, keepalive_supervisor and this store's selftest.
# A routed/compiled capability is deliberately absent: it needs a consumption receipt.
# repo-playbook (2026-12-11): dispatcher.plan_dispatch tags a run with it only when the brief it
# sends carries the playbook block, so the run itself is the receipt; a held brief stays untagged.
# Tagged since #1701, but absent here, so 7 carried dispatches in 28 h left no edge.
RECORD_RUN_INSTRUMENTED_CAPABILITIES = frozenset(
    {
        "agy-runtime-isolation",
        "repo-playbook",
        "thompson-hybrid-routing",
        "testgen-lane",
        "codemod-campaign",
        # Its launches (the daily slot and the campaign trial's range half) carry its id; without an
        # edge its row could never read acted_on (2026-12-13).
        "range-lane-rollout",
        "cross-repo-coordination",
        "role-triage",
        "role-prompt",
        "role-redirect",
        "role-decomposer",
        "role-adjudicator",
        "offload",
        "abcd-experiment",
        "live-keepalive-supervisor",
        "feedback-store",
        "adversarial-review",
    }
)


def resolve_db_path(explicit: Path | None = None, state_dir: Path | None = None) -> Path:
    """Resolve the shared Brain path without opening or migrating the store.

    Explicit DB selection wins over the environment, then runtime selection wins
    over a caller's state-directory fallback and ORCH_STATE_DIR. With no overrides, use DB_PATH so
    in-process callers can still select a private store.
    """
    if explicit is not None:
        selected = explicit
    elif os.environ.get(DB_PATH_ENV):
        selected = Path(os.environ[DB_PATH_ENV])
    elif os.environ.get("ORCH_LOCAL_RUNTIME"):
        selected = Path(os.environ["ORCH_LOCAL_RUNTIME"]) / "feedback" / "orchestrator.db"
    elif state_dir is not None:
        selected = state_dir / "feedback" / "orchestrator.db"
    elif os.environ.get("ORCH_STATE_DIR"):
        selected = Path(os.environ["ORCH_STATE_DIR"]) / "feedback" / "orchestrator.db"
    else:
        selected = DB_PATH
    return selected.expanduser().resolve()


# Bind the learner at import through the same instance resolver used by readers.
# _conn keeps DB_PATH so existing in-process private-store monkeypatches still work.
# Preserve the legacy spelling of explicit private-copy paths (e.g. /tmp aliases).
DB_PATH = DB_PATH.expanduser() if os.environ.get(DB_PATH_ENV) else resolve_db_path()


# FEEDBACK JOURNAL (2026-11-25). A hosted controller seat (GitHub Actions, stranske/lanes) starts with an empty
# Brain, so the runs, outcomes and role runs its lane rounds record would die with the runner: a hosted opener's
# `remote:` start row never reached the Mac, and keepalive_outcomes joins keepalive results to exactly that row.
# With ORCH_FEEDBACK_JOURNAL set to a file, every top-level call of a writer below is appended to it as JSON
# after it succeeds; `feedback.py journal-replay FILE` makes the same calls against this host's store (the
# writers read the existing rows themselves, so a replay merges instead of overwriting), and
# `feedback.py journal-coverage FILE` replays into an empty store and compares it with this one table by table,
# so a table whose ROW COUNT differs is printed instead of lost (it compares counts, not row content).
# `ts`/`timestamp` are fixed at the original call, and a replay runs each call under a clock frozen at the
# call's journaled time (_frozen_clock), so every default a writer takes from the clock (pulled_ts, recorded_ts,
# completed_ts, a time_ns-derived identity) comes out as it did on the runner, and a second replay of the same
# call derives the same identity. Applied lines are recorded in `journal_applied`, so a retried replay skips
# them instead of writing old values over newer local ones. Completion payloads are journaled with sensitive
# fields and secret-shaped values replaced by stand-ins the sanitizer redacts the same way, so the journal (which
# travels through the lanes repo's git history) never holds what the Brain would not.
# Unset (every local seat), the writers behave exactly as before.
JOURNAL_ENV = "ORCH_FEEDBACK_JOURNAL"
_JOURNAL_TIME_PARAMS = ("ts", "timestamp")
_JOURNAL_APPLIED_TABLE = "journal_applied"
_JOURNAL_REDACTED = "[redacted in journal]"
# Still matches SECRET_VALUE_RE, so the completion sanitizer redacts it exactly as it redacted the original.
_JOURNAL_SECRET_STANDIN = "sk-redacted-in-journal"
_JOURNALED: dict[str, Callable] = {}
_journal_state = threading.local()
_real_time = time
# Writers that generate their identity when the caller omits it: the journal records the identity the original
# call returned, so a replay writes the runner's event instead of deriving another one.
_JOURNAL_RESULT_IDENTITY = {"record_role_selector_event": ("role_run_id", "run_id")}


class _JournalClock:
    """The `time` module as the writers see it once this process journals or replays: a thread inside a journaled
    call (or its replay) reads that call's frozen time; every other thread, and every other moment, reads the real
    clock. Per thread, so overlapping calls in threads (sync-core uses them) never see each other's time.
    """

    def time(self) -> float:
        at = getattr(_journal_state, "clock_at", None)
        return _real_time.time() if at is None else at

    def time_ns(self) -> int:
        at = getattr(_journal_state, "clock_at", None)
        return _real_time.time_ns() if at is None else int(at * 1_000_000_000)

    def __getattr__(self, name):
        return getattr(_real_time, name)


_journal_clock = _JournalClock()


@contextmanager
def _frozen_clock(at: float):
    """Freeze this thread's clock at `at` for the block (installs _JournalClock as `time` on first use)."""
    global time
    time = cast(Any, _journal_clock)
    prior = getattr(_journal_state, "clock_at", None)
    _journal_state.clock_at = float(at)
    try:
        yield
    finally:
        _journal_state.clock_at = prior


def _journal_encode(value):
    """json.dumps fallback: sets (which the completion sanitizer accepts) become sorted lists."""
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def _journal_scrub(value, *, keys: bool):
    """Secret-shaped strings become a stand-in; with `keys`, a sensitive-named field's value is dropped, as the
    completion sanitizer drops it."""
    if isinstance(value, str):
        return _JOURNAL_SECRET_STANDIN if SECRET_VALUE_RE.search(value) else value
    if isinstance(value, dict):
        return {
            k: (
                _JOURNAL_REDACTED
                if keys and SENSITIVE_COMPLETION_FIELD_RE.search(str(k))
                else _journal_scrub(v, keys=keys)
            )
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return [_journal_scrub(v, keys=keys) for v in items]
    return value


_JOURNAL_HASH_RE = re.compile(r"(?:sha256:)?[a-fA-F0-9]{64}")
_JOURNAL_ARTIFACT_KEYS = {"artifact_id", "kind", "content_hash", "ref_class"}


def _journal_scrub_artifact_refs(value):
    """artifact_refs as the journal may hold it: the sanitizer drops a row's keys outside its allowed set (so their
    values are dropped here) and keeps only the hash of a plain-text content_hash (so the hash is journaled).
    """
    if not isinstance(value, (list, tuple)):
        value = [value]  # the sanitizer reads a single ref (dict or scalar) as a one-row list
    rows = []
    for row in value:
        if not isinstance(row, dict):  # the sanitizer keeps only its hash
            rows.append({"artifact_id": _completion_hash(row), "kind": "reference"})
            continue
        clean = {}
        for key, item in row.items():
            if key not in _JOURNAL_ARTIFACT_KEYS:
                clean[key] = _JOURNAL_REDACTED
            elif key == "content_hash" and item not in (None, ""):
                text = str(item)
                clean[key] = text if _JOURNAL_HASH_RE.fullmatch(text) else _completion_hash(text)
            else:
                clean[key] = _journal_identifier(item)
        rows.append(clean)
    return rows


def _journal_scrub_payload(payload):
    """A completion payload as the journal may hold it: nothing the Brain would not hold, and a replay through the
    sanitizer stores the same row. Top-level fields outside COMPLETION_PAYLOAD_FIELDS and nested sensitive-named
    fields are dropped by the sanitizer, so their values are dropped here; result_hashes and artifact_refs keep
    only hashes of plain text, so the journal holds those hashes (the sanitizer keeps a hash-shaped value as is).
    result.*_hash and verification.result_hashes likewise. On a journaling seat the writer receives this payload
    too (_journal_call), so the runner's row and the replayed row are made from the same input.
    """
    if not isinstance(payload, dict):
        return payload
    clean = {}
    for key, value in payload.items():
        name = str(key)
        if (
            name not in COMPLETION_PAYLOAD_FIELDS
        ):  # rejected (or redacted) by name; its value is never stored
            clean[key] = _JOURNAL_REDACTED
        elif name == "artifact_refs":
            clean[key] = _journal_scrub_artifact_refs(value)
        elif name == "result_hashes":
            if isinstance(value, (set, frozenset)):
                items = sorted(value, key=str)
            elif isinstance(value, (list, tuple)):
                items = list(value)
            else:
                items = [value]  # the sanitizer reads a scalar as a one-item list
            clean[key] = [_journal_hashed(i) for i in items]
        elif name in _JOURNAL_IDENTIFIER_LISTS:
            if isinstance(value, (set, frozenset)):
                items = sorted(value, key=str)
            elif isinstance(value, (list, tuple)):
                items = list(value)
            else:
                items = [value]
            clean[key] = [_journal_identifier(i) for i in items]
        elif name in COMPLETION_NESTED_FIELDS and isinstance(value, dict):
            allowed = COMPLETION_NESTED_FIELDS[name]
            clean[key] = {
                k: (
                    _JOURNAL_REDACTED  # an unknown nested key rejects the field: its value is never stored
                    if k not in allowed
                    else (
                        _journal_hashed(v)
                        if name == "result" and k in _JOURNAL_RESULT_HASH_KEYS and v
                        else (
                            _journal_scrub_result_hashes(v)
                            if name == "verification" and k == "result_hashes"
                            else _journal_scrub(v, keys=True)
                        )
                    )
                )
                for k, v in value.items()
            }
        elif (
            name in COMPLETION_NESTED_FIELDS
        ):  # not a dict: rejected as invalid_object, value never stored
            clean[key] = _JOURNAL_REDACTED
        elif name == "retry_sequence":
            if not isinstance(value, (list, tuple)):
                value = [value]  # the sanitizer reads a single row as a one-row list
            clean[key] = [
                (
                    {
                        k: (
                            _JOURNAL_REDACTED
                            if k not in COMPLETION_RETRY_FIELDS
                            else _journal_scrub(v, keys=True)
                        )
                        for k, v in row.items()
                    }
                    if isinstance(row, dict)
                    else _JOURNAL_REDACTED  # a non-dict row is rejected as invalid_object, never stored
                )
                for row in value
            ]
        else:
            clean[key] = _journal_scrub(value, keys=True)
    return clean


_JOURNAL_RESULT_HASH_KEYS = ("trace_key_hash", "proposal_hash", "notes_hash", "version_hash")
_JOURNAL_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_.:/#@+-]{1,192}")
# Payload lists whose items the sanitizer keeps only as identifiers (_safe_identifier hashes anything else).
_JOURNAL_IDENTIFIER_LISTS = {
    "changed_path_classes",
    "command_ids",
    "test_ids",
    "capability_ids",
    "role_ids",
    "skill_ids",
    "workflow_ids",
    "acceptance_gate_ids",
    "root_cause_ids",
    "panel_ids",
}


def _journal_identifier(value):
    """An identifier as the Brain keeps it: secret-shaped -> the stand-in (redacted), prose -> its hash."""
    if value in (None, "") or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    if SECRET_VALUE_RE.search(text):
        return _JOURNAL_SECRET_STANDIN
    text = text.strip()
    return text if _JOURNAL_IDENTIFIER_RE.fullmatch(text) else _completion_hash(text)


def _journal_hashed(value) -> str:
    text = str(value or "")
    return text if _JOURNAL_HASH_RE.fullmatch(text) else _completion_hash(value)


def _journal_hash_strings(value, *, top: bool = True):
    """Every non-empty string at any depth replaced by its hash, nested dict keys included (only the top level's
    keys are kept: they are the field names the sanitizer checks)."""
    if isinstance(value, str):
        return _journal_hashed(value) if value else value
    if isinstance(value, dict):
        return {
            (
                k if top or not isinstance(k, str) or not k else _journal_hashed(k)
            ): _journal_hash_strings(v, top=False)
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else value
        return [_journal_hash_strings(v, top=False) for v in items]
    return value


def _journal_scrub_result_hashes(value):
    """verification.result_hashes keeps only hashes: a dict's values are hashed, anything else becomes the
    single-entry dict the sanitizer would store."""
    if isinstance(value, dict):
        return {_journal_identifier(k): _journal_hashed(v) for k, v in value.items()}
    return {"result": _completion_hash(value)}


def _journal_call(
    fn: Callable, sig: inspect.Signature, args: tuple, kwargs: dict
) -> tuple[inspect.BoundArguments, str]:
    """The bound call (time parameters fixed) and its journal line (an `unserializable` line replays as a
    rejection)."""
    bound = sig.bind(*args, **kwargs)
    for name in _JOURNAL_TIME_PARAMS:
        if name in sig.parameters and bound.arguments.get(name) is None:
            bound.arguments[name] = int(time.time())
    call: dict = {}
    for name, value in bound.arguments.items():
        kind = sig.parameters[name].kind
        if kind is inspect.Parameter.VAR_KEYWORD:
            call.update(value)
        elif kind is inspect.Parameter.VAR_POSITIONAL:
            call[f"*{name}"] = list(value)
        elif name not in {"conn", "lock_timeout_s", "lock_deadline"}:
            call[name] = value
    if fn.__name__ == "record_influence_edge" and (bound.arguments.get("kwargs") or {}).get(
        "metadata"
    ):
        # The Brain keeps only a hash of the sanitized metadata; the writer gets the journal's copy too.
        scrubbed = _journal_scrub_payload({"result": bound.arguments["kwargs"]["metadata"]})[
            "result"
        ]
        # Only its hash is stored, so no text value, at any depth, need travel either.
        scrubbed = _journal_hash_strings(scrubbed)
        bound.arguments["kwargs"]["metadata"] = call["metadata"] = scrubbed
    if fn.__name__ == "record_completion_event" and "payload" in bound.arguments:
        # The writer gets the journal's payload too, so the runner's row and the replayed row come from the same
        # input: same set order, same pre-hashed values, nothing the journal holds that the Brain would not.
        bound.arguments["payload"] = call["payload"] = _journal_scrub_payload(
            bound.arguments["payload"]
        )
    entry = {"fn": fn.__name__, "at": time.time(), "args": call}
    try:
        line = json.dumps(entry, sort_keys=True, default=_journal_encode)
    except (TypeError, ValueError) as exc:
        line = json.dumps({"fn": fn.__name__, "at": entry["at"], "unserializable": str(exc)[:300]})
    return bound, line


def _journaled(fn: Callable) -> Callable:
    sig = inspect.signature(fn)
    _JOURNALED[fn.__name__] = fn

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        path = os.environ.get(JOURNAL_ENV)
        depth = getattr(_journal_state, "depth", 0)
        if not path or depth:
            return fn(*args, **kwargs)
        bound, line = _journal_call(fn, sig, args, kwargs)
        _journal_state.depth = depth + 1
        # The original call runs under the same frozen clock its replay will, so every clock default it writes
        # (pulled_ts, recorded_ts, a time_ns identity) is the value the Mac's replay writes.
        try:
            with _frozen_clock(json.loads(line)["at"]):
                result = fn(*bound.args, **bound.kwargs)
        finally:
            _journal_state.depth = depth
        if bound.arguments.get("conn") is not None:
            # Part of the caller's open transaction (ingest_profile_trial), which may still roll back: not
            # journaled, so a replay never commits a row that never was; journal-coverage names its table only
            # when the write changed that table's row count.
            return result
        param, key = _JOURNAL_RESULT_IDENTITY.get(fn.__name__, (None, None))
        if param and isinstance(result, dict) and result.get(key):
            entry = json.loads(line)
            if "args" in entry and not entry["args"].get(param):
                entry["args"][param] = result[key]
                line = json.dumps(entry, sort_keys=True)
        journal = Path(path)
        journal.parent.mkdir(parents=True, exist_ok=True)
        with journal.open("a") as fh:
            fh.write(line + "\n")
        return result

    return wrapper


def replay_journal(path: Path) -> dict:
    """Make every journaled call in `path` against this process's store. A line that fails is returned with its
    error (and counted) instead of stopping the file, so one bad line can never hold the rest back.
    """
    replayed, skipped, errors = 0, 0, []
    name = Path(
        path
    ).name  # hosted journals are named <run id>-<attempt>-<epoch>.jsonl, unique per pass
    with closing(_conn()) as c:
        c.execute(
            f"CREATE TABLE IF NOT EXISTS {_JOURNAL_APPLIED_TABLE} "
            "(file TEXT NOT NULL, line INTEGER NOT NULL, applied_ts INTEGER NOT NULL, PRIMARY KEY (file, line))"
        )
        c.commit()
        applied = {
            r[0]
            for r in c.execute(f"SELECT line FROM {_JOURNAL_APPLIED_TABLE} WHERE file=?", (name,))
        }
    _journal_state.depth = (
        getattr(_journal_state, "depth", 0) + 1
    )  # a replay is never journaled again
    try:
        for number, line in enumerate(Path(path).read_text().splitlines(), 1):
            if not line.strip():
                continue
            if number in applied:
                skipped += 1
                continue
            try:
                entry = json.loads(line)
                if "unserializable" in entry:
                    raise ValueError(
                        f"journaled call was not serializable: {entry['unserializable']}"
                    )
                with _frozen_clock(entry.get("at") or _real_time.time()):
                    _JOURNALED[entry["fn"]](**entry["args"])
                with closing(_conn()) as c:
                    c.execute(
                        f"INSERT OR IGNORE INTO {_JOURNAL_APPLIED_TABLE} VALUES (?, ?, ?)",
                        (name, number, int(_real_time.time())),
                    )
                    c.commit()
                replayed += 1
            except Exception as exc:  # noqa: BLE001 - reported per line, never raised
                errors.append(
                    {
                        "line": number,
                        "entry": line[:4000],
                        "error": f"{type(exc).__name__}: {exc}"[:300],
                    }
                )
    finally:
        _journal_state.depth -= 1
    return {
        "file": str(path),
        "replayed": replayed,
        "skipped": skipped,
        "rejected": len(errors),
        "errors": errors,
    }


def _table_counts(db: Path) -> dict[str, int]:
    if not Path(db).exists():
        return {}
    with closing(
        sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    ) as c:
        names = [r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        return {n: c.execute(f'SELECT COUNT(*) FROM "{n}"').fetchone()[0] for n in names}


def journal_coverage(path: Path, scratch: Path) -> dict:
    """Replay `path` into an empty store under `scratch` and compare row counts with this store, table by table.
    A table whose count differs was written outside the journaled writers (or rejected on replay) and is listed.
    Equal counts do not prove equal content: an unjournaled update that changes a row without adding one is not
    detected."""
    global DB_PATH
    actual = _table_counts(DB_PATH)
    original = DB_PATH
    DB_PATH = Path(scratch) / "journal-replay.db"
    try:
        _conn().close()  # the same schema and seeds an empty store starts with
        report = replay_journal(path)
        replayed = _table_counts(DB_PATH)
    finally:
        DB_PATH = original
    differ = {
        t: {"store": actual.get(t, 0), "journal": replayed.get(t, 0)}
        for t in sorted(set(actual) | set(replayed))
        if t != _JOURNAL_APPLIED_TABLE and actual.get(t, 0) != replayed.get(t, 0)
    }
    return {**report, "tables": len(set(actual) | set(replayed)), "uncovered": differ}


# `agent_switches` holds two kinds of switch (2026-09-23): `source='label'` rows come from a PR's
# `agent:*` label timeline, `source='policy'` rows from the keepalive state marker's delegation_log
# (the delegation policy never relabels, so its switches are invisible to the timeline) and carry the
# entry's `delegation_source`. The two can share a second on one PR, so `source` is part of the key.
# ONE definition, consumed by SCHEMA for a new Brain and by _widen_agent_switches for an existing
# one, so the migrated table and the fresh table cannot drift apart.
AGENT_SWITCHES_COLUMNS = """
  pr_ref TEXT NOT NULL, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL, switched_ts INTEGER NOT NULL,
  auto_label INTEGER NOT NULL DEFAULT 0, commits_before INTEGER, commits_after INTEGER,
  merged INTEGER, durability TEXT, recorded_ts INTEGER NOT NULL,
  source TEXT NOT NULL DEFAULT 'label', delegation_source TEXT,
  PRIMARY KEY (pr_ref, switched_ts, source)
"""

PROFILE_TRIAL_INGESTS_TABLE = (
    "CREATE TABLE IF NOT EXISTS profile_trial_ingests "
    "(trial_id TEXT PRIMARY KEY, applied_ts INTEGER NOT NULL)"
)


SCHEMA = (
    """
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, ts INTEGER, target TEXT, task_type TEXT,
  agent TEXT, mode TEXT, reasoning_level TEXT, model TEXT,
  decomposition TEXT, rationale TEXT, pr_number INTEGER, experiment_id TEXT,
  source TEXT, assignment TEXT, work_type TEXT, role_name TEXT,
  routing_metadata TEXT
);
CREATE TABLE IF NOT EXISTS outcomes (
  run_id TEXT PRIMARY KEY, verifier_verdict TEXT, adjudicated_verdict TEXT,
  merged INTEGER, ci_status TEXT,
  durability TEXT DEFAULT 'pending',   -- pending|durable|reverted|reworked|reopened|broke_later
  durability_checked_ts INTEGER, notes TEXT, influenced_by_run_id TEXT
);
CREATE TABLE IF NOT EXISTS costs (
  run_id TEXT PRIMARY KEY, tokens_in INTEGER, tokens_out INTEGER,
  cost_usd REAL, latency_s REAL, source TEXT, pulled_ts INTEGER
);
CREATE TABLE IF NOT EXISTS muse_subscription_usage (
  run_id TEXT PRIMARY KEY,
  measurement_kind TEXT NOT NULL,
  muse_invocation_count INTEGER NOT NULL,
  muse_window_id TEXT NOT NULL,
  muse_window_start_ts INTEGER NOT NULL,
  muse_window_end_ts INTEGER NOT NULL,
  muse_observed_start_ts INTEGER NOT NULL,
  muse_observed_end_ts INTEGER NOT NULL,
  muse_wall_seconds REAL NOT NULL,
  muse_raw_exit_codes TEXT NOT NULL,
  recorded_ts INTEGER NOT NULL,
  FOREIGN KEY(run_id) REFERENCES runs(run_id)
);
CREATE TABLE IF NOT EXISTS execution_traces (
  trace_key TEXT PRIMARY KEY, run_id TEXT, trace_id TEXT, trace_url TEXT,
  provider TEXT, model TEXT, operation TEXT, status TEXT,
  latency_s REAL, cost_usd REAL, source TEXT, raw_ref TEXT, pulled_ts INTEGER
);
CREATE TABLE IF NOT EXISTS execution_attempts (
  attempt_id TEXT PRIMARY KEY, run_id TEXT, attempt_ordinal INTEGER DEFAULT 1,
  operation_role TEXT NOT NULL DEFAULT 'unknown', profile_id TEXT,
  requested_provider TEXT, requested_model TEXT,
  selected_model TEXT, reported_model TEXT,
  resolved_provider TEXT, resolved_model TEXT, fallback_reason TEXT,
  runner_version TEXT, cli_version TEXT,
  status TEXT, tokens_in INTEGER, tokens_out INTEGER,
  latency_s REAL, cost_usd REAL, trace_key TEXT, source TEXT, raw_ref TEXT,
  started_ts INTEGER, completed_ts INTEGER, recorded_ts INTEGER
);
-- Safe, versioned method evidence.  This extends the Brain's run/attempt/outcome
-- planes; it is intentionally not a second feature or telemetry registry.
CREATE TABLE IF NOT EXISTS completion_events (
  event_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL,
  run_id TEXT NOT NULL, attempt_id TEXT,
  capability_id TEXT, capability_version_id TEXT,
  event_type TEXT NOT NULL, phase TEXT NOT NULL, producer TEXT NOT NULL,
  status TEXT, validation_status TEXT NOT NULL DEFAULT 'accepted',
  payload_json TEXT NOT NULL, content_hash TEXT NOT NULL,
  redaction_count INTEGER NOT NULL DEFAULT 0,
  created_ts INTEGER NOT NULL, updated_ts INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS influence_edges (
  edge_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL,
  source_event_id TEXT, source_run_id TEXT,
  target_event_id TEXT, target_run_id TEXT NOT NULL,
  capability_id TEXT, capability_version_id TEXT,
  influence_type TEXT NOT NULL, influence_id TEXT NOT NULL,
  accepted INTEGER NOT NULL, counterfactual INTEGER NOT NULL DEFAULT 0,
  acceptance_gate_id TEXT,
  outcome_verdict TEXT, merged INTEGER, durability TEXT,
  created_ts INTEGER NOT NULL, propagated_ts INTEGER,
  metadata_hash TEXT NOT NULL
);
"""
    + f"CREATE TABLE IF NOT EXISTS agent_switches ({AGENT_SWITCHES_COLUMNS});"
    + """
CREATE TABLE IF NOT EXISTS route_weights (
  version INTEGER, ts INTEGER, task_type TEXT, agent TEXT,
  prior REAL, posterior REAL, n_obs INTEGER, success_rate REAL,
  cost_per_success REAL, score REAL, rationale TEXT, win_start INTEGER, win_end INTEGER,
  PRIMARY KEY (version, task_type, agent)
);
CREATE TABLE IF NOT EXISTS evaluations (
  experiment_id TEXT, implementer TEXT, evaluator TEXT,
  score REAL, rank INTEGER, verdict TEXT, ts INTEGER,
  PRIMARY KEY (experiment_id, implementer, evaluator)
);
CREATE TABLE IF NOT EXISTS review_rounds (
  run_id TEXT NOT NULL, pr TEXT NOT NULL, round INTEGER NOT NULL,
  verdict TEXT NOT NULL, reviewer_agent TEXT NOT NULL, first_pass INTEGER NOT NULL DEFAULT 0,
  recorded_ts INTEGER NOT NULL, head_sha TEXT, PRIMARY KEY (run_id, round)
);
-- Additive causal evaluation identity.  The legacy table remains the agent-level
-- compatibility/learning projection; v2 retains the exact arm, member, profile,
-- and evaluator attempt that produced the observation.
CREATE TABLE IF NOT EXISTS evaluations_v2 (
  experiment_id TEXT,
  implementer_arm_id TEXT, implementer_member_id TEXT,
  implementer_profile_id TEXT, implementation_agent TEXT,
  evaluator_id TEXT, evaluator_arm_id TEXT, evaluator_profile_id TEXT,
  evaluator_agent TEXT,
  score REAL, rank INTEGER, verdict TEXT, ts INTEGER,
  PRIMARY KEY (experiment_id, implementer_member_id, evaluator_id)
);
CREATE TABLE IF NOT EXISTS human_calibration (
  ts INTEGER, ref TEXT, human_verdict TEXT, note TEXT
);
-- GROWTH layer: the evaluation process itself learns what data it lacked.
CREATE TABLE IF NOT EXISTS evidence_gaps (        -- "what would have let me judge better?"
  ts INTEGER, ref TEXT, evaluator TEXT, gap TEXT, status TEXT DEFAULT 'open'
);
CREATE TABLE IF NOT EXISTS evidence_types (       -- versioned registry of what we capture; prunable
  name TEXT PRIMARY KEY, added_ts INTEGER, influence INTEGER DEFAULT 0,
  status TEXT DEFAULT 'active', rationale TEXT
);
-- item 16f (2026-07-08): per-run CLI resume identifiers, harvested from run logs at reconcile
-- time. A crash / quota cutoff / kill can then RESUME the session mid-task (claude --resume,
-- codex exec resume, ...) instead of re-dispatching cold — the durable-execution lesson from the
-- audit's R1/R2 field survey, translated to CLI fleets.
CREATE TABLE IF NOT EXISTS resume_tokens (
  run_id TEXT PRIMARY KEY, agent TEXT, kind TEXT, token TEXT,
  cwd TEXT, captured_ts INTEGER
);
-- item 16h (2026-07-08): interrupt-as-data owner questions. Agents record a product-level
-- question WITH a default and KEEP WORKING with that default (never pause/burn quota waiting);
-- unanswered questions auto-ratify their default at expiry (owner constraint: nothing may
-- accumulate a backlog). Answers feed future dispatch prompts for the same repo/target.
CREATE TABLE IF NOT EXISTS owner_questions (
  question_id TEXT PRIMARY KEY, ts INTEGER, run_id TEXT, target TEXT, repo TEXT,
  question TEXT, default_action TEXT, options TEXT,
  expires_ts INTEGER, status TEXT DEFAULT 'open',   -- open|informational|answered|expired_default|settled|duplicate
  answer TEXT, answered_ts INTEGER,
  settled_evidence TEXT, duplicate_of TEXT
);
-- 2026-12-13: what happened to an owner question between being raised and being decided. 9 of 129
-- questions had ever been answered, each by the interactive session that raised it; nothing put an
-- open question in front of the owner where AskUserQuestion works. The session-start surface
-- (`feedback.py questions --session-start`, a Claude SessionStart hook) lists a few open questions
-- to an attended top-level session. `surfaced`: listed to that session (one row per question and
-- session). `deferred`: the owner saw it and did not decide, so the default stands and it is not
-- listed again. An answer is not an event here: it lives on the question row. `still_open`: 1 when
-- confirmed still open when shown, 0 when not open/settled when shown, NULL when unknown/unchecked.
CREATE TABLE IF NOT EXISTS owner_question_events (
  question_id TEXT NOT NULL, event TEXT NOT NULL, session TEXT NOT NULL DEFAULT '',
  occurrence_ts INTEGER NOT NULL, ts INTEGER NOT NULL, still_open INTEGER,
  PRIMARY KEY (question_id, event, session, occurrence_ts)
);
-- 2026-12-25 (issue #2110): read-only two-model settlement checks for open owner questions.
-- Each verdict records the checking model, verdict (`settled` | `open` | `unclear` | `error`),
-- evidence string and validated kind (`merged_pr` | `closed_issue` | `commit` |
-- `recorded_decision`), and check timestamp. Closing a question as settled requires two distinct
-- models both returning `settled` with concrete evidence.
CREATE TABLE IF NOT EXISTS owner_question_checks (
  question_id TEXT NOT NULL, model TEXT NOT NULL, verdict TEXT NOT NULL,
  evidence TEXT, evidence_kind TEXT, checked_ts INTEGER NOT NULL,
  PRIMARY KEY (question_id, model, checked_ts)
);
-- 2026-10-04: the branches a LOCAL run pushed from its own worktree inside its own window, read
-- from git's reflogs when the run completes (pushed_branches.py) and walked first by local outcome
-- ingest. No row: nothing was attempted. status 'unreadable': the read failed, `reason` says why.
-- status 'read' with branches_json '[]': a measured zero. branches_json is a list of
-- {"branch", "sha", "pushed_ts"}, latest push first.
CREATE TABLE IF NOT EXISTS run_pushes (
  run_id TEXT PRIMARY KEY, status TEXT NOT NULL, reason TEXT, workspace TEXT,
  window_start INTEGER NOT NULL, window_end INTEGER NOT NULL,
  branches_json TEXT NOT NULL, recorded_ts INTEGER NOT NULL
);
-- 2026-12-23 (owner decision): what the test-generation gate (testgen_gate.py) saved for a LOCAL testgen
-- run, read from the run's worktree when it completes. status 'none' is a measured zero (the run never
-- ran the gate); 'unreadable': the worktree could not be read. results_json: every verdict, oldest first.
CREATE TABLE IF NOT EXISTS testgen_gate_runs (
  run_id TEXT PRIMARY KEY, status TEXT NOT NULL, results_json TEXT NOT NULL, recorded_ts INTEGER NOT NULL
);
-- 2026-11-27 (P3 part B): the decision a REVIEW offload run made and the change it was about, so the
-- run can be graded by what became of that change (review_outcomes.py). One row per run; the writer
-- reads it from the producer's own structured record (the closer's ledger key `repo#issue@pr` and
-- the judgement it stored with the run's id), never from prose. `review_of` is `owner/repo#PR`.
CREATE TABLE IF NOT EXISTS review_decisions (
  run_id TEXT PRIMARY KEY, producer TEXT NOT NULL, subject_id TEXT NOT NULL,
  review_of TEXT NOT NULL, decision TEXT NOT NULL, judged_ts INTEGER, recorded_ts INTEGER NOT NULL
);
-- 2026-12-09 (owner decision "Paired trial"): the codemod-campaign paired trial (campaign_trial.py).
-- A member is one repo's issue of a detected fleet campaign and its randomised arm (range | usual),
-- written ONCE (INSERT OR IGNORE). Events are append-only: dispatched, dispatch_failed,
-- dispatch_blocked, dispatch_unknown, range_stalled, released, trial_disabled; a row whose detail
-- carries {"corrects": {"event", "ts"}} supersedes the row it names for every reader
-- (campaign_trial.effective_events), never by rewriting it. campaign_trial_screens records every
-- applied screen() pass so monitors can distinguish an uncalled detector from zero campaigns.
-- campaign_trial.MEMBERS_DDL / EVENTS_DDL / SCREENS_DDL are the same DDL.
CREATE TABLE IF NOT EXISTS campaign_trial_members (
  campaign_id TEXT NOT NULL, target TEXT NOT NULL, arm TEXT NOT NULL, title_key TEXT NOT NULL,
  title TEXT NOT NULL, first_ts INTEGER NOT NULL, filed_ts INTEGER NOT NULL, seed TEXT NOT NULL,
  assigned_ts INTEGER NOT NULL, PRIMARY KEY (campaign_id, target)
);
CREATE TABLE IF NOT EXISTS campaign_trial_events (
  campaign_id TEXT NOT NULL, target TEXT NOT NULL, event TEXT NOT NULL, ts INTEGER NOT NULL,
  detail TEXT
);
CREATE TABLE IF NOT EXISTS campaign_trial_screens (
  ts INTEGER NOT NULL, enabled INTEGER NOT NULL, candidates INTEGER NOT NULL,
  detected INTEGER NOT NULL
);
"""
    + PROFILE_TRIAL_INGESTS_TABLE
    + ";"
)

# Effort sensitivity for the quality-weighted score. Multipliers are exponential so zero cost/tokens/latency
# remain the best case (1.0) and sparse telemetry degrades gracefully. Dollar cost is stored separately in
# route_weights.cost_per_success for backward-compatible reporting; token/latency inputs are retained in the
# route_weights rationale.
LAMBDA_COST = 0.15
LAMBDA_TOKEN_MTOK = 0.03
LAMBDA_LATENCY_MIN = 0.01
QUALITY_MAX = 10.0  # rubric scale; reward is normalized to [0,1] as score/QUALITY_MAX

# Prior strength (pseudo-observations) — how many real outcomes it takes for evidence to
# overtake the hand-set prior. Higher = more conservative (trust the prior longer).
PRIOR_STRENGTH = 8.0
# Floor ($/success) for the score division in relearn(): a near-zero measured cost_per_success
# must not catapult an arm x100 past its peers (2026-07-03 audit F1) — cheap stays cheap, bounded.
CPS_FLOOR = 0.01
# An agent's cost telemetry counts as MEASURED only when its costed runs carry a plausible number of
# tokens. Measured 2026-09-15 in the live Brain: cursor's 1,888 cost rows totalled 394,791 tokens
# (about 209 per run) and gemini's 1,443 rows 28,153, against codex's 2.77 billion and claude's 378
# million. Those are near-empty telemetry, not cheap work — yet because every row had cost_usd > 0,
# relearn() treated them as measured and v62 ranked cursor first for implementation (score .72 vs
# codex .05, cost_per_success .057 vs 14.08) while cursor's merged work regressed three times as often.
# Below this median the agent's cells are UNMEASURED and the existing imputation applies; real
# telemetry arriving raises the median and the rule releases on the next weekly relearn.
PLAUSIBLE_TOKENS_PER_RUN = 2000
# ONE COST SCALE (item E, 2026-09-22). Every agent's effort is compared in list-price-equivalent USD,
# and a number enters that scale only from a source that prices the WHOLE run: ccusage session totals
# (input, output and cache tokens at the vendor's published API prices, so a $100/month seat and a
# pay-go key read on the same axis). A LangSmith trace prices one call inside a run and the
# dispatcher's ledger row carries latency only, so both are PARTIAL -- and a partial number is a
# wrong number, not a cheap one: it reads as UNMEASURED and the imputation decides. Measured
# 2026-09-22 in the live Brain: codex 1,133 ccusage rows of 1,632 local runs (mean $0.32, 2.55M
# tokens/run) against cursor's 76 LangSmith rows of 1,938 (mean $0.04, 9.7k tokens/run); v65 ranked
# cursor first for implementation on those 76 partial rows while its merged work broke later three
# times as often. Coverage is the second guard: cost is MEASURED only when at least
# MIN_COST_COVERAGE of the agent's telemetry-eligible runs in the window carry a complete-source row
# (every local run, plus a fleet run only if it carries one -- fleet keepalive runs execute on GitHub
# and normally carry none, so counting them all would dilute an agent for having fleet volume).
# Below it the cell is UNMEASURED and the rationale names the share. The threshold guards against a
# handful of rows standing for an agent (cursor's 76 of 1,938 = 4%), not against sampling: at the
# 120-day preview of 2026-09-22 codex had 479 priced runs of 1,190 eligible (40%) and claude 51%, and
# a 50% bar would have thrown away codex's 479 measurements and imputed it from claude alone. Both
# learners consume these names; nothing else defines the scale.
# TWO MORE WHOLE-RUN SOURCES (2026-12-06). Since 2026-11-27 Cursor runs are priced from the CLI's own
# JSON result (`adapters.CURSOR_CLI_COST_SOURCE`: the run's input, output and cache tokens at
# Composer 2.5 list prices) and Vibe runs from Vibe's session records (`adapters.VIBE_SESSION_COST_SOURCE`:
# `session_cost`, spent at Mistral API rates against the plan's dollar budget). Both price the WHOLE
# run at list price, the same scale as ccusage, and the comparative LP already reads both. The
# learners did not: v76 (2026-12-06) imputed cursor and vibe at the row mean of $1.1359 and labelled
# their 331 and 670 whole-run rows "partial (trace/ledger)", while those rows averaged $0.315 and
# $4.944. The coverage guard is unchanged, so cursor (331 of 4,872 eligible runs, 7%) stays
# UNMEASURED until its priced share reaches MIN_COST_COVERAGE; vibe (670 of 1,090, 61%) is measured.
COST_SCALE = "list_price_usd"
COMPLETE_COST_SOURCES = frozenset({"ccusage", "cursor-cli-json", "vibe-session"})
MIN_COST_COVERAGE = 0.25
# Token counts that describe the WHOLE run: the complete cost sources, plus the dispatcher's ledger
# row, which carries the CLI's own usage events (tokens without a price). A LangSmith trace counts
# one call. Tokens are only ever the effort PROXY -- used when no priced cost exists anywhere to
# impute from -- because a priced cost already charges each token at the vendor's rate.
TOKEN_SOURCES = COMPLETE_COST_SOURCES | frozenset({"ledger"})
# ONE definition of the broke-later detection floor (router.py aliases it). An outcome judged before
# this date reads "durable" without broke-later detection ever having run on it, so its success is
# optimistic. The receiver rail (#284) floors its population here; since 2026-09-21 both route-weight
# learners do too (#293), so the rail and the weights read the same population.
DURABILITY_DETECTION_SINCE = 1787961600  # 2026-08-29T00:00:00Z
DURABILITY_DETECTION_SINCE_DATE = "2026-08-29"
RELEARN_WINDOW_DAYS = 120

MODEL_EPOCHS_PATH = paths.checkout_root(ORCH) / "config" / "model_epochs.json"


def model_epoch_floor(agent: str, since: int, path: Path | None = None) -> int:
    """Learning floor for `agent`: the later of the window start and its model epoch.

    A major model change (e.g. gemini 3.1 Pro -> Argon) must not inherit the old model's record, and
    runs are keyed by agent, not model. An unreadable or malformed file returns `since` unchanged
    (the learners then behave exactly as before) and an agent without an entry is untouched.
    """
    try:
        data = json.loads((path or MODEL_EPOCHS_PATH).read_text())
        entry = (data.get("epochs") or {}).get(agent)
        if not entry:
            return since
        epoch = utc_epoch.from_iso(str(entry["since"]))
        if epoch is None:
            return since
        return max(since, epoch)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return since


# WHICH RUNS THE ROUTE-WEIGHT LEARNERS READ. `assignment` is 'experimental' for the tool's own
# dispatches, 'assigned' for fleet keepalive PRs that carried an agent label, 'none' for keepalive PRs
# with no agent, 'instrumentation' for probes. Until 2026-09-21 both learners kept only 'experimental'
# rows — the causal-purity choice (an assigned agent is confounded with its task) — which left codex's
# implement cell on 27 outcomes while the Brain held about 1,490 attributed fleet outcomes for it, and
# published a ranking of local eval panels to the fleet's delegation policy. The owner's decision on
# 2026-09-21: the fleet's durability-labelled outcomes ARE the evidence this learner exists to read.
# They enter under the detection floor and are counted separately in every rationale (fleet_rows=)
# so the mix stays auditable. ORCH_RELEARN_FLEET_ROWS=0 restores the experimental-only population.
LEARNING_ASSIGNMENTS = ("experimental", "assigned", "none")


def _fleet_rows_enabled() -> bool:
    return os.environ.get("ORCH_RELEARN_FLEET_ROWS", "1") != "0"


def _learning_assignment_sql() -> str:
    """The population clause both learners use — one definition, so they cannot drift apart."""
    if not _fleet_rows_enabled():
        return "COALESCE(r.assignment,'experimental')='experimental'"
    quoted = ",".join(f"'{a}'" for a in LEARNING_ASSIGNMENTS)
    return f"COALESCE(r.assignment,'experimental') IN ({quoted})"


def _learning_population() -> str:
    return "fleet" if _fleet_rows_enabled() else "experimental"


def _implausible_telemetry(c, agents, since: int) -> dict[str, str]:
    """Agents whose costed runs report implausibly few tokens (median < PLAUSIBLE_TOKENS_PER_RUN):
    their cost telemetry is near-empty, not cheap work, and every one of their cells is UNMEASURED
    so the imputation decides. Judged on costed runs that REPORT tokens; a ledger cost with no token
    telemetry says nothing either way and stays measured. Shared by relearn() and relearn_quality()
    since 2026-09-21 — the rule had lived only in relearn(), and the weekly path is relearn_quality(),
    so v61–v64 ranked cursor first for implementation on 58 five-cent rows against codex's measured
    $15 per success."""
    implausible: dict[str, str] = {}
    for agent in agents:
        tokens = sorted(
            int(tok)
            for (tok,) in c.execute(
                "SELECT COALESCE(co.tokens_in,0)+COALESCE(co.tokens_out,0) FROM runs r "
                "JOIN costs co ON r.run_id=co.run_id WHERE r.agent=? AND r.ts>=? AND co.cost_usd>0 "
                "AND COALESCE(co.tokens_in,0)+COALESCE(co.tokens_out,0)>0",
                (agent, since),
            ).fetchall()
        )
        if tokens:
            median = tokens[len(tokens) // 2]
            if median < PLAUSIBLE_TOKENS_PER_RUN:
                implausible[agent] = (
                    f"telemetry implausible: median {median} tokens/run over {len(tokens)} costed "
                    f"runs < {PLAUSIBLE_TOKENS_PER_RUN}"
                )
    return implausible


def _cost_telemetry(c, agents, since: int) -> dict[str, dict]:
    """ONE verdict per agent on whether its cost telemetry may enter the cost scale (item E).

    `valid` is False -- the cell is UNMEASURED and the imputation decides -- when (a) the tokens on
    its costed rows are implausible (`_implausible_telemetry`), (b) no complete-source row exists, or
    (c) complete-source rows cover less than MIN_COST_COVERAGE of the agent's local runs in the window.
    `reason` says which, with the numbers, and lands in the rationale; `coverage` is the measured share
    over telemetry-eligible runs (None when the agent has none). Partial rows (LangSmith, ledger) are counted so the reason
    can say they were excluded rather than absent. Shared by relearn() and relearn_quality()."""
    implausible = _implausible_telemetry(c, agents, since)
    marks = ",".join("?" for _ in COMPLETE_COST_SOURCES)
    out: dict[str, dict] = {}
    for agent in agents:
        # Denominator = runs that COULD carry whole-run telemetry: every local run, plus any fleet
        # (keepalive) run that does carry a complete-source row. Fleet runs execute on GitHub and
        # normally carry none, so counting them all would dilute an agent for having fleet volume.
        runs = int(
            c.execute(
                "SELECT COUNT(*) FROM runs r WHERE r.agent=? AND r.ts>=? AND ("
                "COALESCE(r.source,'')!='keepalive' OR r.run_id IN ("
                "SELECT run_id FROM costs WHERE cost_usd>0 AND source IN (" + marks + ")))",
                (agent, since, *sorted(COMPLETE_COST_SOURCES)),
            ).fetchone()[0]
        )
        complete, partial = c.execute(
            "SELECT SUM(CASE WHEN co.source IN (" + marks + ") THEN 1 ELSE 0 END), "
            "SUM(CASE WHEN co.source IN (" + marks + ") THEN 0 ELSE 1 END) "
            "FROM runs r JOIN costs co ON co.run_id=r.run_id "
            "WHERE r.agent=? AND r.ts>=? AND co.cost_usd>0",
            (*sorted(COMPLETE_COST_SOURCES), *sorted(COMPLETE_COST_SOURCES), agent, since),
        ).fetchone()
        complete = int(complete or 0)
        partial = int(partial or 0)
        coverage = (complete / runs) if runs else None
        if agent in implausible:
            reason: str | None = implausible[agent].removeprefix("telemetry ")
        elif complete == 0:
            reason = (
                f"cost unmeasured: no complete-source rows ({'/'.join(sorted(COMPLETE_COST_SOURCES))})"
                f" among {runs} telemetry-eligible runs; {partial} partial rows (trace/ledger) excluded"
            )
        elif coverage is not None and coverage < MIN_COST_COVERAGE:
            reason = (
                f"cost coverage {coverage:.0%} < {MIN_COST_COVERAGE:.0%}: {complete} complete-source"
                f" rows of {runs} telemetry-eligible runs; {partial} partial rows excluded"
            )
        else:
            reason = None
        out[agent] = {
            "valid": reason is None,
            "tokens_valid": agent
            not in implausible,  # whole-run tokens may still serve as the proxy
            "reason": reason,
            "coverage": coverage,
            "complete_rows": complete,
            "partial_rows": partial,
            "runs": runs,
        }
    return out


def _cost_coverage_note(t: dict | None) -> str:
    """`cost_cov=69%` for the rationale, `cost_cov=n/a` when the agent has no local runs."""
    if not t or t.get("coverage") is None:
        return "cost_cov=n/a"
    return f"cost_cov={t['coverage']:.0%}"


# Recency half-life (days) for relearn_quality evidence weights — a stale outcome must not vote
# with yesterday's strength (agents get silent model/prompt bumps; without decay an agent keeps
# winning on old glory — audit item 16a / R3 routing survey). Complements the model-supersession
# discount, which only fires when the model IDENTITY visibly changed. Override with
# ORCH_RELEARN_HALF_LIFE_DAYS; <=0 disables decay.
DEFAULT_RELEARN_HALF_LIFE_DAYS = 30.0
VERIFIER_FAILURES = {
    "NON_PASS",
    "FAIL",
    "FAIL_HOLLOW",
    "FAIL_BROKEN",
    "FAIL_RUNTIME_AC",
    "ERROR_RUNTIME_AC",
}
SUPERSEDED_MODEL_WEIGHT = 0.5
SUCCESSFUL_ATTEMPT_STATUSES = {
    "complete",
    "completed",
    "merged",
    "ok",
    "pass",
    "passed",
    "succeeded",
    "success",
}
VALID_OPERATION_ROLES = {
    "worker",
    "evaluator",
    "verifier",
    "synthesizer",
    "role_backend",
    "replay",
    "unknown",
}
SYNTHETIC_ADAPTER_MODEL_RE = re.compile(
    r"^(?:claude|codex|cursor|gemini|vibe|agy|aider):",
    re.IGNORECASE,
)
LEGACY_EVALUATOR_OPERATIONS = {
    "evaluate",
    "evaluate_pr",
    "evaluate_pr_compare",
    "evaluator",
    "judge",
}
LEGACY_VERIFIER_OPERATIONS = {
    "verify",
    "verifier",
    "runtime_ac_verify",
}
LEGACY_SYNTHESIZER_OPERATIONS = {"summarize", "synthesize", "synthesizer"}
LEGACY_WORKER_OPERATIONS = {"implement", "implementation", "worker", "worker_dispatch"}

COMPLETION_EVENT_SCHEMA_VERSION = 1
MAX_COMPLETION_EVENT_BYTES = 12 * 1024
MAX_COMPLETION_LIST_ITEMS = 32
MAX_COMPLETION_STRING_CHARS = 256
MAX_COMPLETION_ARTIFACTS = 16
COMPLETION_PAYLOAD_FIELDS = {
    "live_shadow",
    "closer_stage",
    "relay_pacing",
    "changed_path_classes",
    "command_ids",
    "test_ids",
    "result_hashes",
    "capability_ids",
    "role_ids",
    "skill_ids",
    "workflow_ids",
    "acceptance_gate_ids",
    "retry_sequence",
    "root_cause_ids",
    "artifact_refs",
    "verification",
    "delivery",
    "durability",
    "panel_ids",
    "adjudication_id",
    "skill",
    "runtime_ac_gate",
    "runtime_ac_post_merge",
    "result",
    "redacted_fields",
    "rejection_codes",
}
SENSITIVE_COMPLETION_FIELD_RE = re.compile(
    r"(?:^|_)(?:token|secret|password|credential|raw_prompt|prompt|document|content|output)(?:$|_)",
    re.IGNORECASE,
)
SECRET_VALUE_RE = re.compile(
    r"(?:bearer\s+[a-z0-9._~+/-]{8,}|(?:gh[opurs]_|sk-|api[_-]?key)[a-z0-9._-]{8,})",
    re.IGNORECASE,
)
VALID_INFLUENCE_TYPES = {
    "role",
    "skill",
    "workflow",
    "capability",
    "verifier",
    "experiment",
}
VALID_COMPLETION_EVENT_TYPES = {
    "closer_stage",
    "decision",
    "attempt",
    "completion",
    "verification",
    "delivery",
    "durability",
    "role",
    "skill",
    "workflow",
    "panel",
}
VALID_COMPLETION_PHASES = {
    "live_shadow_advice",
    "post_merge_recheck",
    "trigger",
    "decision",
    "execution",
    "artifact",
    "verification",
    "delivery",
    "outcome",
    "durability",
}
VALID_COMPLETION_PRODUCERS = {
    "role-adjudicator",
    "verifier_evidence",
    "closer_disposition.integrate_ordinary",
    "closer_dispatcher.response_binding",
    "closer_dispatcher.worker",
    "feedback.relay_pacing",
    "feedback.record_run",
    "feedback.execution_attempt",
    "feedback.record_outcome",
    "feedback.record_role_run",
    "feedback.record_skill_invocation",
    "dispatcher",
    "exp_abcd",
    "research_round",
    # research_subjects.judge_research_durability: the verdict on a research arm's document.
    "research_durability",
    "roles",
    "adversarial",
    "tick",
    "outcomes",
    "keepalive_outcomes",
    "ledger_reconcile",
    "local_verify",
    "runtime_ac",
    "runtime_ac_gate",
    "langsmith",
    "ccusage",
    "ledger",
    "orchestrator",
    "orchestrator_local",
    "orchestrator_remote",
    "keepalive",
    "workflow",
    "selftest",
    "other",
}
VALID_COMPLETION_STATUSES = {
    "recorded",
    "running",
    "pending",
    "succeeded",
    "failed",
    "pass",
    "fail",
    "needs_review",
    "merged",
    "durable",
    "reverted",
    "reworked",
    "reopened",
    "broke_later",
    "abandoned",
    "planned",
    "skipped",
    "error",
    "unknown",
}
COMPLETION_NESTED_FIELDS = {
    # The adjudicator's live shadow advice (#643): shadow only, never an outcome or merge input.
    "live_shadow": {
        "case_id",
        "run_id",
        "target",
        "decision",
        "disposition",
        "backend",
        "backend_run_id",
        "cost_usd",
        "merge_rule_verdict",
        "evaluated_sha",
    },
    "relay_pacing": {
        "source",
        "chosen",
        "candidates",
        "states",
        "weights",
        "fallback",
        "lane",
        "round_id",
        "exit_status",
        "error_class",
        "status",
        "decision_id",
        "unjoined_reason",
    },
    "closer_stage": {
        "validation_status",
        "task_category",
        "served_model",
        "source_completion",
        "parent_run_id",
        "guarded_operation_success",
        "attempts",
        "target",
        "capacity_ledger_run_id",
        "actual_marginal_dollars",
        "capacity_pool_ids",
        "measured_usage",
        "observed_cost_usd",
        "opportunity_cost",
        "requested_reasoning_effort",
        "head_sha",
        "independent_validation",
        "basis_digest",
        "requested_profile_id",
        "elapsed_seconds",
        "agent",
        "requested_model",
        "served_model_status",
        "capacity_context",
        "accepted",
        "repair_review_overhead_seconds",
        "validator",
    },
    "verification": {
        "decision",
        "verifier_verdict",
        "adjudicated_verdict",
        "verifier_ids",
        "result_hashes",
    },
    "delivery": {
        "pr_number",
        "target_id",
        "task_type",
        "experiment_id",
        "merged",
        "ci_status",
    },
    "durability": {"status", "checked_ts"},
    "result": {
        "outcome_verdict",
        "influence_type",
        "influence_id",
        "influenced_run_id",
        "operation_role",
        "status",
        "trace_key_hash",
        "action_id",
        "decision_source_id",
        "backend_run_id",
        "proposal_hash",
        "notes_hash",
        "version_hash",
        "selector_status",
        "selector_reason_id",
        "matched",
        "invoked",
        "accepted",
        "disagreement",
        "profile_fit_id",
        "evidence_readiness_id",
    },
    "skill": {"skill_id", "version_hash", "phase", "result", "accepted"},
    "runtime_ac_post_merge": {
        "interpreter",
        "already_open",
        "result",
        # Why an UNRUNNABLE recheck could not run: one of runtime_ac_gate.UNRUNNABLE_REASONS,
        # or null for PASS/FAIL. Counted on the weekly line beside the total (2026-10-16).
        "reason",
        # The failing pytest nodes of a FAIL or `ci_disagrees` recheck, and which `ci_disagrees`
        # case it was (`ci_passed_nodes` or `repeat_failure`), 2026-11-29.
        "failing_nodes",
        "failed_checks",
        "check_evidence",
        "ci_disagrees",
        "transcript_path",
        "transcript_hash",
        "issue",
        # The merged PR the recheck read (its spec's target), and whether the FAIL still holds on
        # the default branch's tip (`runtime_ac_gate.main_tip_check`), 2026-12-12.
        "pr",
        "main_tip",
        "merge_sha",
        "reopened",
        "commented",
        "delivery_complete",
        # Whether a subprocess timeout caused a `tool_error`, whether this receipt is the one re-run
        # such a receipt gets, and a checkout left behind after the observation was taken
        # (durability_sweep.timeout_rerun_due), 2026-12-13.
        "timed_out",
        "timeout_rerun",
        "cleanup_error",
    },
    "runtime_ac_gate": {
        "schema_version",
        "gate_event_id",
        "target",
        "required",
        "dry_run",
        "eligibility_source",
        "eligibility_refs",
        "spec_path",
        "spec_hash",
        "spec_path_matches_target",
        "gate_status",
        "blocking",
        "terminal_reason",
        "closer_run_id",
        "verifier_run_id",
        "verifier_verdict",
        "downstream_verdict",
        "downstream_merged",
        "downstream_durability",
        "materialization_source",
        "materialization_status",
        "materialization_run_id",
        "shadow_only",
        "spec_authored",
        "observed_head_sha",
        "false_fail_audit",
        "audit_evidence",
        # Named tests that failed on the observed head, rerun and checked against what CI collects
        # (`runtime_ac_gate._head_failure`), 2026-12-12.
        "head_failure",
    },
}
COMPLETION_RETRY_FIELDS = {
    "attempt_ordinal",
    "operation_role",
    "profile_id",
    "requested_provider",
    "requested_model",
    "selected_model",
    "reported_model",
    "resolved_provider",
    "resolved_model",
    "fallback_reason_id",
    "runner_version",
    "cli_version",
    "status",
}


class _ClosingConnection(sqlite3.Connection):
    """A Brain connection that CLOSES when its `with` block ends, not only commits.

    sqlite3's own statement cache is an lru_cache wrapping the connection, so every connection sits
    in a reference cycle and an unclosed one keeps its file handle until a full GC pass. 222 call
    sites write `with _conn() as c:`, which in plain sqlite3 only commits. A loop of them exhausts
    the launchd tick's 256 open-file limit: ledger_reconcile from 2026-10-24 (fixed at that one
    site with closing()), and the durability sweep, which opened one per pending row and died with
    "Too many open files" on every run from 2026-12-10 to 2026-12-12 (135 open Brain handles 2.5
    minutes into a run). Closing a second time, as `with closing(_conn()) as c, c:` does, is a no-op.
    """

    def __exit__(self, *exc):  # type: ignore[no-untyped-def]
        try:
            return super().__exit__(*exc)
        finally:
            self.close()


class _StartWriteConnection(_ClosingConnection):
    """Share a busy deadline across schema setup, statements and commit."""

    deadline: float

    def _refresh_busy_timeout(self) -> None:
        remaining_ms = max(0, int((self.deadline - time.monotonic()) * 1000))
        super().execute(f"PRAGMA busy_timeout={remaining_ms}")

    def execute(self, sql, parameters=(), /):
        self._refresh_busy_timeout()
        return super().execute(sql, parameters)

    def executescript(self, sql_script, /):
        # A native script gives every statement the same busy timeout. Run each schema
        # statement with the time left, preserving the script's implicit commit and autocommit.
        if self.in_transaction:
            self.commit()
        isolation_level = self.isolation_level
        self.isolation_level = None
        try:
            cursor = self.cursor()
            start = 0
            for separator in re.finditer(";", sql_script):
                end = separator.end()
                statement = sql_script[start:end]
                if sqlite3.complete_statement(statement):
                    self._refresh_busy_timeout()
                    cursor.execute(statement)
                    start = end
            self._refresh_busy_timeout()
            return cursor.execute(sql_script[start:])
        finally:
            self.isolation_level = isolation_level

    def commit(self):
        self._refresh_busy_timeout()
        return super().commit()

    def __exit__(self, *exc):
        try:
            if exc[0] is None:
                self._refresh_busy_timeout()
        except BaseException:
            self.close()
            raise
        return super().__exit__(*exc)


# Brain files whose schema is known to this process, by (path, device, inode). Cached files with
# the current user_version skip DDL and migrations. On cached files both the version read and any
# required schema work use the short timeout, so a lock can leave schema work for the next open.
# An uncached file can also defer schema work if its tables can be read under the lock.
_SCHEMA_ENSURED: set[tuple[str, int, int]] = set()
SCHEMA_RETRY_BUSY_MS = 200
# Increment when `_migrate_schema`, `SCHEMA`, or `execution_profiles.ensure_schema` change.
BRAIN_SCHEMA_VERSION = 2


def _schema_key(path: Path) -> tuple[str, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (str(Path(path).resolve()), st.st_dev, st.st_ino)


def _has_schema(c: sqlite3.Connection) -> bool:
    """Whether the Brain's tables already exist (a read, allowed under another writer's lock)."""
    try:
        row = c.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='outcomes'"
        ).fetchone()
    except sqlite3.OperationalError:
        return False
    return row is not None


def _read_user_version(c: sqlite3.Connection) -> int:
    return int(c.execute("PRAGMA user_version").fetchone()[0])


def is_database_locked(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int):
        return (code & 255) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
    return str(exc).lower() in {"database is locked", "database table is locked"}


def _start_lock_log() -> Path:
    return DB_PATH.with_name(f"{DB_PATH.name}.start-locks.jsonl")


def record_start_lock_event(program: str, event: str) -> None:
    """Append a start disposition independently of the locked Brain."""
    row = (json.dumps({"program": program, "event": event, "ts": int(time.time())}) + "\n").encode()
    try:
        fd = os.open(_start_lock_log(), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if os.write(fd, row) != len(row):
                raise OSError("short append")
        finally:
            os.close(fd)
    except OSError as exc:
        print(f"[feedback] could not record start lock event: {exc}", file=sys.stderr)


def start_lock_counts() -> dict:
    """Return cumulative start lock counts, including the per-program breakdown."""
    counts = {"refused": 0, "saved": 0}
    by_program: dict[str, dict[str, int]] = {}
    try:
        with _start_lock_log().open(encoding="utf-8") as log:
            for line in log:
                row = json.loads(line)
                event, program = row["event"], row["program"]
                counts[event] += 1
                by_program.setdefault(program, {"refused": 0, "saved": 0})[event] += 1
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError):
        return {"error": "unreadable"}
    return {**counts, "by_program": by_program}


def _exec_statements(c: sqlite3.Connection, sql_script: str) -> None:
    """Run each SQL statement in `sql_script` inside the caller's open transaction."""
    start = 0
    for separator in re.finditer(";", sql_script):
        end = separator.end()
        statement = sql_script[start:end]
        if sqlite3.complete_statement(statement):
            c.execute(statement)
            start = end
    tail = sql_script[start:].strip()
    if tail:
        c.execute(tail)


def _conn(*, timeout: float = 5.0, deadline: float | None = None) -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    if deadline is None:
        c = sqlite3.connect(str(DB_PATH), timeout=timeout, factory=_ClosingConnection)
    else:
        remaining = max(0.0, deadline - time.monotonic())
        bounded = sqlite3.connect(str(DB_PATH), timeout=remaining, factory=_StartWriteConnection)
        bounded.deadline = deadline
        c = bounded
    try:
        key = _schema_key(DB_PATH)
        ensured = key is not None and key in _SCHEMA_ENSURED
        short_schema_wait = ensured and deadline is None
        if short_schema_wait:
            c.execute(f"PRAGMA busy_timeout={SCHEMA_RETRY_BUSY_MS}")
        try:
            # Take the write lock only when migration may run. An up-to-date user_version is set
            # atomically at the end of schema work, so a matching read needs no BEGIN IMMEDIATE.
            if _read_user_version(c) == BRAIN_SCHEMA_VERSION:
                key = _schema_key(DB_PATH)
                if key is not None:
                    _SCHEMA_ENSURED.add(key)
                return c
            c.execute("BEGIN IMMEDIATE")
            _exec_statements(c, SCHEMA)
            _migrate_schema(c)
            # Additive v2 profile tables live in the same durable Brain.  Import lazily
            # to keep execution_profiles independent from this connection factory.
            execution_profiles.ensure_schema(c)
            c.execute(f"PRAGMA user_version = {BRAIN_SCHEMA_VERSION}")
            c.commit()
        except sqlite3.OperationalError as exc:
            if not is_database_locked(exc):
                raise
            c.rollback()
            # A start can retry within its deadline. Falling back to a partly migrated
            # schema could turn the lock into a missing-table or missing-column error.
            if deadline is not None:
                raise
            # Ensured earlier in this process, or by another one: the tables are there, so read
            # them as they are. The step runs again on the next open. Only a file with no schema
            # yet raises (2026-12-13: a sweep's FIRST open died here while the tick held a write).
            if not ensured and not _has_schema(c):
                raise
        finally:
            if short_schema_wait:
                c.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
        key = _schema_key(DB_PATH)
        if key is not None:
            _SCHEMA_ENSURED.add(key)
    except BaseException:
        c.close()
        raise
    return c


def record_review_round(
    run_id: str,
    pr: str,
    round_number: int,
    verdict: str,
    reviewer_agent: str,
    head_sha: str | None = None,
) -> None:
    """Persist one exact-head advisory review result for the delivery loop."""
    with _conn() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO review_rounds "
            "(run_id, pr, round, verdict, reviewer_agent, first_pass, recorded_ts, head_sha) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                run_id,
                pr,
                round_number,
                verdict,
                reviewer_agent,
                int(round_number == 1),
                int(time.time()),
                head_sha,
            ),
        )


def review_round_rows() -> list[tuple[str, str, int, str, str, int]]:
    """Read advisory review evidence for switch-review reporting."""
    conn = sqlite3.connect(Path(DB_PATH).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        return conn.execute(
            "SELECT run_id, pr, round, verdict, reviewer_agent, first_pass FROM review_rounds "
            "ORDER BY recorded_ts, rowid"
        ).fetchall()
    finally:
        conn.close()


def _migrate_schema(c: sqlite3.Connection) -> None:
    """Guarded migrations for existing local feedback stores."""
    review_cols = {row[1] for row in c.execute("PRAGMA table_info(review_rounds)").fetchall()}
    if review_cols and "head_sha" not in review_cols:
        c.execute("ALTER TABLE review_rounds ADD COLUMN head_sha TEXT")
    cols = {row[1] for row in c.execute("PRAGMA table_info(runs)").fetchall()}
    if "model" not in cols:
        c.execute("ALTER TABLE runs ADD COLUMN model TEXT")
    if "source" not in cols:
        c.execute("ALTER TABLE runs ADD COLUMN source TEXT")
    if "assignment" not in cols:
        c.execute("ALTER TABLE runs ADD COLUMN assignment TEXT")
    if "work_type" not in cols:
        c.execute("ALTER TABLE runs ADD COLUMN work_type TEXT")
    if "role_name" not in cols:
        c.execute("ALTER TABLE runs ADD COLUMN role_name TEXT")
    if "routing_metadata" not in cols:
        c.execute("ALTER TABLE runs ADD COLUMN routing_metadata TEXT")
    tables = {
        row[0] for row in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    if "outcomes" in tables:
        outcome_cols = {row[1] for row in c.execute("PRAGMA table_info(outcomes)").fetchall()}
        if "influenced_by_run_id" not in outcome_cols:
            c.execute("ALTER TABLE outcomes ADD COLUMN influenced_by_run_id TEXT")
        if "failure_class" not in outcome_cols:
            # 2026-07-08 audit item 9 (two-tier enum): transient-infra != task failure.
            # 'transient_infra' rows are EXCLUDED from route-weight learning so an agent killed
            # by the environment (signal-killed wrapper, env crash) never trains as a capability
            # FAIL. Written by mark_transient_infra() from done-marker rc evidence.
            c.execute("ALTER TABLE outcomes ADD COLUMN failure_class TEXT")
        if "failure_class_origin" not in outcome_cols:
            c.execute("ALTER TABLE outcomes ADD COLUMN failure_class_origin TEXT")
            # Legacy propagation notes cannot prove that a later direct write did not own
            # the class. Keep ambiguous exclusions until explicit new evidence replaces them.
            c.execute(
                "UPDATE outcomes SET failure_class_origin='own' WHERE failure_class IS NOT NULL"
            )
    if "execution_attempts" in tables:
        attempt_cols = {
            row[1] for row in c.execute("PRAGMA table_info(execution_attempts)").fetchall()
        }
        attempt_columns = {
            "run_id": "TEXT",
            "attempt_ordinal": "INTEGER DEFAULT 1",
            "operation_role": "TEXT NOT NULL DEFAULT 'unknown'",
            "profile_id": "TEXT",
            "requested_provider": "TEXT",
            "requested_model": "TEXT",
            "selected_model": "TEXT",
            "reported_model": "TEXT",
            "resolved_provider": "TEXT",
            "resolved_model": "TEXT",
            "fallback_reason": "TEXT",
            "runner_version": "TEXT",
            "cli_version": "TEXT",
            "status": "TEXT",
            "tokens_in": "INTEGER",
            "tokens_out": "INTEGER",
            "latency_s": "REAL",
            "cost_usd": "REAL",
            "trace_key": "TEXT",
            "source": "TEXT",
            "raw_ref": "TEXT",
            "started_ts": "INTEGER",
            "completed_ts": "INTEGER",
            "recorded_ts": "INTEGER",
        }
        for name, declaration in attempt_columns.items():
            if name not in attempt_cols:
                c.execute(f"ALTER TABLE execution_attempts ADD COLUMN {name} {declaration}")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_execution_attempts_run_role "
            "ON execution_attempts(run_id, operation_role, status)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_execution_attempts_profile "
            "ON execution_attempts(profile_id, resolved_provider, resolved_model)"
        )
    if "evaluations_v2" in tables:
        v2_cols = {row[1] for row in c.execute("PRAGMA table_info(evaluations_v2)").fetchall()}
        required_v2 = {
            "experiment_id",
            "implementer_arm_id",
            "implementer_member_id",
            "implementer_profile_id",
            "implementation_agent",
            "evaluator_id",
            "evaluator_arm_id",
            "evaluator_profile_id",
            "evaluator_agent",
            "score",
            "rank",
            "verdict",
            "ts",
        }
        if not required_v2.issubset(v2_cols):
            # An early local prototype used arm-only keys and could overwrite two
            # members of one parallel arm. Preserve those rows under conservative
            # legacy member identities while rebuilding the exact schema.
            c.execute("DROP TABLE IF EXISTS evaluations_v2_rebuild")
            c.execute(
                "CREATE TABLE evaluations_v2_rebuild ("
                "experiment_id TEXT, implementer_arm_id TEXT, implementer_member_id TEXT, "
                "implementer_profile_id TEXT, implementation_agent TEXT, "
                "evaluator_id TEXT, evaluator_arm_id TEXT, evaluator_profile_id TEXT, "
                "evaluator_agent TEXT, score REAL, rank INTEGER, verdict TEXT, ts INTEGER, "
                "PRIMARY KEY (experiment_id, implementer_member_id, evaluator_id))"
            )

            def source_col(*names: str, fallback: str = "NULL") -> str:
                return next((name for name in names if name in v2_cols), fallback)

            old_count = c.execute("SELECT COUNT(*) FROM evaluations_v2").fetchone()[0]
            experiment_expr = source_col("experiment_id", fallback="'legacy-experiment:' || rowid")
            arm_expr = source_col(
                "implementer_arm_id", "implementer_arm", fallback="'legacy-arm:' || rowid"
            )
            member_source = source_col(
                "implementer_member_id", "arm_id", "implementer_arm_id", "implementer_arm"
            )
            member_expr = f"COALESCE({member_source}, 'legacy-member:' || rowid)"
            profile_expr = source_col("implementer_profile_id", "profile_id")
            implementation_expr = source_col("implementation_agent")
            evaluator_source = source_col("evaluator_id", "evaluator_arm")
            evaluator_expr = f"COALESCE({evaluator_source}, 'legacy-evaluator:' || rowid)"
            evaluator_arm_expr = source_col("evaluator_arm_id", "evaluator_arm")
            evaluator_profile_expr = source_col("evaluator_profile_id")
            evaluator_agent_expr = source_col("evaluator_agent")
            score_expr = source_col("score")
            rank_expr = source_col("rank")
            verdict_expr = source_col("verdict")
            ts_expr = source_col("ts")
            c.execute(
                "INSERT INTO evaluations_v2_rebuild "
                "(experiment_id, implementer_arm_id, implementer_member_id, "
                "implementer_profile_id, implementation_agent, evaluator_id, "
                "evaluator_arm_id, evaluator_profile_id, evaluator_agent, "
                "score, rank, verdict, ts) "
                f"SELECT {experiment_expr}, {arm_expr}, {member_expr}, "
                f"{profile_expr}, {implementation_expr}, {evaluator_expr}, "
                f"{evaluator_arm_expr}, {evaluator_profile_expr}, {evaluator_agent_expr}, "
                f"{score_expr}, {rank_expr}, {verdict_expr}, {ts_expr} FROM evaluations_v2"
            )
            new_count = c.execute("SELECT COUNT(*) FROM evaluations_v2_rebuild").fetchone()[0]
            if new_count != old_count:
                raise RuntimeError(
                    "evaluations_v2 migration refused row loss: "
                    f"before={old_count} after={new_count}"
                )
            c.execute("DROP TABLE evaluations_v2")
            c.execute("ALTER TABLE evaluations_v2_rebuild RENAME TO evaluations_v2")
    if "completion_events" in tables:
        event_cols = {
            row[1] for row in c.execute("PRAGMA table_info(completion_events)").fetchall()
        }
        for name in ("capability_id", "capability_version_id"):
            if name not in event_cols:
                c.execute(f"ALTER TABLE completion_events ADD COLUMN {name} TEXT")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_completion_events_run_phase "
            "ON completion_events(run_id,phase,validation_status,updated_ts)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_completion_events_attempt "
            "ON completion_events(attempt_id,event_type,phase)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_completion_events_capability "
            "ON completion_events(capability_id,capability_version_id,run_id,phase)"
        )
    if "influence_edges" in tables:
        edge_cols = {row[1] for row in c.execute("PRAGMA table_info(influence_edges)").fetchall()}
        for name in ("capability_id", "capability_version_id"):
            if name not in edge_cols:
                c.execute(f"ALTER TABLE influence_edges ADD COLUMN {name} TEXT")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_influence_edges_target "
            "ON influence_edges(target_run_id,accepted,propagated_ts)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_influence_edges_source "
            "ON influence_edges(source_run_id,influence_type,influence_id)"
        )
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_influence_edges_capability "
            "ON influence_edges(capability_id,capability_version_id,target_run_id,accepted)"
        )
        _apply_data_migration_once(
            c,
            REFUSAL_ROLE_EDGES_MIGRATION,
            lambda conn: _delete_refusal_role_edges(conn, tables),
        )
        # After the refusal migration, whose marker names the pairs this one counts as refusals.
        _apply_data_migration_once(
            c, REJECTED_ROLE_CAPABILITY_EDGES_MIGRATION, _delete_rejected_role_capability_edges
        )
    # After the runs columns above exist; reads role runs and research rounds, writes runs only.
    _apply_data_migration_once(c, OFFLOAD_SUBJECTS_MIGRATION, _key_offload_subjects)
    if "owner_questions" in tables:
        oq_cols = {row[1] for row in c.execute("PRAGMA table_info(owner_questions)").fetchall()}
        if "settled_evidence" not in oq_cols:
            c.execute("ALTER TABLE owner_questions ADD COLUMN settled_evidence TEXT")
        if "duplicate_of" not in oq_cols:
            c.execute("ALTER TABLE owner_questions ADD COLUMN duplicate_of TEXT")
    if "owner_question_events" in tables:
        oqe_cols = {
            row[1] for row in c.execute("PRAGMA table_info(owner_question_events)").fetchall()
        }
        if "still_open" not in oqe_cols:
            c.execute("ALTER TABLE owner_question_events ADD COLUMN still_open INTEGER")
        _apply_data_migration_once(
            c, OWNER_QUESTION_EVENTS_OCCURRENCE_MIGRATION, _migrate_owner_question_events_occurrence
        )
    if "agent_switches" in tables:
        switch_cols = {row[1] for row in c.execute("PRAGMA table_info(agent_switches)").fetchall()}
        if "source" not in switch_cols:
            _widen_agent_switches(c)
        _rebase_agent_switches(c)
    if c.execute("SELECT 1 FROM runs WHERE assignment IS NULL LIMIT 1").fetchone():
        c.execute(
            "UPDATE runs SET assignment = CASE WHEN source='keepalive' THEN 'assigned' "
            "ELSE 'experimental' END WHERE assignment IS NULL"
        )


def _widen_agent_switches(c: sqlite3.Connection) -> None:
    """Add `source` and `delegation_source` to a pre-2026-09-23 `agent_switches` table and widen its
    key to (pr_ref, switched_ts, source). SQLite cannot alter a primary key, so the table is rebuilt:
    every existing row is a label-derived switch and is copied unchanged with `source='label'`.

    With the old key, a policy row landing on the same second as a label row on one PR would be
    silently DELETED by the INSERT OR REPLACE that writes the other. The rebuild runs under BEGIN
    IMMEDIATE and re-reads the columns inside it, because every process opening the Brain runs this
    migration and two of them must not rebuild the same table at once; like the evaluations_v2
    rebuild above it refuses row loss rather than dropping a table it failed to copy."""
    own_transaction = not c.in_transaction
    if own_transaction:
        c.execute("BEGIN IMMEDIATE")
    try:
        cols = {row[1] for row in c.execute("PRAGMA table_info(agent_switches)").fetchall()}
        if "source" not in cols:
            carried = (
                "pr_ref, from_agent, to_agent, switched_ts, auto_label, commits_before, "
                "commits_after, merged, durability, recorded_ts"
            )
            c.execute("DROP TABLE IF EXISTS agent_switches_rebuild")
            c.execute(f"CREATE TABLE agent_switches_rebuild ({AGENT_SWITCHES_COLUMNS})")
            old_count = c.execute("SELECT COUNT(*) FROM agent_switches").fetchone()[0]
            c.execute(
                f"INSERT INTO agent_switches_rebuild ({carried}, source, delegation_source) "
                f"SELECT {carried}, 'label', NULL FROM agent_switches"
            )
            new_count = c.execute("SELECT COUNT(*) FROM agent_switches_rebuild").fetchone()[0]
            if new_count != old_count:
                raise RuntimeError(
                    "agent_switches migration refused row loss: "
                    f"before={old_count} after={new_count}"
                )
            c.execute("DROP TABLE agent_switches")
            c.execute("ALTER TABLE agent_switches_rebuild RENAME TO agent_switches")
        if own_transaction:
            c.execute("COMMIT")
    except BaseException:
        if own_transaction and c.in_transaction:
            c.execute("ROLLBACK")
        raise


# A one-time DATA migration is recorded here, by name, in the transaction that performs it, so it can
# neither run twice nor be skipped. (Schema migrations above guard on the schema's own shape instead.)
DATA_MIGRATIONS_TABLE = (
    "CREATE TABLE IF NOT EXISTS data_migrations "
    "(name TEXT PRIMARY KEY, applied_ts INTEGER NOT NULL, detail TEXT)"
)
AGENT_SWITCHES_UTC_MIGRATION = "agent_switches.switched_ts-utc-2026-09-23"
OWNER_QUESTION_EVENTS_OCCURRENCE_MIGRATION = "owner_question_events.occurrence_ts-2026-12-31"
OWNER_QUESTION_EVENTS_DDL = (
    "question_id TEXT NOT NULL, event TEXT NOT NULL, session TEXT NOT NULL DEFAULT '', "
    "occurrence_ts INTEGER NOT NULL, ts INTEGER NOT NULL, still_open INTEGER, "
    "PRIMARY KEY (question_id, event, session, occurrence_ts)"
)


def _infer_legacy_owner_question_event_occurrence_ts(
    c: sqlite3.Connection,
    question_id: str,
    event_ts: int,
    current_q_ts: int | None,
) -> int:
    """Best-effort occurrence key for rows written before `occurrence_ts` existed."""
    ets = int(event_ts)
    if current_q_ts is not None and ets >= int(current_q_ts):
        return int(current_q_ts)
    upper = int(current_q_ts) if current_q_ts is not None else ets + 1
    row = c.execute(
        "SELECT MIN(ts) FROM owner_question_events WHERE question_id=? AND ts < ?",
        (question_id, upper),
    ).fetchone()
    floor_ts = int(row[0]) if row and row[0] is not None else ets
    return min(ets, floor_ts)


def _migrate_owner_question_events_occurrence(c: sqlite3.Connection) -> dict[str, Any]:
    """Rebuild `owner_question_events` so uniqueness is per occurrence, not only per session."""
    cols = {row[1] for row in c.execute("PRAGMA table_info(owner_question_events)").fetchall()}
    if "occurrence_ts" in cols:
        return {"skipped": True, "reason": "occurrence_ts already present"}
    old_count = c.execute("SELECT COUNT(*) FROM owner_question_events").fetchone()[0]
    c.execute("DROP TABLE IF EXISTS owner_question_events_rebuild")
    c.execute(f"CREATE TABLE owner_question_events_rebuild ({OWNER_QUESTION_EVENTS_DDL})")
    for qid, event, session, ts, still_open in c.execute(
        "SELECT question_id, event, session, ts, still_open FROM owner_question_events"
    ).fetchall():
        q_row = c.execute("SELECT ts FROM owner_questions WHERE question_id=?", (qid,)).fetchone()
        q_ts = int(q_row[0]) if q_row and q_row[0] is not None else None
        occ_ts = _infer_legacy_owner_question_event_occurrence_ts(c, qid, int(ts or 0), q_ts)
        c.execute(
            "INSERT INTO owner_question_events_rebuild "
            "(question_id, event, session, occurrence_ts, ts, still_open) "
            "VALUES (?,?,?,?,?,?)",
            (qid, event, session or "", occ_ts, int(ts or 0), still_open),
        )
    new_count = c.execute("SELECT COUNT(*) FROM owner_question_events_rebuild").fetchone()[0]
    if new_count != old_count:
        raise RuntimeError(
            "owner_question_events migration refused row loss: "
            f"before={old_count} after={new_count}"
        )
    c.execute("DROP TABLE owner_question_events")
    c.execute("ALTER TABLE owner_question_events_rebuild RENAME TO owner_question_events")
    return {"rows": new_count}


def _apply_data_migration_once(
    c: sqlite3.Connection, name: str, work: Callable[[sqlite3.Connection], dict[str, Any]]
) -> None:
    """Run `work(c)` once per Brain and record its returned detail under `name`.

    The fast path is one indexed read. Otherwise the work runs under BEGIN IMMEDIATE with the marker
    re-read inside it, because every process that opens the Brain runs this and two must not apply
    the same change twice; the marker row is written in the same transaction as the change."""
    c.execute(DATA_MIGRATIONS_TABLE)
    done = "SELECT 1 FROM data_migrations WHERE name=?"
    if c.execute(done, (name,)).fetchone():
        return
    own_transaction = not c.in_transaction
    if own_transaction:
        c.execute("BEGIN IMMEDIATE")
    try:
        if not c.execute(done, (name,)).fetchone():
            detail = work(c)
            c.execute(
                "INSERT INTO data_migrations (name, applied_ts, detail) VALUES (?,?,?)",
                (name, int(time.time()), json.dumps(detail, sort_keys=True)),
            )
        if own_transaction:
            c.execute("COMMIT")
    except BaseException:
        if own_transaction and c.in_transaction:
            c.execute("ROLLBACK")
        raise


def _rebase_agent_switches(c: sqlite3.Connection) -> None:
    """Re-key every `agent_switches` row written before 2026-09-23 onto the true UTC epoch, once.

    Until then `switched_ts` came from a helper that read GitHub's UTC timestamps as LOCAL time, so
    on a machine in a DST zone every switch inside DST was stored an hour early (utc_epoch.py has the
    arithmetic) — label rows from the timeline and policy rows from delegation_log alike. The key is
    (pr_ref, switched_ts, source) and the daily run writes by INSERT OR REPLACE, so the corrected
    helper alone would write each switch AGAIN beside its hour-early twin. Each row moves to the
    instant `utc_epoch.from_legacy` recovers in this process's zone — the Brain is machine-local, and
    its rows were written by this machine's tick. agent_switches._record also rewrites every PR the
    daily run still reaches; this is what reaches the ones it no longer does.

    It runs after _widen_agent_switches, so the table always has `source`, and once per Brain
    (`_apply_data_migration_once`), so no row shifts twice. A row whose instant cannot be recovered
    (the spring-forward hour) keeps its key; two rows that land on one key are one switch recorded
    twice, and the later-recorded survives. The counts are the marker's `detail`."""
    _apply_data_migration_once(c, AGENT_SWITCHES_UTC_MIGRATION, _rebase_agent_switch_rows)


def _rebase_agent_switch_rows(c: sqlite3.Connection) -> dict[str, Any]:
    rows = c.execute(
        "SELECT rowid, pr_ref, switched_ts, source, recorded_ts FROM agent_switches"
    ).fetchall()
    unconvertible = 0
    target: dict[int, tuple[str, int, str, int, int]] = {}
    for rowid, pr_ref, ts, src, recorded in rows:
        try:
            new_ts = utc_epoch.from_legacy(int(ts))
        except utc_epoch.Unconvertible:
            new_ts = None
        if new_ts is None:
            unconvertible += 1
            new_ts = int(ts)
        target[rowid] = (str(pr_ref), new_ts, str(src), int(recorded or 0), int(ts))
    survivor: dict[tuple[str, int, str], int] = {}
    for rowid, (pr_ref, new_ts, src, _, _) in sorted(
        target.items(), key=lambda kv: (kv[1][3], kv[0])
    ):
        survivor[(pr_ref, new_ts, src)] = rowid  # the later-recorded row wins its key
    kept = set(survivor.values())
    duplicates = [rowid for rowid in target if rowid not in kept]
    for rowid in duplicates:
        c.execute("DELETE FROM agent_switches WHERE rowid=?", (rowid,))
    moves = [(rowid, target[rowid][1]) for rowid in kept if target[rowid][1] != target[rowid][4]]
    # Through negative temporaries: a row moved onto a key another row still holds would violate the
    # primary key before that row itself moves (two switches an hour apart on one PR, both in DST).
    for rowid, new_ts in moves:
        c.execute("UPDATE agent_switches SET switched_ts=? WHERE rowid=?", (-new_ts, rowid))
    for rowid, new_ts in moves:
        c.execute("UPDATE agent_switches SET switched_ts=? WHERE rowid=?", (new_ts, rowid))
    return {
        "examined": len(rows),
        "rebased": len(moves),
        "unconvertible": unconvertible,
        "deduplicated": len(duplicates),
        "zone": list(time.tzname),
        "standard_offset": time.timezone,
    }


# A WORK ITEM IS NAMED THE WAY KEEPALIVE AND DELEGATED RUNS NAME THEIR TARGET (`owner/repo#N`), so an
# offload run done for an issue and a keepalive run on that issue are one subject to both capability
# readers. Matched on a structured field the caller passed, never on notes or a prompt.
_WORK_ITEM_SUBJECT = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+")


def work_item_subject(target: Any) -> str | None:
    """`target` when it names one work item (`owner/repo#N`), else None.

    A role's target is sometimes a placeholder (`redirect-role`), a batch (`triage:9-items`), a
    whole repo or an issue not yet filed (`#new`); none of those is one piece of work, so the run it
    produced stays unkeyed rather than pooling every such run into one false subject."""
    text = str(target or "").strip()
    return text if _WORK_ITEM_SUBJECT.fullmatch(text) else None


_REPO_SLUG = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


OFFLOAD_SUBJECTS_MIGRATION = "runs.offload-subjects-2026-10-12"


def _offload_subject_sources(c: sqlite3.Connection) -> tuple[dict[str, str], dict[str, set[str]]]:
    """The two structured links from an offload run to the work it was for, read once.

    * a research ROUND: the run's `experiment_id`, registered to one subject by
      `research_subjects.record_research_round` (read by `read_round_identity`, the one reader);
    * a ROLE: the role run whose recorded `backend_run_id` is this offload, when its own target is
      one work item (`work_item_subject`).
    Returns (round -> subject, offload run id -> role subjects)."""
    import research_subjects  # local: research_subjects imports this module

    # A legacy store may predate either link's column; an absent column is an absent link.
    columns = {row[1] for row in c.execute("PRAGMA table_info(runs)").fetchall()}
    rounds: dict[str, str] = {}
    for (round_id,) in c.execute(
        "SELECT DISTINCT experiment_id FROM runs "
        "WHERE run_id LIKE 'offload:%' AND experiment_id IS NOT NULL"
        if "experiment_id" in columns
        else "SELECT NULL WHERE 0"
    ).fetchall():
        # The read-only reader: `round_identity` creates the schema, which commits mid-migration.
        identity = research_subjects.read_round_identity(c, str(round_id))
        if identity and identity.get("subject_id"):
            rounds[str(round_id)] = str(identity["subject_id"])
    roles: dict[str, set[str]] = {}
    for backend_run_id, target in c.execute(
        "SELECT json_extract(decomposition,'$.backend_run_id'),target FROM runs "
        "WHERE role_name IS NOT NULL AND json_valid(decomposition) "
        "AND json_extract(decomposition,'$.backend_run_id') LIKE 'offload:%'"
        if "decomposition" in columns
        else "SELECT NULL,NULL WHERE 0"
    ).fetchall():
        subject = work_item_subject(target)
        if subject:
            roles.setdefault(str(backend_run_id), set()).add(subject)
    return rounds, roles


def _key_offload_subjects(c: sqlite3.Connection) -> dict[str, Any]:
    """Record, once, the subject of every offload run a structured link names.

    Until 2026-10-12 `dispatcher.offload` recorded no subject, so every offload run's subject was its
    `offload:<cwd>` target: 591 role-backend runs since 2026-09-01 were one subject (`offload:/`)
    and every research-program round another. The writer now records `subject_id` and
    `subject_source`; this gives earlier rows the same two keys from the same two links, in the
    same order (a round first, then a role's target). A role link naming two different work items
    is ambiguous and keys nothing. Everything else (a lane's worktree, a scratch dir) names its work
    only in prose and stays unkeyed. Each changed row's original metadata is kept in the marker's
    `detail`; `python3 src/feedback.py restore-offload-subjects` puts it back."""
    rounds, roles = _offload_subject_sources(c)
    keyed: list[list[Any]] = []
    by_source: dict[str, int] = {}
    ambiguous = 0
    examined = 0
    has_round = "experiment_id" in {row[1] for row in c.execute("PRAGMA table_info(runs)")}
    for run_id, experiment_id, raw in c.execute(
        "SELECT run_id,"
        + ("experiment_id" if has_round else "NULL")
        + ",routing_metadata FROM runs WHERE run_id LIKE 'offload:%' ORDER BY run_id"
    ).fetchall():
        examined += 1
        metadata = _routing_metadata_dict(raw)
        if metadata.get("subject_id"):
            continue
        subject, source = rounds.get(str(experiment_id or "")), "research_round"
        if subject is None:
            named = roles.get(str(run_id)) or set()
            if len(named) > 1:
                ambiguous += 1
                continue
            subject, source = (next(iter(named)), "role_target") if named else (None, "")
        if subject is None:
            continue
        updated = {**metadata, "subject_id": subject, "subject_source": source}
        c.execute(
            "UPDATE runs SET routing_metadata=? WHERE run_id=?",
            (json.dumps(updated, sort_keys=True), run_id),
        )
        keyed.append([run_id, raw])
        by_source[source] = by_source.get(source, 0) + 1
    return {
        "examined": examined,
        "keyed": len(keyed),
        "keyed_by_source": by_source,
        "ambiguous_role_links": ambiguous,
        "unkeyed": examined - len(keyed),
        "rows": keyed,
    }


def restore_offload_subjects(*, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Undo `_key_offload_subjects`: put back each keyed row's original routing metadata.

    A row whose subject was changed since (it no longer carries the backfilled subject) is left as
    it is. The marker stays and records the restore, so the next open does not key the rows again.
    """
    c = conn or _conn()
    close = conn is None
    try:
        found = c.execute(
            "SELECT detail FROM data_migrations WHERE name=?", (OFFLOAD_SUBJECTS_MIGRATION,)
        ).fetchone()
        if found is None:
            return {"restored": 0, "reason": "not applied on this Brain"}
        detail = json.loads(found[0])
        if detail.get("restored_ts"):
            return {
                "restored": 0,
                "reason": "already restored",
                "restored_ts": detail["restored_ts"],
            }
        restored = 0
        for run_id, original in detail["rows"]:
            row = c.execute(
                "SELECT routing_metadata FROM runs WHERE run_id=?", (run_id,)
            ).fetchone()
            current = _routing_metadata_dict(row[0]) if row else {}
            if current.get("subject_source") in ("research_round", "role_target"):
                c.execute("UPDATE runs SET routing_metadata=? WHERE run_id=?", (original, run_id))
                restored += 1
        detail["restored_ts"] = int(time.time())
        detail["restored"] = restored
        c.execute(
            "UPDATE data_migrations SET detail=? WHERE name=?",
            (json.dumps(detail, sort_keys=True), OFFLOAD_SUBJECTS_MIGRATION),
        )
        c.commit()
        return {"restored": restored, "of": len(detail["rows"])}
    finally:
        if close:
            c.close()


REFUSAL_ROLE_EDGES_MIGRATION = "influence_edges.refusal-role-edges-2026-10-05"
# The metadata `tick.remote_tick` passed on every rejected-role edge it wrote. A literal on purpose:
# it names the rows that were WRITTEN, so a later change to what the tick writes can neither widen
# nor empty this selection.
REFUSAL_ROLE_EDGE_METADATA: dict[str, Any] = {"status": "shadow_only", "disagreement": True}
# A delegation's edge is written in the loop iteration that recorded its run, right after
# `dispatcher.delegate_remote` returns. On the owner's Brain both such edges sat 0 s after their
# run's recording, and the nearest edge a refusal wrote sat 3,306 s from any recording: the next tick.
REFUSAL_EDGE_SAME_TICK_SECONDS = 300


def refusal_role_edge_metadata_hash() -> str:
    """The `metadata_hash` the tick's edges carry, computed the way `_record_influence_edge_in_conn`
    computes it, so the selection names exactly what that writer stored."""
    safe, _, _ = _sanitize_completion_payload({"result": REFUSAL_ROLE_EDGE_METADATA})
    return _completion_hash(safe)


def _run_recording_times(c: sqlite3.Connection, run_id: str, tables: set[str]) -> list[int]:
    """Every recording of `run_id` the Brain still dates. `record_run` writes by INSERT OR REPLACE,
    so `runs.ts` is the LATEST recording only; the run's trigger and decision completion events have
    one id per run and phase, so their `created_ts` keeps the FIRST recording and their `updated_ts`
    the latest. A recording between the first and the latest leaves no date: on the owner's Brain
    no target of these edges was recorded more than twice (1,902 logged ticks)."""
    times: set[int] = set()
    if "runs" in tables:
        times.update(
            int(ts)
            for (ts,) in c.execute(
                "SELECT ts FROM runs WHERE run_id=? AND ts IS NOT NULL", (run_id,)
            ).fetchall()
        )
    if "completion_events" in tables:
        for created, updated in c.execute(
            "SELECT created_ts, updated_ts FROM completion_events "
            "WHERE run_id=? AND phase IN ('trigger','decision')",
            (run_id,),
        ).fetchall():
            times.update((int(created), int(updated)))
    return sorted(times)


def _delete_refusal_role_edges(c: sqlite3.Connection, tables: set[str]) -> dict[str, Any]:
    """Delete, once, the rejected-role edges `tick.remote_tick` wrote for delegations it REFUSED.

    Until 2026-10-04 (#455) every active-tick row recorded an `influence_type='role', accepted=0`
    edge from the tick's triage role run to `remote:<repo>#<n>:<agent>`, refused rows included, and a
    refusal records no run. On the owner's Brain that left 210 such edges, and the tick logs place
    208 of them in a tick that refused their target. 78 point at a run nothing ever recorded: 78 of
    the 298 edges `completion_event_health` counts as orphans, which `dry_seam_audit` fails on. 25
    were written before their run's first recording, and that recording's back-fill
    (`_record_completion_event_in_conn`) linked them to it. 105 were written by later ticks that
    refused a target its delegation had left owned. Each says a role was overruled by a run that
    never saw it. The other 2 were written in the tick that delegated, and stay.

    An edge stays when it was written within REFUSAL_EDGE_SAME_TICK_SECONDS after a recording of its
    run (`_run_recording_times`). Nothing outside the tick's rows is read for deletion: another
    influence type, target kind, acceptance, capability or metadata stays as it is. The rows are
    deleted rather than flagged: no column marks an edge retracted, and every reader of this table
    would need to learn one, while a deleted row is gone for all of them at once. The triage advice
    itself stays on its role run. Every deleted row is kept, with every column the table has, in
    the marker's `detail`, and `restore_refusal_role_edges` puts them back."""
    columns = [row[1] for row in c.execute("PRAGMA table_info(influence_edges)").fetchall()]
    rows = [
        dict(zip(columns, row))
        for row in c.execute(
            f"SELECT {','.join(columns)} FROM influence_edges "
            "WHERE influence_type='role' AND substr(target_run_id,1,7)='remote:' AND accepted=0 "
            "AND capability_id IS NULL AND metadata_hash=? ORDER BY created_ts, edge_id",
            (refusal_role_edge_metadata_hash(),),
        ).fetchall()
    ]
    recordings: dict[str, list[int]] = {}
    kept: list[str] = []
    deleted: list[dict[str, Any]] = []
    by_reason = {"never_recorded": 0, "before_first_recording": 0, "after_a_recording": 0}
    for row in rows:
        target, created = str(row["target_run_id"]), int(row["created_ts"])
        if target not in recordings:
            recordings[target] = _run_recording_times(c, target, tables)
        times = recordings[target]
        if any(0 <= created - ts <= REFUSAL_EDGE_SAME_TICK_SECONDS for ts in times):
            kept.append(str(row["edge_id"]))
            continue
        if not times:
            by_reason["never_recorded"] += 1
        elif created < times[0]:
            by_reason["before_first_recording"] += 1
        else:
            by_reason["after_a_recording"] += 1
        deleted.append(row)
    for row in deleted:
        c.execute("DELETE FROM influence_edges WHERE edge_id=?", (row["edge_id"],))
    return {
        "selector": {
            "influence_type": "role",
            "target_prefix": "remote:",
            "accepted": 0,
            "capability_id": None,
            "metadata": REFUSAL_ROLE_EDGE_METADATA,
            "metadata_hash": refusal_role_edge_metadata_hash(),
            "same_tick_seconds": REFUSAL_EDGE_SAME_TICK_SECONDS,
        },
        "examined": len(rows),
        "kept_same_tick": len(kept),
        "kept_edge_ids": kept,
        "deleted": len(deleted),
        "deleted_by_reason": by_reason,
        "deleted_linked": sum(1 for row in deleted if row["target_event_id"] is not None),
        "columns": columns,
        "rows": [[row[name] for name in columns] for row in deleted],
    }


def restore_refusal_role_edges(*, conn: sqlite3.Connection | None = None) -> dict[str, Any]:
    """Undo `_delete_refusal_role_edges`: put back every row its marker kept, unchanged.

    INSERT OR IGNORE by edge_id, so a row that is already back stays as it is. The marker stays and
    records the restore, so the next open of the Brain does not delete the rows again."""
    c = conn or _conn()
    close = conn is None
    try:
        found = c.execute(
            "SELECT detail FROM data_migrations WHERE name=?", (REFUSAL_ROLE_EDGES_MIGRATION,)
        ).fetchone()
        if found is None:
            return {"restored": 0, "reason": "not applied on this Brain"}
        detail = json.loads(found[0])
        if detail.get("restored_ts"):
            return {
                "restored": 0,
                "reason": "already restored",
                "restored_ts": detail["restored_ts"],
            }
        columns = detail["columns"]
        insert = (
            f"INSERT OR IGNORE INTO influence_edges ({','.join(columns)}) "
            f"VALUES ({','.join('?' for _ in columns)})"
        )
        restored = sum(c.execute(insert, values).rowcount for values in detail["rows"])
        detail["restored_ts"] = int(time.time())
        detail["restored"] = restored
        c.execute(
            "UPDATE data_migrations SET detail=? WHERE name=?",
            (json.dumps(detail, sort_keys=True), REFUSAL_ROLE_EDGES_MIGRATION),
        )
        c.commit()
        return {"restored": restored, "of": len(detail["rows"])}
    finally:
        if close:
            c.close()


REJECTED_ROLE_CAPABILITY_EDGES_MIGRATION = (
    "influence_edges.rejected-role-capability-edges-2026-10-11"
)


def _delete_rejected_role_capability_edges(c: sqlite3.Connection) -> dict[str, Any]:
    """Delete, once, the capability edges derived from a role edge that was not accepted.

    Until 2026-10-11 `capability_outcome_bridge.backfill_role_capability_edges` joined ANY role edge
    and wrote an ACCEPTED capability edge onto its target. On the owner's Brain that left 334 such
    edges. 329 came from the rejected edges the tick wrote for delegations it REFUSED, whose role
    edges `REFUSAL_ROLE_EDGES_MIGRATION` deleted: no run acted on that advice, so the capability
    edge is neither credit nor a control. They were 104 of role-triage's 128 terminal outcomes in
    `capability_effectiveness`'s accepted arm, and 130 of offload's 206. 5 came from the 3 rejected
    role edges that remain, where a run went ahead against its role. The bridge now derives those as
    COUNTERFACTUAL edges, and does so on its next pass once these rows are gone.

    The selection: a capability edge from a recorded role run to another run, with no ACCEPTED role
    edge between the two. `record_run` writes its own inherited edges in the same call as their
    accepted role edge, so none of those match. Every deleted row is kept, with every column the
    table has, in the marker's `detail`, and `restore_rejected_role_capability_edges` puts them
    back. The marker also counts each row by its source: a pair `REFUSAL_ROLE_EDGES_MIGRATION`
    deleted, a pair whose rejected role edge remains, or neither."""
    columns = [row[1] for row in c.execute("PRAGMA table_info(influence_edges)").fetchall()]
    rows = [
        dict(zip(columns, row))
        for row in c.execute(
            f"SELECT {','.join('e.' + name for name in columns)} FROM influence_edges e "
            "WHERE e.influence_type='capability' AND e.target_run_id != e.source_run_id "
            "AND e.source_run_id IN (SELECT run_id FROM runs WHERE role_name IS NOT NULL) "
            "AND NOT EXISTS (SELECT 1 FROM influence_edges r WHERE r.influence_type='role' "
            "AND r.accepted=1 AND r.source_run_id=e.source_run_id "
            "AND r.target_run_id=e.target_run_id) "
            "ORDER BY e.created_ts, e.edge_id"
        ).fetchall()
    ]
    refusal_pairs: set[tuple[str, str]] = set()
    found = c.execute(
        "SELECT detail FROM data_migrations WHERE name=?", (REFUSAL_ROLE_EDGES_MIGRATION,)
    ).fetchone()
    if found is not None:
        refusal = json.loads(found[0])
        names = refusal.get("columns") or []
        for values in refusal.get("rows") or []:
            row = dict(zip(names, values))
            refusal_pairs.add((str(row["source_run_id"]), str(row["target_run_id"])))
    rejected_pairs = {
        (str(source), str(target))
        for source, target in c.execute(
            "SELECT source_run_id, target_run_id FROM influence_edges "
            "WHERE influence_type='role' AND accepted=0 AND source_run_id IS NOT NULL"
        ).fetchall()
    }
    by_source = {"refusal_pair": 0, "rejected_role_edge": 0, "no_role_edge": 0}
    by_capability: dict[str, int] = {}
    for row in rows:
        pair = (str(row["source_run_id"]), str(row["target_run_id"]))
        kind = (
            "refusal_pair"
            if pair in refusal_pairs
            else "rejected_role_edge" if pair in rejected_pairs else "no_role_edge"
        )
        by_source[kind] += 1
        cap = str(row["capability_id"])
        by_capability[cap] = by_capability.get(cap, 0) + 1
        c.execute("DELETE FROM influence_edges WHERE edge_id=?", (row["edge_id"],))
    return {
        "selector": {
            "influence_type": "capability",
            "source": "a recorded role run (runs.role_name), not the target",
            "excluded": "an accepted role edge between the same source and target",
        },
        "deleted": len(rows),
        "deleted_by_source": by_source,
        "deleted_by_capability": dict(sorted(by_capability.items())),
        "deleted_linked": sum(1 for row in rows if row["target_event_id"] is not None),
        "deleted_with_verdict": sum(
            1 for row in rows if row["outcome_verdict"] is not None or row["durability"]
        ),
        "columns": columns,
        "rows": [[row[name] for name in columns] for row in rows],
    }


def restore_rejected_role_capability_edges(
    *, conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    """Undo `_delete_rejected_role_capability_edges`, back to the Brain as it was before.

    Every row its marker kept goes back unchanged (INSERT OR IGNORE by edge_id). The counterfactual
    edges the bridge derived since, between the same source, target and capability, are removed,
    because they replaced those rows; with the accepted rows back, the bridge derives nothing there
    again. The marker stays and records the restore, so the next open does not delete the rows
    again. Restoring `REFUSAL_ROLE_EDGES_MIGRATION` alone brings its rejected role edges back, and
    the bridge would then derive counterfactual edges from those onto the runs that were recorded:
    restore both to return to the state before either."""
    c = conn or _conn()
    close = conn is None
    try:
        found = c.execute(
            "SELECT detail FROM data_migrations WHERE name=?",
            (REJECTED_ROLE_CAPABILITY_EDGES_MIGRATION,),
        ).fetchone()
        if found is None:
            return {"restored": 0, "reason": "not applied on this Brain"}
        detail = json.loads(found[0])
        if detail.get("restored_ts"):
            return {
                "restored": 0,
                "reason": "already restored",
                "restored_ts": detail["restored_ts"],
            }
        columns = detail["columns"]
        insert = (
            f"INSERT OR IGNORE INTO influence_edges ({','.join(columns)}) "
            f"VALUES ({','.join('?' for _ in columns)})"
        )
        replaced = 0
        for values in detail["rows"]:
            row = dict(zip(columns, values))
            replaced += c.execute(
                "DELETE FROM influence_edges WHERE influence_type='capability' AND accepted=0 "
                "AND source_run_id=? AND target_run_id=? AND capability_id=?",
                (row["source_run_id"], row["target_run_id"], row["capability_id"]),
            ).rowcount
        restored = sum(c.execute(insert, values).rowcount for values in detail["rows"])
        detail["restored_ts"] = int(time.time())
        detail["restored"] = restored
        detail["removed_counterfactual"] = replaced
        c.execute(
            "UPDATE data_migrations SET detail=? WHERE name=?",
            (json.dumps(detail, sort_keys=True), REJECTED_ROLE_CAPABILITY_EDGES_MIGRATION),
        )
        c.commit()
        return {
            "restored": restored,
            "of": len(detail["rows"]),
            "removed_counterfactual": replaced,
        }
    finally:
        if close:
            c.close()


def _derive_source(run_id: str, mode: str | None, source: str | None = None) -> str | None:
    if source:
        return source
    rid = run_id or ""
    if rid.startswith("keepalive:"):
        return "keepalive"
    if mode == "remote" or rid.startswith("remote:"):
        return "orchestrator_remote"
    if mode in {"local", "offload", "composer", "full"}:
        return "orchestrator_local"
    return None


def _derive_assignment(source: str | None, assignment: str | None = None) -> str:
    if assignment:
        return assignment
    return "assigned" if source == "keepalive" else "experimental"


def _json_or_none(value) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value.strip() or None
    if not value:
        return None
    return json.dumps(value, sort_keys=True)


def _completion_hash(value) -> str:
    if not isinstance(value, str):
        value = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def _bounded_completion_string(value, redacted: list[str], path: str) -> str:
    text = str(value or "")
    if SECRET_VALUE_RE.search(text):
        redacted.append(path)
        return "[REDACTED]"
    if len(text) > MAX_COMPLETION_STRING_CHARS:
        redacted.append(f"{path}:truncated")
        return text[:MAX_COMPLETION_STRING_CHARS]
    return text


def _sanitize_completion_value(value, redacted: list[str], path: str):
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return _bounded_completion_string(value, redacted, path)
    if isinstance(value, (list, tuple, set)):
        items = list(value)
        if len(items) > MAX_COMPLETION_LIST_ITEMS:
            redacted.append(f"{path}:bounded")
        return [
            _sanitize_completion_value(item, redacted, f"{path}[{index}]")
            for index, item in enumerate(items[:MAX_COMPLETION_LIST_ITEMS])
        ]
    if isinstance(value, dict):
        clean: dict[str, Any] = {}
        for key, item in sorted(value.items(), key=lambda pair: str(pair[0])):
            name = str(key)
            child_path = f"{path}.{name}" if path else name
            if SENSITIVE_COMPLETION_FIELD_RE.search(name):
                redacted.append(child_path)
                continue
            clean[_bounded_completion_string(name, redacted, child_path)] = (
                _sanitize_completion_value(item, redacted, child_path)
            )
        return clean
    return _bounded_completion_string(value, redacted, path)


def _safe_identifier(value, redacted: list[str], path: str) -> str:
    text = _bounded_completion_string(value, redacted, path).strip()
    if text == "[REDACTED]":
        return text
    # IDs may contain pytest path separators, but commands/prose must be retained
    # only by hash so the event cannot become an unbounded command-output sink.
    if not re.fullmatch(r"[A-Za-z0-9_.:/#@+-]{1,192}", text):
        redacted.append(f"{path}:hashed")
        return _completion_hash(text)
    return text


def _sanitize_artifact_refs(value, redacted: list[str]) -> list[dict]:
    rows = list(value or []) if isinstance(value, (list, tuple)) else [value]
    if len(rows) > MAX_COMPLETION_ARTIFACTS:
        redacted.append("artifact_refs:bounded")
    result = []
    for index, row in enumerate(rows[:MAX_COMPLETION_ARTIFACTS]):
        if isinstance(row, str):
            result.append({"artifact_id": _completion_hash(row), "kind": "reference"})
            redacted.append(f"artifact_refs[{index}]:hashed")
            continue
        if not isinstance(row, dict):
            result.append({"artifact_id": _completion_hash(row), "kind": "reference"})
            redacted.append(f"artifact_refs[{index}]:hashed")
            continue
        allowed = {"artifact_id", "kind", "content_hash", "ref_class"}
        unsafe = sorted(set(row) - allowed)
        if unsafe:
            redacted.extend(f"artifact_refs[{index}].{key}" for key in unsafe)
        clean: dict[str, Any] = {}
        for key in sorted(allowed & set(row)):
            item = row.get(key)
            if item in (None, ""):
                continue
            if key == "content_hash":
                text = str(item)
                clean[key] = (
                    text
                    if re.fullmatch(r"(?:sha256:)?[a-fA-F0-9]{64}", text)
                    else _completion_hash(text)
                )
            else:
                clean[key] = _safe_identifier(item, redacted, f"artifact_refs[{index}].{key}")
        if "artifact_id" not in clean:
            clean["artifact_id"] = _completion_hash(row)
        result.append(clean)
    return result


def _sanitize_result_hashes(value, redacted: list[str], path: str) -> dict:
    if not isinstance(value, dict):
        redacted.append(f"{path}:hashed")
        return {"result": _completion_hash(value)}
    result = {}
    for index, (key, item) in enumerate(sorted(value.items(), key=lambda pair: str(pair[0]))):
        if index >= MAX_COMPLETION_LIST_ITEMS:
            redacted.append(f"{path}:bounded")
            break
        name = _safe_identifier(key, redacted, f"{path}.key")
        text = str(item or "")
        result[name] = (
            text if re.fullmatch(r"(?:sha256:)?[a-fA-F0-9]{64}", text) else _completion_hash(item)
        )
    return result


def _sanitize_completion_payload(payload: dict | None) -> tuple[dict, str, int]:
    raw = dict(payload or {})
    redacted: list[str] = []
    rejection_codes = []
    clean: dict[str, Any] = {}
    for key, value in sorted(raw.items()):
        name = str(key)
        if name not in COMPLETION_PAYLOAD_FIELDS:
            if SENSITIVE_COMPLETION_FIELD_RE.search(name):
                redacted.append(name)
            else:
                rejection_codes.append(f"unknown_field:{name}")
            continue
        if name == "artifact_refs":
            clean[name] = _sanitize_artifact_refs(value, redacted)
        elif name == "result_hashes":
            values = list(value or []) if isinstance(value, (list, tuple, set)) else [value]
            if len(values) > MAX_COMPLETION_LIST_ITEMS:
                redacted.append("result_hashes:bounded")
            clean[name] = []
            for index, item in enumerate(values[:MAX_COMPLETION_LIST_ITEMS]):
                text = str(item or "")
                clean[name].append(
                    text
                    if re.fullmatch(r"(?:sha256:)?[a-fA-F0-9]{64}", text)
                    else _completion_hash(item)
                )
        elif name in COMPLETION_NESTED_FIELDS:
            if not isinstance(value, dict):
                rejection_codes.append(f"invalid_object:{name}")
                continue
            unknown_nested = sorted(set(value) - COMPLETION_NESTED_FIELDS[name])
            if unknown_nested:
                rejection_codes.extend(f"unknown_field:{name}.{item}" for item in unknown_nested)
                continue
            nested = _sanitize_completion_value(value, redacted, name)
            if name == "verification" and "result_hashes" in nested:
                nested["result_hashes"] = _sanitize_result_hashes(
                    nested["result_hashes"], redacted, "verification.result_hashes"
                )
            for nested_key in ("trace_key_hash", "proposal_hash", "notes_hash", "version_hash"):
                if name == "result" and nested.get(nested_key):
                    text = str(nested[nested_key])
                    nested[nested_key] = (
                        text
                        if re.fullmatch(r"(?:sha256:)?[a-fA-F0-9]{64}", text)
                        else _completion_hash(text)
                    )
            clean[name] = nested
        elif name == "retry_sequence":
            rows = list(value or []) if isinstance(value, (list, tuple)) else [value]
            if len(rows) > MAX_COMPLETION_LIST_ITEMS:
                redacted.append("retry_sequence:bounded")
            clean_rows = []
            for index, row in enumerate(rows[:MAX_COMPLETION_LIST_ITEMS]):
                if not isinstance(row, dict):
                    rejection_codes.append(f"invalid_object:retry_sequence[{index}]")
                    continue
                unknown_nested = sorted(set(row) - COMPLETION_RETRY_FIELDS)
                if unknown_nested:
                    rejection_codes.extend(
                        f"unknown_field:retry_sequence[{index}].{item}" for item in unknown_nested
                    )
                    continue
                clean_rows.append(
                    _sanitize_completion_value(row, redacted, f"retry_sequence[{index}]")
                )
            clean[name] = clean_rows
        elif name in {
            "changed_path_classes",
            "command_ids",
            "test_ids",
            "capability_ids",
            "role_ids",
            "skill_ids",
            "workflow_ids",
            "acceptance_gate_ids",
            "root_cause_ids",
            "panel_ids",
        }:
            values = list(value or []) if isinstance(value, (list, tuple, set)) else [value]
            if len(values) > MAX_COMPLETION_LIST_ITEMS:
                redacted.append(f"{name}:bounded")
            clean[name] = [
                _safe_identifier(item, redacted, f"{name}[{index}]")
                for index, item in enumerate(values[:MAX_COMPLETION_LIST_ITEMS])
                if item not in (None, "")
            ]
        else:
            clean[name] = _sanitize_completion_value(value, redacted, name)
    if rejection_codes:
        return (
            {
                "rejection_codes": rejection_codes[:MAX_COMPLETION_LIST_ITEMS],
                "redacted_fields": sorted(set(redacted))[:MAX_COMPLETION_LIST_ITEMS],
            },
            "rejected",
            len(redacted),
        )
    if redacted:
        clean["redacted_fields"] = sorted(set(redacted))[:MAX_COMPLETION_LIST_ITEMS]
    encoded = json.dumps(clean, sort_keys=True, separators=(",", ":"), default=str)
    if len(encoded.encode("utf-8")) > MAX_COMPLETION_EVENT_BYTES:
        return (
            {
                "rejection_codes": ["event_size_limit"],
                "redacted_fields": sorted(set(redacted))[:MAX_COMPLETION_LIST_ITEMS],
            },
            "rejected",
            len(redacted),
        )
    return clean, ("redacted" if redacted else "accepted"), len(redacted)


def _normalize_completion_producer(producer: str) -> str:
    value = str(producer or "").strip().lower().replace("-", "_")
    aliases = {
        "role_adjudicator": "role-adjudicator",
        "feedback.execution_attempt": "feedback.execution_attempt",
        "feedback.record_run": "feedback.record_run",
        "feedback.record_outcome": "feedback.record_outcome",
        "feedback.record_role_run": "feedback.record_role_run",
        "feedback.record_skill_invocation": "feedback.record_skill_invocation",
    }
    if value in aliases:
        return aliases[value]
    if value in VALID_COMPLETION_PRODUCERS:
        return value
    if value.startswith("langsmith"):
        return "langsmith"
    if value.startswith("ledger"):
        return "ledger"
    if value.startswith("keepalive"):
        return "keepalive"
    return "other"


def _normalize_completion_status(status: str | None) -> str:
    value = str(status or "").strip().lower().replace("-", "_")
    if value in VALID_COMPLETION_STATUSES:
        return value
    if value in SUCCESSFUL_ATTEMPT_STATUSES or value.startswith("pass"):
        return "succeeded" if value not in {"pass", "passed"} else "pass"
    if value.upper() in VERIFIER_FAILURES or value.startswith(("fail", "error")):
        return "fail"
    if value in {"blocked", "block"}:
        return "fail"
    if value in {"concerns", "needsreview", "needs_review"}:
        return "needs_review"
    return "unknown" if value else "recorded"


def _completion_event_id(
    run_id: str,
    event_type: str,
    phase: str,
    producer: str,
    attempt_id: str | None = None,
    capability_id: str | None = None,
    capability_version_id: str | None = None,
) -> str:
    identity = "|".join(
        str(item or "")
        for item in (
            COMPLETION_EVENT_SCHEMA_VERSION,
            run_id,
            attempt_id,
            event_type,
            phase,
            producer,
            capability_id,
            capability_version_id,
        )
    )
    return "event:" + hashlib.sha256(identity.encode()).hexdigest()[:32]


def _merge_completion_payload(existing: dict, incoming: dict) -> dict:
    merged = dict(existing or {})
    for key, value in incoming.items():
        if isinstance(value, list) and isinstance(merged.get(key), list):
            combined = merged[key] + value
            seen, unique = set(), []
            for item in combined:
                marker = json.dumps(item, sort_keys=True, default=str)
                if marker not in seen:
                    seen.add(marker)
                    unique.append(item)
            merged[key] = unique[:MAX_COMPLETION_LIST_ITEMS]
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    return merged


def _latest_completion_event_id(c: sqlite3.Connection, run_id: str) -> str | None:
    row = c.execute(
        "SELECT event_id FROM completion_events WHERE run_id=? "
        "ORDER BY CASE phase WHEN 'durability' THEN 5 WHEN 'outcome' THEN 4 "
        "WHEN 'verification' THEN 3 WHEN 'execution' THEN 2 ELSE 1 END DESC, "
        "updated_ts DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    return row[0] if row else None


def _record_completion_event_in_conn(
    c: sqlite3.Connection,
    run_id: str,
    *,
    event_type: str,
    phase: str,
    producer: str,
    attempt_id: str | None = None,
    capability_id: str | None = None,
    capability_version_id: str | None = None,
    status: str | None = None,
    payload: dict | None = None,
    event_id: str | None = None,
    timestamp: int | None = None,
) -> dict:
    if not run_id or not event_type or not phase or not producer:
        raise ValueError("completion event requires run_id, event_type, phase, and producer")
    event_type = str(event_type).strip().lower().replace("-", "_")
    phase = str(phase).strip().lower().replace("-", "_")
    if event_type not in VALID_COMPLETION_EVENT_TYPES:
        raise ValueError(f"invalid completion event_type={event_type!r}")
    if phase not in VALID_COMPLETION_PHASES:
        raise ValueError(f"invalid completion phase={phase!r}")
    producer = _normalize_completion_producer(producer)
    status = _normalize_completion_status(status)
    if len(str(run_id)) > 512 or (attempt_id and len(str(attempt_id)) > 512):
        raise ValueError("completion event identity exceeds 512 characters")
    if bool(capability_id) != bool(capability_version_id):
        raise ValueError("completion capability lineage requires both identity and version")
    event_id = event_id or _completion_event_id(
        run_id,
        event_type,
        phase,
        producer,
        attempt_id,
        capability_id,
        capability_version_id,
    )
    prior = c.execute(
        "SELECT payload_json,created_ts,capability_id,capability_version_id "
        "FROM completion_events WHERE event_id=?",
        (event_id,),
    ).fetchone()
    if prior and (prior[2], prior[3]) != (capability_id, capability_version_id):
        raise ValueError(f"immutable capability identity changed for {event_id}")
    incoming, validation, redactions = _sanitize_completion_payload(payload)
    if prior and validation != "rejected":
        try:
            incoming = _merge_completion_payload(json.loads(prior[0]), incoming)
            incoming, validation, redactions = _sanitize_completion_payload(incoming)
        except (TypeError, ValueError, json.JSONDecodeError):
            pass
    encoded = json.dumps(incoming, sort_keys=True, separators=(",", ":"), default=str)
    content_hash = _completion_hash(encoded)
    now = int(timestamp or time.time())
    created = int(prior[1]) if prior else now
    c.execute(
        "INSERT OR REPLACE INTO completion_events "
        "(event_id,schema_version,run_id,attempt_id,capability_id,capability_version_id,"
        "event_type,phase,producer,status,"
        "validation_status,payload_json,content_hash,redaction_count,created_ts,updated_ts) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            event_id,
            COMPLETION_EVENT_SCHEMA_VERSION,
            run_id,
            attempt_id,
            capability_id,
            capability_version_id,
            event_type,
            phase,
            producer,
            status,
            validation,
            encoded,
            content_hash,
            redactions,
            created,
            now,
        ),
    )
    c.execute(
        "UPDATE influence_edges SET target_event_id=? "
        "WHERE target_run_id=? AND target_event_id IS NULL",
        (event_id, run_id),
    )
    return {
        "event_id": event_id,
        "run_id": run_id,
        "attempt_id": attempt_id,
        "validation_status": validation,
        "content_hash": content_hash,
        "bytes": len(encoded.encode("utf-8")),
    }


@_journaled
def record_completion_event(
    run_id: str,
    *,
    event_type: str = "completion",
    phase: str = "execution",
    producer: str = "orchestrator",
    attempt_id: str | None = None,
    capability_id: str | None = None,
    capability_version_id: str | None = None,
    status: str | None = None,
    payload: dict | None = None,
    event_id: str | None = None,
    timestamp: int | None = None,
) -> dict:
    """Persist one bounded/redacted event in the existing feedback Brain."""
    # ~120 completion events/day; coalesced daily for the same reason as feedback-store. Placed on
    # the PUBLIC entrypoint rather than `_record_completion_event_in_conn`, so the internal helper
    # (called several times inside a single record_run) stays free of ledger work.
    _capability_daily_heartbeat(
        "completion-event-lineage", "invocation", ref="record_completion_event"
    )
    with _conn() as c:
        return _record_completion_event_in_conn(
            c,
            run_id,
            event_type=event_type,
            phase=phase,
            producer=producer,
            attempt_id=attempt_id,
            capability_id=capability_id,
            capability_version_id=capability_version_id,
            status=status,
            payload=payload,
            event_id=event_id,
            timestamp=timestamp,
        )


RUNTIME_AC_GATE_SCHEMA_VERSION = 1
RUNTIME_AC_GATE_STATUSES = {
    "required",
    "planned",
    "missing_spec",
    "executed",
    "skipped",
    "error",
    "materialized",
    "materialization_failed",
}
RUNTIME_AC_ELIGIBILITY_SOURCES = {"none", "label", "spec", "label+spec"}


def _runtime_ac_completion_status(gate_status: str, verifier_verdict: str | None) -> str:
    if gate_status == "executed":
        verdict = str(verifier_verdict or "").strip().upper()
        return {"PASS": "pass", "NEEDS_REVIEW": "needs_review", "FAIL": "fail"}.get(
            verdict, "unknown"
        )
    return {
        "required": "pending",
        "planned": "planned",
        "missing_spec": "fail",
        "skipped": "skipped",
        "error": "error",
        "materialized": "succeeded",
        "materialization_failed": "fail",
    }[gate_status]


def _runtime_ac_event_id(target: str, gate_status: str, timestamp_ns: int) -> str:
    identity = (
        f"runtime-ac-gate-v{RUNTIME_AC_GATE_SCHEMA_VERSION}|{target}|{gate_status}|{timestamp_ns}"
    )
    return "event:runtime-ac-gate:" + hashlib.sha256(identity.encode()).hexdigest()[:24]


def _record_runtime_ac_gate_event_in_conn(
    c: sqlite3.Connection,
    *,
    target: str,
    gate_status: str,
    required: bool,
    dry_run: bool,
    eligibility_source: str = "none",
    eligibility_refs: list[str] | tuple[str, ...] | None = None,
    spec_path: str | None = None,
    spec_hash: str | None = None,
    spec_path_matches_target: bool | None = None,
    blocking: bool = False,
    terminal_reason: str | None = None,
    closer_run_id: str | None = None,
    verifier_run_id: str | None = None,
    verifier_verdict: str | None = None,
    materialization_source: str | None = None,
    materialization_status: str | None = None,
    materialization_run_id: str | None = None,
    shadow_only: bool = False,
    spec_authored: bool = False,
    observed_head_sha: str | None = None,
    false_fail_audit: bool | None = None,
    audit_evidence: list[dict] | None = None,
    head_failure: dict | None = None,
    event_id: str | None = None,
    timestamp: int | None = None,
) -> dict:
    """Persist one exact runtime-AC gate observation in the canonical event plane.

    This is deliberately an extension of ``completion_events`` rather than a
    second telemetry log.  The closer run id is the durable join to delivery and
    durability outcomes; those late-arriving fields are read back below.
    """
    target = str(target or "").strip()
    gate_status = str(gate_status or "").strip().lower()
    eligibility_source = str(eligibility_source or "none").strip().lower()
    if not target:
        raise ValueError("runtime-AC gate event requires target")
    if gate_status not in RUNTIME_AC_GATE_STATUSES:
        raise ValueError(f"invalid runtime-AC gate status={gate_status!r}")
    if eligibility_source not in RUNTIME_AC_ELIGIBILITY_SOURCES:
        raise ValueError(f"invalid runtime-AC eligibility source={eligibility_source!r}")
    if spec_hash and not re.fullmatch(r"(?:sha256:)?[a-fA-F0-9]{64}", str(spec_hash)):
        raise ValueError("runtime-AC spec_hash must be a SHA-256 digest")
    normalized_verdict = str(verifier_verdict or "").strip().upper() or None
    if gate_status == "executed" and normalized_verdict not in {
        "PASS",
        "NEEDS_REVIEW",
        "FAIL",
    }:
        raise ValueError("executed runtime-AC event requires PASS/NEEDS_REVIEW/FAIL verdict")

    downstream = None
    if closer_run_id:
        downstream = c.execute(
            "SELECT COALESCE(adjudicated_verdict,verifier_verdict),merged,durability "
            "FROM outcomes WHERE run_id=?",
            (closer_run_id,),
        ).fetchone()
    event_id = event_id or _runtime_ac_event_id(target, gate_status, time.time_ns())
    event_run_id = str(
        closer_run_id or f"runtime-ac-gate:{hashlib.sha256(target.encode()).hexdigest()[:24]}"
    )
    gate_payload = {
        "schema_version": RUNTIME_AC_GATE_SCHEMA_VERSION,
        "gate_event_id": event_id,
        "target": target,
        "required": bool(required),
        "dry_run": bool(dry_run),
        "eligibility_source": eligibility_source,
        "eligibility_refs": list(eligibility_refs or []),
        "spec_path": str(spec_path) if spec_path else None,
        "spec_hash": str(spec_hash) if spec_hash else None,
        "spec_path_matches_target": spec_path_matches_target,
        "gate_status": gate_status,
        "blocking": bool(blocking),
        "terminal_reason": terminal_reason,
        "closer_run_id": closer_run_id,
        "verifier_run_id": verifier_run_id,
        "verifier_verdict": normalized_verdict,
        "downstream_verdict": downstream[0] if downstream else None,
        "downstream_merged": (
            bool(downstream[1]) if downstream and downstream[1] is not None else None
        ),
        "downstream_durability": downstream[2] if downstream else None,
        "materialization_source": materialization_source,
        "materialization_status": materialization_status,
        "materialization_run_id": materialization_run_id,
        "shadow_only": bool(shadow_only),
        "spec_authored": bool(spec_authored),
        "observed_head_sha": observed_head_sha,
        "false_fail_audit": false_fail_audit,
        "audit_evidence": audit_evidence or [],
    }
    if head_failure is not None:
        gate_payload["head_failure"] = head_failure
    event = _record_completion_event_in_conn(
        c,
        event_run_id,
        event_type="verification",
        phase="verification",
        producer="runtime_ac_gate",
        status=_runtime_ac_completion_status(gate_status, normalized_verdict),
        payload={
            "acceptance_gate_ids": [event_id],
            "runtime_ac_gate": gate_payload,
        },
        event_id=event_id,
        timestamp=timestamp,
    )
    return {**event, "runtime_ac_gate": gate_payload}


def record_runtime_ac_gate_event(*, busy_timeout_s: float | None = None, **kwargs) -> dict:
    """Public writer for a structured runtime-AC gate event. `busy_timeout_s` lets a detached
    caller wait longer than the default for a held write lock."""
    with _conn() if busy_timeout_s is None else _conn(timeout=float(busy_timeout_s)) as c:
        return _record_runtime_ac_gate_event_in_conn(c, **kwargs)


def runtime_ac_gate_events(*, cutoff_ts: int = 0, limit: int = 1000) -> list[dict]:
    """Read structured gate events with the latest joined closer outcome."""
    with closing(
        sqlite3.connect(Path(DB_PATH).resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    ) as c:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT event_id,run_id,status,validation_status,payload_json,created_ts,updated_ts "
            "FROM completion_events WHERE producer='runtime_ac_gate' AND updated_ts>=? "
            "ORDER BY updated_ts DESC,event_id DESC LIMIT ?",
            (int(cutoff_ts), max(1, int(limit))),
        ).fetchall()
        events = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"])
                gate = dict(payload.get("runtime_ac_gate") or {})
            except (TypeError, json.JSONDecodeError):
                continue
            closer_run_id = gate.get("closer_run_id")
            if closer_run_id:
                outcome = c.execute(
                    "SELECT COALESCE(adjudicated_verdict,verifier_verdict),merged,durability "
                    "FROM outcomes WHERE run_id=?",
                    (closer_run_id,),
                ).fetchone()
                if outcome:
                    gate.update(
                        {
                            "downstream_verdict": outcome[0],
                            "downstream_merged": (
                                bool(outcome[1]) if outcome[1] is not None else None
                            ),
                            "downstream_durability": outcome[2],
                        }
                    )
            events.append(
                {
                    "event_id": row["event_id"],
                    "run_id": row["run_id"],
                    "status": row["status"],
                    "validation_status": row["validation_status"],
                    "created_ts": row["created_ts"],
                    "updated_ts": row["updated_ts"],
                    **gate,
                }
            )
        return events


def _capability_daily_heartbeat(capability_id: str, event_type: str, **kw) -> None:
    """Record that an always-on capability was exercised today.

    Lazy import because `capabilities` imports THIS module — a top-level import would be circular.
    Never raises: the Brain's write path must not be stoppable by a capability-ledger fault. Daily
    coalescing keeps a hot path from growing the ledger without bound (see daily_heartbeat).
    """
    try:
        import capabilities

        capabilities.daily_heartbeat(capability_id, event_type, **kw)
    except Exception:
        pass


def _resolve_capability_versions(capability_ids: list[str]) -> list[str]:
    """Ledger version id per capability, or [] unless EVERY one resolves.

    All-or-nothing on purpose: the influence-edge writer requires identity and version together,
    and a partial list would silently misalign ids with versions. Returns [] rather than guessing
    so an unversioned capability degrades to "unattributed", never to a wrong attribution.
    """
    try:
        import capabilities

        # A lookup, so `load_declared`: a bare `load()` seeds, reconciles and expires rows and
        # writes the shared ledger from inside an influence-edge write to the Brain. Version ids
        # are measured state, so the declared view and the written one agree on every id.
        ledger = capabilities.load_declared(capabilities.REG)
    except Exception:
        return []
    versions = [
        str((ledger.get(cid) or {}).get("capability_version_id") or "") for cid in capability_ids
    ]
    return versions if all(versions) else []


def _record_influence_edge_in_conn(
    c: sqlite3.Connection,
    *,
    target_run_id: str,
    influence_type: str,
    influence_id: str,
    accepted: bool,
    source_run_id: str | None = None,
    source_event_id: str | None = None,
    target_event_id: str | None = None,
    capability_id: str | None = None,
    capability_version_id: str | None = None,
    acceptance_gate_id: str | None = None,
    metadata: dict | None = None,
    allow_unlinked: bool = False,
    timestamp: int | None = None,
) -> dict:
    kind = str(influence_type or "").strip().lower()
    if kind not in VALID_INFLUENCE_TYPES:
        raise ValueError(f"invalid influence_type={influence_type!r}")
    if not target_run_id or not influence_id:
        raise ValueError("influence edge requires target_run_id and influence_id")
    if bool(capability_id) != bool(capability_version_id):
        raise ValueError("influence capability lineage requires both identity and version")
    source_event_id = source_event_id or (
        _latest_completion_event_id(c, source_run_id) if source_run_id else None
    )
    target_event_id = target_event_id or _latest_completion_event_id(c, target_run_id)
    # AN EDGE WITH NO TARGET ENVELOPE CAN NEVER BE CAUSAL EVIDENCE, and until now that was implicit
    # -- you only learned it by reading `capability_causal_evidence`'s `consumed` guard. The sibling
    # `record_capability_consumption` already RAISES on this exact condition; this one inserted
    # silently, and 296 such edges accumulated (measured 2026-08-21), 202 of them created in a single
    # backfill that reported success. They were inert, but five carried PASS/durable and were 100% of
    # `offload`'s measured durable signal until the consumer guard landed.
    #
    # OPT-IN AND DECLARED, never inferred: an unlinked edge is a legitimate ASSOCIATION for advisory
    # role runs, which are written to `runs` but never emit a completion envelope. Those callers pass
    # `allow_unlinked=True` and say why. Everyone else now RAISES, so a new caller cannot create
    # orphans by accident -- which is exactly how the 202 arrived.
    if target_event_id is None and not allow_unlinked:
        raise ValueError(
            f"influence edge for target_run_id={target_run_id!r} has no completion event to point "
            "at, so it can never become causal evidence. If this target is an advisory run that "
            "legitimately emits no envelope, pass allow_unlinked=True and record why"
        )
    edge_identity = "|".join(
        str(item or "")
        for item in (
            source_event_id,
            source_run_id,
            target_run_id,
            capability_id,
            capability_version_id,
            kind,
            influence_id,
            bool(accepted),
        )
    )
    edge_id = "edge:" + hashlib.sha256(edge_identity.encode()).hexdigest()[:32]
    safe_meta, _, _ = _sanitize_completion_payload({"result": metadata or {}})
    metadata_hash = _completion_hash(safe_meta)
    now = int(timestamp if timestamp is not None else time.time())
    c.execute(
        "INSERT INTO influence_edges "
        "(edge_id,schema_version,source_event_id,source_run_id,target_event_id,target_run_id,"
        "capability_id,capability_version_id,influence_type,influence_id,"
        "accepted,counterfactual,acceptance_gate_id,"
        "outcome_verdict,merged,durability,created_ts,propagated_ts,metadata_hash) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(edge_id) DO UPDATE SET "
        "source_event_id=COALESCE(excluded.source_event_id,influence_edges.source_event_id),"
        "source_run_id=COALESCE(excluded.source_run_id,influence_edges.source_run_id),"
        "target_event_id=COALESCE(excluded.target_event_id,influence_edges.target_event_id),"
        "acceptance_gate_id=COALESCE(excluded.acceptance_gate_id,influence_edges.acceptance_gate_id),"
        "metadata_hash=excluded.metadata_hash",
        (
            edge_id,
            COMPLETION_EVENT_SCHEMA_VERSION,
            source_event_id,
            source_run_id,
            target_event_id,
            target_run_id,
            capability_id,
            capability_version_id,
            kind,
            str(influence_id),
            int(bool(accepted)),
            int(not bool(accepted)),
            acceptance_gate_id,
            None,
            None,
            None,
            now,
            None,
            metadata_hash,
        ),
    )
    return {"edge_id": edge_id, "accepted": bool(accepted), "counterfactual": not bool(accepted)}


@_journaled
def record_influence_edge(*, lock_deadline: float | None = None, **kwargs) -> dict:
    with _conn() if lock_deadline is None else _conn(deadline=lock_deadline) as c:
        if lock_deadline is not None:
            c.execute("BEGIN IMMEDIATE")
        edge = _record_influence_edge_in_conn(c, **kwargs)
        _propagate_outcome_lineage_in_conn(c, kwargs["target_run_id"])
        return edge


def record_capability_consumption(
    *,
    capability_id: str,
    capability_version_id: str,
    source_run_id: str,
    target_run_id: str,
    accepted: bool,
    producer: str = "orchestrator",
    acceptance_gate_id: str | None = None,
    attempt_id: str | None = None,
    receipt_ref: str | None = None,
) -> dict:
    """Record a version-exact producer-to-consumer edge.

    The target must already have a completion event, so a caller cannot claim
    consumption for an unobserved downstream run. Later outcomes reconcile over
    this exact edge without rewriting it.
    """
    if accepted and not receipt_ref:
        raise ValueError("compiled capability consumption requires a consumer receipt")
    with _conn() as c:
        target_event_id = _latest_completion_event_id(c, target_run_id)
        if not target_event_id:
            raise ValueError(
                f"capability consumption target has no completion event: {target_run_id}"
            )
        source_event = _record_completion_event_in_conn(
            c,
            source_run_id,
            event_type="completion",
            phase="artifact",
            producer=producer,
            attempt_id=attempt_id,
            capability_id=capability_id,
            capability_version_id=capability_version_id,
            status="succeeded",
            payload={
                "capability_ids": [capability_id],
                "result": {"version_hash": capability_version_id, "accepted": accepted},
                "artifact_refs": (
                    [{"artifact_id": receipt_ref, "kind": "consumer_receipt"}]
                    if receipt_ref
                    else []
                ),
            },
        )
        edge = _record_influence_edge_in_conn(
            c,
            source_event_id=source_event["event_id"],
            source_run_id=source_run_id,
            target_event_id=target_event_id,
            target_run_id=target_run_id,
            capability_id=capability_id,
            capability_version_id=capability_version_id,
            influence_type="capability",
            influence_id=capability_version_id,
            accepted=accepted,
            acceptance_gate_id=acceptance_gate_id,
            metadata={"accepted": accepted, "version_hash": capability_version_id},
        )
        _propagate_outcome_lineage_in_conn(c, target_run_id)
        return {
            **edge,
            "source_event_id": source_event["event_id"],
            "target_event_id": target_event_id,
        }


# What outcome ingest writes when a delegate's target issue closed through a PR that no candidate
# branch of the run produced (`outcomes.state_to_outcome`). The run may have opened that PR on a
# branch it chose, or another agent or a person may have, and nothing the ingest can see says which.
# So the row is terminal (the run leaves the pending set) and carries no verdict and no merge state.
UNATTRIBUTED_CLOSING_PR = "unattributed_closing_pr"

# What outcome ingest writes when a REMOTE DELEGATION's PR settled (merged or closed) and the
# delegation cannot be shown to have produced it (`outcomes._delegated_pr_state`): the PR was
# settled before the agent label was applied, or the delegated agent's keepalive runner has no
# completed round on it since the label. Until 2026-10-04 such a PR was credited to whatever agent
# the label named; all 9 merged orchestrator_remote PASS rows were of this kind (other lanes' work,
# or nobody's). Same shape as UNATTRIBUTED_CLOSING_PR: terminal, no verdict, no merge state.
UNATTRIBUTED_DELEGATION = "unattributed_delegation"

# What outcome ingest writes when a LOCAL run's own PR closed unmerged and GitHub's complete answer
# cannot tie a PR linked to the run's issue that carries the closed PR's head commit to the run
# (`outcomes.judge_replacement`): several merged PRs carry it, a list that could hold it was cut
# short, or the run or its closed PR cannot be placed in time (no start, no creation time, or a PR
# opened before the run started, so not shown to be the run's). Since 2026-10-05 a single merged
# carrier of a PR the run opened is the run's PASS (the lanes rehome a PR at the same head) and no
# carrier is its FAIL; this class is what remains, terminal and scored by no learner.
UNATTRIBUTED_REPLACEMENT = "unattributed_replacement"

# What outcome ingest writes when a KEEPALIVE run's own PR closed unmerged and a PR linked to its
# issue carries the closed PR's head commit (`outcomes.judge_keepalive_replacement`): merged after it
# opened (the opener lane's rehome), merged before it opened (a duplicate of delivered work), or
# still open. A keepalive run IS its PR, and the carrier is recorded as its own keepalive run, so the
# work's verdict is that run's: a PASS here would count one delivery twice, and the FAIL written
# until 2026-10-11 counted it as a failure. Measured that day: 16 of the 99 named-agent keepalive
# FAILs of the 90 days were such PRs (14 rehomes, 2 duplicates), and every carrier with a Brain row
# had its own PASS. Terminal, no verdict, scored by no learner. The merge state stays False: the PR
# itself did not merge.
CARRIED_BY_OTHER_PR = "carried_by_other_pr"

# What the durability sweep writes for a merged outcome whose merge it cannot identify as THIS run's
# (`durability_sweep.find_merge`): no merge on the run's own branch, several, one that landed before
# the run started, or no repository target at all. Whether such a merge HELD can never be judged, so
# the row leaves the pending set for good (DURABILITY_UNJUDGEABLE, a value no verdict uses) and stops
# counting as a provisional PASS (the class, below). Unknown is not false: it is never a FAIL either.
# Before 2026-10-04 these rows were re-skipped by every sweep, while `_is_success('pending', 'PASS')`
# scored 27 of them as successes. Since 2026-10-05 the class also closes a merge GitHub did not
# answer about (its lookup, or its revert check) within `durability_sweep.RETRY_HORIZON_DAYS` of
# the first run that asked, which until then stayed pending, and scoring, forever.
DURABILITY_UNJUDGEABLE = "unjudgeable"
UNJUDGEABLE_MERGE = "unjudgeable_merge"

# What the durability sweep writes for a merge whose broke-later check never read the fix PRs merged
# after it: no run reached it within `durability_sweep.RETRY_HORIZON_DAYS` of the first that
# tried. Whether it held is unknown, so it closes as DURABILITY_UNJUDGEABLE and trains nothing. Until
# 2026-10-04 such a merge was recorded `durable`: 436 rows whose read was cut at 200 best matches.
BROKE_LATER_UNCHECKED = "broke_later_unchecked"

# What the durability sweep writes for a merge a later fix PR NAMES without stating that it repairs
# it (`durability_sweep.reference_relation`): a sibling, a rebase base, a link in a list, said in a
# way the rule cannot read. Whether the merge held is unknown, so it closes as
# DURABILITY_UNJUDGEABLE and trains nothing. Until 2026-10-12 any such mention was `broke_later`:
# 87 of 129 naming pairs behind the 134 live rows were not repairs.
BROKE_LATER_UNSTATED = "broke_later_unstated"

# What the durability sweep writes when two stated-repair readers agree the later PR did not repair
# a fault the earlier merge introduced: it added something left out, only referred to it, or the
# readers split. Whether the merge held is unknown for training, so it closes as
# DURABILITY_UNJUDGEABLE and trains nothing. Until 2026-12-24 a wording match alone was `broke_later`.
BROKE_LATER_NOT_REPAIRED = "broke_later_not_repaired"

# What `review_outcomes` writes for a lane-judge run that no outcome rule can ever grade (2026-12-16):
# a decision kind with no rule (closer `repair` / `evidence`, opener `park`), a `followup` the closer
# never filed or routed to `[backlog]`, a closer `close` on a PR that closed unmerged, or a judge run
# that left no recorded decision a day after it ran (it failed, answered unusably, was superseded by
# a re-judge, was not acted on, or was another judge kind such as park triage). Nothing will write an
# outcome for such a run, so with no row it read as waiting forever: 1,830 of feedback-store's 2,353
# `open` runs on 2026-12-16. Terminal, no verdict, scored by no learner. Unlike the classes above it
# is not final: `review_outcomes.label` recomputes the set every pass and deletes the row of a run
# that a rule or a wait now covers, so a rule added later grades the run it would have graded.
NO_OUTCOME_RULE = "no_outcome_rule"

# What `review_outcomes` writes for a lane-judge run recorded from a lane state no production seat
# runs on (2026-12-16): a dry run or a test of closer-core / opener-core that redirected the lane's
# state (`CLOSER_CORE_STATE`, a temp directory) but not its Brain, so its judge offloads landed in the
# live Brain. 25 such runs on the owner's Brain that day (13 of them in feedback-store's `open`):
# session dry runs from scratchpad state directories and the closer's own tests (`stranske/demo#N`).
# Its decision is recorded in no production ledger and acted on by no seat, so nothing will ever
# grade it, and it says nothing about the judge in production. Terminal, no verdict, scored by no
# learner. The production seats are this machine's lane states and the hosted seat's same paths
# under the runner's home (`review_outcomes.seat_states`); the lanes keep new ones out of the Brain
# by writing a dry run's Brain beside its state (closer_core.isolate_brain).
NON_PRODUCTION_RUN = "non_production_run"

# What outcome ingest writes when a local-loop round closed with `productive=False`
# (`local_loop.Tick.close_round`: pushed nothing, ticked no box, did not heal CI) and the PR later
# merged (typically via a later round or another agent). Without this class, `outcomes.ingest_outcomes`
# credited every local run on the PR with the merge's PASS/durable verdict, scoring rounds that
# contributed nothing as 1.0 in `relearn_quality` (359 of 695 unproductive rounds on 2026-12-23).
# Terminal, no verdict, no merge state, excluded from all learners — never turned into a FAIL.
UNPRODUCTIVE_LOCAL_ROUND = "unproductive_local_round"

# Failure classes whose outcome says nothing about the agent that ran, so NO learner may score them:
# the environment killed the run (`transient_infra`, from `mark_transient_infra`), the target
# closed through a PR the run cannot be shown to have produced, a delegation's PR settled without
# the delegated agent's work on it, a closed PR's replacement cannot be told apart
# (`UNATTRIBUTED_REPLACEMENT`), a keepalive PR's work is carried by another PR whose own run holds
# its verdict (`CARRIED_BY_OTHER_PR`), the merge a row recorded cannot be identified as the run's
# own (`UNJUDGEABLE_MERGE`), no fix-PR read reached it (`BROKE_LATER_UNCHECKED`), or a fix PR
# named it without stating a repair (`BROKE_LATER_UNSTATED`), readers did not both confirm a fault
# repair (`BROKE_LATER_NOT_REPAIRED`), or no outcome rule can grade a
# lane-judge run (`NO_OUTCOME_RULE`), or the run came from a dry run or a test, not a production
# seat (`NON_PRODUCTION_RUN`), or a local-loop round closed unproductive before a later round
# merged the PR (`UNPRODUCTIVE_LOCAL_ROUND`). ONE set:
# relearn's SQL reads it, relearn_quality and
# exploration_review read it through `_has_outcome_evidence`, and the capability tally reads it
# inside NONATTRIBUTABLE_FAILURE_CLASSES. The route learners named `transient_infra`
# alone until 2026-10-04, so 15 closed-issue rows whose issue a merged PR had closed were labelled
# full failures (3 inside the scored population then), at least 4 of them the runs' own merged PRs.
# "" is deliberately absent: an unclassified FAIL is an attributed verdict to these learners.
LEARNING_EXCLUDED_FAILURE_CLASSES = frozenset(
    {
        "transient_infra",
        UNATTRIBUTED_CLOSING_PR,
        UNATTRIBUTED_DELEGATION,
        UNATTRIBUTED_REPLACEMENT,
        CARRIED_BY_OTHER_PR,
        UNJUDGEABLE_MERGE,
        BROKE_LATER_UNCHECKED,
        BROKE_LATER_UNSTATED,
        BROKE_LATER_NOT_REPAIRED,
        NO_OUTCOME_RULE,
        NON_PRODUCTION_RUN,
        UNPRODUCTIVE_LOCAL_ROUND,
    }
)

# Failure classes that must never train as capability incapability (§2): the classes above and the
# UNCLASSIFIED bulk, every sweep-adjudicated lifecycle closure ("remote keepalive PR closed
# unmerged") that nothing ever judged on its merits. Derived from the set above, so a class excluded
# from route learning cannot be counted as a capability failure. Consumed by
# `capability_causal_evidence`'s tally_class — the ONE predicate both `_causal_readiness` and
# `reconcile_causal_lifecycle` count from, so the two can never drift.
NONATTRIBUTABLE_FAILURE_CLASSES = frozenset({""}) | LEARNING_EXCLUDED_FAILURE_CLASSES

CAPABILITY_REGRESSION_DURABILITY = {
    "reverted",
    "reworked",
    "reopened",
    "broke_later",
    "abandoned",
}


# WHAT AN OUTCOME ROW SAYS, DEFINED ONCE. `capability_causal_evidence` (the lifecycle's tally) and
# `capability_effectiveness` (the accepted-vs-counterfactual comparison) read the same edges and the
# same `outcomes` rows, and until 2026-10-11 each wrote its own predicates. They disagreed on two
# populations of one Brain: a merge still awaiting the durability sweep (PASS/pending) was terminal
# and non-durable in the second and not terminal in the first, and a merge the fleet verifier
# marked NON_PASS was a durable success in the second and a failure in the first. Both take these.
def _outcome_present(*, verifier_verdict, adjudicated_verdict, merged, durability) -> bool:
    return any(v is not None for v in (verifier_verdict, adjudicated_verdict, merged, durability))


# closer-core's issue-closure rows (`closer_core.record_outcomes`): the run is the closure, its target
# the ISSUE, `merged` unset, the closing PR named in the note. durability_sweep judges a pending one
# from that PR (`durability_sweep.CLOSURE_NOTE_RE`). ONE definition for the sweep's selection and for
# `capability_effectiveness._classify`, so `awaiting_sweep` means exactly "the sweep will read it".
CLOSURE_TASK_TYPE = "issue_closure"
CLOSURE_RUN_PREFIX = "closer-core:"


def is_sweepable_closure(run_id, *, merged, durability) -> bool:
    """A closer-core closure row still waiting for durability_sweep (merged unset, label pending)."""
    return (
        str(run_id or "").startswith(CLOSURE_RUN_PREFIX)
        and merged is None
        and str(durability or "pending").lower() == "pending"
    )


def outcome_is_terminal(*, verifier_verdict, adjudicated_verdict, merged, durability) -> bool:
    """The outcome will not change: a judged durability, or a failure verdict.

    A merge stays `pending` until `durability_sweep` judges it, so PASS/pending is NOT terminal: read
    as one, every merge still in the sweep's grace window counts as a non-durable result. A FAIL is
    final whatever the durability, and so is a verifier failure under an adjudicated PASS."""
    d = str(durability or "").lower() or None
    verdict = str(adjudicated_verdict or verifier_verdict or "").upper()
    return _outcome_present(
        verifier_verdict=verifier_verdict,
        adjudicated_verdict=adjudicated_verdict,
        merged=merged,
        durability=durability,
    ) and bool(
        d not in (None, "pending")
        or verdict.startswith("FAIL")
        or str(verifier_verdict or "").upper() in VERIFIER_FAILURES
    )


def _closer_stage_rewards(conn: sqlite3.Connection, task_type: str) -> dict[str, float]:
    """Independent stage acceptance, separate from merge/durability labels.

    Only registered closer categories and native validator events qualify. Raw
    completion, provider failures, uncertainty and missing measurements do not.
    """
    if task_type not in {"closer_interpret", "closer_exception", "closer_repair"}:
        return {}
    rewards: dict[str, float] = {}
    rows = conn.execute(
        "SELECT e.run_id,e.producer,e.status,e.payload_json,r.routing_metadata,r.agent "
        "FROM completion_events e JOIN runs r ON r.run_id=e.run_id "
        "WHERE r.task_type=? AND e.event_type='closer_stage' AND e.phase='verification' "
        "AND e.validation_status='accepted' ORDER BY e.updated_ts DESC,e.event_id DESC",
        (task_type,),
    )
    for run_id, producer, status, raw, raw_metadata, agent in rows:
        if run_id in rewards or producer not in {
            "closer_disposition.integrate_ordinary",
            "closer_dispatcher.response_binding",
        }:
            continue
        try:
            payload = json.loads(raw).get("closer_stage", {})
            metadata = json.loads(raw_metadata or "{}")
            accepted = payload.get("accepted")
            if (
                type(accepted) is not bool
                or payload.get("independent_validation") is not True
                or payload.get("validator") != producer
                or payload.get("task_category") != task_type
                or payload.get("agent") != agent
                or payload.get("requested_profile_id") != metadata.get("selected_profile_id")
                or str(payload.get("target", "")).casefold()
                != str(metadata.get("subject_id", "")).casefold()
                or not metadata.get("subject_id")
                or not re.fullmatch(r"[0-9a-f]{40}", str(payload.get("head_sha", "")))
                or not re.fullmatch(r"[0-9a-f]{64}", str(payload.get("basis_digest", "")))
                or status != ("pass" if accepted else "fail")
            ):
                continue
        except (ValueError, TypeError, AttributeError):
            continue
        rewards[run_id] = float(accepted)
    return rewards


def outcome_is_durable_success(
    *, verifier_verdict, adjudicated_verdict, merged, durability
) -> bool:
    """A verified success that held: PASS, no verifier failure, merged, judged durable.

    `NON_PASS` is the fleet verifier's verdict on the merged commit (CI failed, or a provider did
    not pass it), so a merge it marks is not a verified success however the merge was adjudicated.
    On the owner's Brain (2026-10-11) such merges regressed 6 of 65 times against 2 of 79 for a
    verifier PASS."""
    verdict = str(adjudicated_verdict or verifier_verdict or "").upper()
    return bool(
        verdict.startswith("PASS")
        and str(verifier_verdict or "").upper() not in VERIFIER_FAILURES
        and merged
        and str(durability or "").lower() == "durable"
    )


def run_subject_id(routing_metadata, target, run_id) -> str:
    """The work SUBJECT behind a run: what repeats when the same work is attempted again.

    Run ids are per attempt, so counting them makes N retries of one stuck issue N observations.
    The subject is an explicit `causal_context.subject_id` (top level or under `profile_decision`),
    else a `subject_id` in the routing metadata, else `runs.target`, else the run id. Both readers
    of capability edges key subjects with this. Until 2026-10-12 `capability_effectiveness` parsed
    the run id instead, which never parsed a local run id (`stranske__Repo_20-gemini-<ns>`), so two
    attempts at one issue counted as two subjects, and keyed `offload:<agent>:<ns>` by the agent."""
    metadata = _routing_metadata_dict(routing_metadata)
    # Only the top level is guaranteed a dict; a nested value of another type is absent, never a
    # crash that takes down every report reading these edges.
    decision = metadata.get("profile_decision")
    causal_context = metadata.get("causal_context") or (
        decision.get("causal_context") if isinstance(decision, dict) else None
    )
    if not isinstance(causal_context, dict):
        causal_context = {}
    return str(causal_context.get("subject_id") or metadata.get("subject_id") or target or run_id)


def role_target_kind(capability_id: str, target_role_name: str | None) -> str:
    """What a capability edge onto a ROLE run is: never evidence about the capability.

    A role run is advisory: it proposes and never delivers. Whatever outcome it holds is a copy of
    the acting run's (`_propagate_outcome_lineage_in_conn`), and the acting run carries the
    capability's own edge (`record_run`'s inheritance, the bridge's backfill). `advisory_self` is the
    role's own capability on its run (§2: evaluator traces are non-worker); `role_association` is
    any other capability on it, which the 2026-08-21 decision keeps as an association (the `offload`
    that produced the proposal). "" means the target is not a role run."""
    role = str(target_role_name or "")
    if not role:
        return ""
    return "advisory_self" if capability_id == f"role-{role}" else "role_association"


def experiment_member_target(routing_metadata: str | dict | None) -> bool:
    """Whether a run is an abcd experiment MEMBER run, which has no outcome path by design.

    `exp_abcd` tells every member to commit on an isolated branch and never push or open a PR, and
    judges it in `evaluations_v2`, never in `outcomes`. Delivery credit, when a winner delivers,
    belongs to the SYNTHESIS run (`synthesis_promotion.default_mirror_outcome`), so an edge onto a
    member run can never resolve. MEASURED 2026-10-12 on a copy of the live Brain and the live
    mirror's experiments: 15 member runs, 0 outcomes; of 257 promotions none reached
    `delegated_or_pr`; no `exp/*` branch ever became a PR in the seven repos experiments ran on.
    A synthesis run carries the base member's identity too, marked by `synthesis_base_member_id`,
    and is not a member run."""
    meta = (
        routing_metadata
        if isinstance(routing_metadata, dict)
        else _routing_metadata_dict(routing_metadata)
    )
    return bool(
        meta.get("experiment_identity_version") == 2
        and meta.get("experiment_member_id")
        and "synthesis_base_member_id" not in meta
        and not meta.get("promotion_resume")
    )


def capability_causal_evidence(
    capability_id: str,
    capability_version_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> list[dict]:
    """Derive lifecycle evidence from exact stored joins, never caller summaries.

    A row is consumed only when an accepted influence edge names the immutable
    capability version *and* points at an accepted target completion event for
    the same run. Outcome, durability, regression, rework, subject, cost, and
    profile-attempt lineage are then read from their authoritative tables.
    """
    if not capability_id or not capability_version_id:
        raise ValueError("capability evidence requires identity and version")
    c = conn or _conn()
    close = conn is None
    prior_row_factory = c.row_factory
    try:
        c.row_factory = sqlite3.Row
        rows = c.execute(
            "SELECT ie.edge_id,ie.source_event_id,ie.source_run_id,"
            "ie.target_event_id,ie.target_run_id,ie.accepted,ie.counterfactual,"
            "ie.acceptance_gate_id,ie.created_ts,ie.propagated_ts,"
            "te.validation_status target_validation_status,te.updated_ts target_event_ts,"
            "r.target,r.task_type,r.routing_metadata,r.role_name target_role_name,"
            "o.verifier_verdict,o.adjudicated_verdict,o.merged,o.ci_status,"
            "o.durability,o.durability_checked_ts,o.failure_class,"
            "co.tokens_in,co.tokens_out,co.cost_usd,co.latency_s "
            "FROM influence_edges ie "
            "LEFT JOIN completion_events te ON te.event_id=ie.target_event_id "
            "AND te.run_id=ie.target_run_id "
            "LEFT JOIN runs r ON r.run_id=ie.target_run_id "
            "LEFT JOIN outcomes o ON o.run_id=ie.target_run_id "
            "LEFT JOIN costs co ON co.run_id=ie.target_run_id "
            "WHERE ie.capability_id=? AND ie.capability_version_id=? "
            "ORDER BY ie.created_ts,ie.edge_id",
            (capability_id, capability_version_id),
        ).fetchall()
        evidence: list[dict] = []
        for row in rows:
            subject_id = run_subject_id(
                row["routing_metadata"], row["target"], row["target_run_id"]
            )
            attempts = [
                item[0]
                for item in c.execute(
                    "SELECT attempt_id FROM execution_attempts WHERE run_id=? "
                    "ORDER BY attempt_ordinal,attempt_id",
                    (row["target_run_id"],),
                ).fetchall()
            ]
            durability = str(row["durability"] or "").lower() or None
            verdict = str(row["adjudicated_verdict"] or row["verifier_verdict"] or "").upper()
            consumed = bool(
                row["accepted"]
                and row["target_event_id"]
                and row["target_validation_status"] == "accepted"
            )
            outcome = {
                key: row[key]
                for key in ("verifier_verdict", "adjudicated_verdict", "merged", "durability")
            }
            outcome_present = _outcome_present(**outcome)
            verifier_fail = str(row["verifier_verdict"] or "").upper() in VERIFIER_FAILURES
            terminal_outcome = outcome_is_terminal(**outcome)
            durable_success = consumed and outcome_is_durable_success(**outcome)
            # THE TALLY CLASS — the one predicate every alpha/beta consumer counts from.
            # A failure must be ATTRIBUTABLE, symmetric with how strong durable_success is:
            # a regression durability, a VERIFIER's FAIL, or an adjudicated FAIL carrying a
            # named non-infra failure_class. A terminal row with none of those is lifecycle
            # churn (the measured case: 96 remote keepalive PRs closed unmerged, blanket
            # adjudicated FAIL/abandoned with failure_class=None, each counted against
            # role-triage until its routing prior read ~1/106 and its gate said "104
            # failure(s) over the max of 0" — trained toward zero from non-failures).
            # An edge whose TARGET is the capability's own role run is an advisory trace
            # (§2: evaluator/verifier traces are non-worker) — the role registry's naming
            # convention role-<name> is asserted by selftest, not assumed. Any OTHER capability
            # on a role run (the `offload` that produced the proposal) is a role association:
            # the outcome a role run holds is a copy of its acting run's, and the acting run
            # carries that capability's own edge, so tallying it counts one delivery twice.
            target_role = str(row["target_role_name"] or "")
            role_kind = role_target_kind(capability_id, target_role)
            adjudicated_fail = str(row["adjudicated_verdict"] or "").upper().startswith("FAIL")
            adjudicated_pass = str(row["adjudicated_verdict"] or "").upper().startswith("PASS")
            named_class = str(row["failure_class"] or "")
            attributable_failure = bool(
                consumed
                and terminal_outcome
                and not durable_success
                and (
                    # `abandoned` names TWO populations and only one is evidence against the
                    # capability. The durability sweep writes it for a MERGED PR whose whole
                    # diff was agent bookkeeping ("delivered nothing" — the Counter_Risk#791
                    # anti-gaming guard, pinned in durability_sweep's selftest): merged=1,
                    # and it must count. The other population is a run whose PR closed
                    # UNMERGED — fleet churn a sweep blanket-adjudicates FAIL with no named
                    # class; 96 of those trained role-triage's prior to ~1/106. `merged` is
                    # the discriminator the sweep itself relies on.
                    (
                        durability in CAPABILITY_REGRESSION_DURABILITY
                        and (durability != "abandoned" or bool(row["merged"]))
                    )
                    # An adjudicated PASS exempts a verifier failure only after the merge is
                    # confirmed and durability is "durable". Until then, unmerged and pending
                    # rows count as failures. Confirmed rows tally as churn_unattributed, and
                    # the durability branch above still counts later regressions.
                    or (
                        verifier_fail
                        and not (
                            adjudicated_pass and bool(row["merged"]) and durability == "durable"
                        )
                    )
                    or (adjudicated_fail and named_class not in NONATTRIBUTABLE_FAILURE_CLASSES)
                )
            )
            if role_kind:
                tally_class = role_kind
            elif not (consumed and terminal_outcome):
                tally_class = ""
            elif named_class in LEARNING_EXCLUDED_FAILURE_CLASSES:
                # §2: no learner scores these classes, in either direction. The adjudicated-FAIL
                # branch below already refused them; a VERIFIER fail or a regression durability
                # did not, so 11 `transient_infra` runs of agy-runtime-isolation trained its
                # routing prior as failures (beta 20, posterior 0.2 where 0.357 was due;
                # measured 2026-10-12). Checked before success too: an excluded class says the
                # outcome is not the run's own, whatever it was.
                tally_class = "learning_excluded"
            elif durable_success:
                tally_class = "success"
            elif attributable_failure:
                tally_class = "failure"
            else:
                tally_class = "churn_unattributed"
            evidence.append(
                {
                    "edge_id": row["edge_id"],
                    "capability_id": capability_id,
                    "capability_version_id": capability_version_id,
                    "source_event_id": row["source_event_id"],
                    "source_run_id": row["source_run_id"],
                    "target_event_id": row["target_event_id"],
                    "target_run_id": row["target_run_id"],
                    "subject_id": subject_id,
                    "accepted_consumption": consumed,
                    "counterfactual": bool(row["counterfactual"]),
                    "acceptance_gate_id": row["acceptance_gate_id"],
                    "outcome_present": outcome_present,
                    "terminal_outcome": terminal_outcome,
                    "outcome_verdict": verdict or None,
                    "merged": bool(row["merged"]) if row["merged"] is not None else None,
                    "durability": durability,
                    "durable_success": durable_success,
                    "target_role_name": target_role or None,
                    "tally_class": tally_class,
                    "rework": durability == "reworked",
                    "regression": durability in CAPABILITY_REGRESSION_DURABILITY
                    and (durability != "abandoned" or bool(row["merged"])),
                    "failure_class": row["failure_class"],
                    "profile_attempt_ids": attempts,
                    "cost": {
                        "tokens_in": row["tokens_in"],
                        "tokens_out": row["tokens_out"],
                        "cost_usd": row["cost_usd"],
                        "latency_s": row["latency_s"],
                    },
                    "observed_ts": row["durability_checked_ts"]
                    or row["target_event_ts"]
                    or row["propagated_ts"]
                    or row["created_ts"],
                }
            )
        return evidence
    finally:
        if close:
            c.close()
        else:
            c.row_factory = prior_row_factory


def validate_operation_role(operation_role: str | None) -> str:
    """Return a normalized causal role or reject an unsafe producer value."""
    role = str(operation_role or "unknown").strip().lower().replace("-", "_")
    if role not in VALID_OPERATION_ROLES:
        raise ValueError(
            f"invalid operation_role={operation_role!r}; expected one of "
            f"{sorted(VALID_OPERATION_ROLES)}"
        )
    return role


# A PLACEHOLDER IS NOT AN IDENTITY. `SYNTHETIC_ADAPTER_MODEL_RE` only catches `agent:`-prefixed
# routing tags, so a function named `validate_resolved_worker_model` happily accepted `<synthetic>`,
# `unknown`, `none` and `default` -- and Claude's own transcripts really do write `"model":
# "<synthetic>"` on some turns (3 of 1,691 in one session sampled 2026-08-22). Admitting one of
# those as provenance is worse than recording nothing: it makes an unresolved attempt look resolved,
# which is the exact inversion this table exists to prevent. Two shapes are refused, both narrow so
# a real vendor id can never be caught by them: a bracketed marker, and this short literal list.
MODEL_PLACEHOLDERS = frozenset(
    {"unknown", "none", "null", "default", "n/a", "na", "-", "?", "tbd", "synthetic"}
)


def validate_resolved_worker_model(model: str | None) -> str | None:
    """Reject adapter routing tags and placeholders that are not resolved model identities."""
    value = str(model or "").strip()
    if not value:
        return None
    if SYNTHETIC_ADAPTER_MODEL_RE.match(value):
        raise ValueError(f"synthetic adapter tag is not a resolved worker model: {value}")
    bare = value.strip("<>[](){}").strip().lower()
    if value.startswith("<") or value.startswith("["):
        raise ValueError(f"bracketed marker is not a resolved worker model: {value}")
    if bare in MODEL_PLACEHOLDERS:
        raise ValueError(f"placeholder is not a resolved worker model: {value}")
    return value


def derive_operation_role(operation: str | None, operation_role: str | None = None) -> str:
    """Derive a causal role and reject producer claims that contradict known work."""
    op = str(operation or "").strip().lower().replace("-", "_")
    inferred = "unknown"
    if op in LEGACY_EVALUATOR_OPERATIONS or op.startswith("evaluate_"):
        inferred = "evaluator"
    elif op in LEGACY_VERIFIER_OPERATIONS or op.startswith("verify_"):
        inferred = "verifier"
    elif op == "replay" or op.startswith("replay_"):
        inferred = "replay"
    elif op in LEGACY_SYNTHESIZER_OPERATIONS or op.startswith("synthes"):
        inferred = "synthesizer"
    elif op.startswith("role_") or op in {"decompose", "redirect_agent"}:
        inferred = "role_backend"
    elif op in LEGACY_WORKER_OPERATIONS:
        inferred = "worker"
    if operation_role is None or not str(operation_role).strip():
        return inferred
    explicit = validate_operation_role(operation_role)
    if inferred != "unknown" and explicit != inferred:
        raise ValueError(
            f"operation_role={explicit!r} contradicts operation={operation!r} "
            f"(derived role {inferred!r})"
        )
    return explicit


def _successful_attempt_sql(alias: str = "ea") -> str:
    values = ",".join(f"'{status}'" for status in sorted(SUCCESSFUL_ATTEMPT_STATUSES))
    return f"LOWER(COALESCE({alias}.status,'')) IN ({values})"


def _run_model_expr() -> str:
    """SQL expression for the successful resolved worker model only.

    Legacy ``runs.model`` and arbitrary trace models remain readable but cannot act as
    exact worker provenance. This preserves agent-level evidence while preventing judge
    and verifier identities from entering supersession/model-drift logic.
    """
    return (
        "(SELECT ea.resolved_model FROM execution_attempts ea "
        "WHERE ea.run_id=r.run_id AND ea.operation_role='worker' "
        f"AND {_successful_attempt_sql('ea')} AND ea.resolved_model IS NOT NULL "
        "ORDER BY COALESCE(ea.completed_ts,ea.recorded_ts,0) DESC, "
        "ea.attempt_ordinal DESC, ea.attempt_id DESC LIMIT 1)"
    )


def resolved_worker_identity_for_run(
    run_id: str, *, conn: sqlite3.Connection | None = None
) -> dict | None:
    """Return the latest successful worker attempt, never evaluator/verifier identity."""
    c = conn or _conn()
    close = conn is None
    try:
        row = c.execute(
            "SELECT attempt_id, attempt_ordinal, profile_id, requested_provider, "
            "requested_model, selected_model, reported_model, resolved_provider, "
            "resolved_model, fallback_reason, runner_version, cli_version, "
            "status, trace_key, source FROM execution_attempts ea WHERE run_id=? "
            "AND operation_role='worker' AND resolved_model IS NOT NULL AND "
            f"{_successful_attempt_sql('ea')} "
            "ORDER BY COALESCE(completed_ts,recorded_ts,0) DESC, attempt_ordinal DESC, "
            "attempt_id DESC LIMIT 1",
            (run_id,),
        ).fetchone()
    finally:
        if close:
            c.close()
    if not row:
        return None
    keys = (
        "attempt_id",
        "attempt_ordinal",
        "profile_id",
        "requested_provider",
        "requested_model",
        "selected_model",
        "reported_model",
        "resolved_provider",
        "resolved_model",
        "fallback_reason",
        "runner_version",
        "cli_version",
        "status",
        "trace_key",
        "source",
    )
    return dict(zip(keys, row))


def resolved_worker_model_for_run(
    run_id: str, *, conn: sqlite3.Connection | None = None
) -> str | None:
    identity = resolved_worker_identity_for_run(run_id, conn=conn)
    return identity.get("resolved_model") if identity else None


def latest_worker_identity_for_agent(
    agent: str,
    *,
    task_type: str | None = None,
    evidence_only: bool = False,
    conn: sqlite3.Connection | None = None,
) -> dict | None:
    """Latest successful worker provenance, optionally restricted to evidence rows."""
    c = conn or _conn()
    close = conn is None
    clauses = [
        "r.agent=?",
        "ea.operation_role='worker'",
        "ea.resolved_model IS NOT NULL",
        _successful_attempt_sql("ea"),
    ]
    params: list = [agent]
    if task_type is not None:
        clauses.append("r.task_type=?")
        params.append(task_type)
    if evidence_only:
        clauses.append(
            "(EXISTS (SELECT 1 FROM outcomes o WHERE o.run_id=r.run_id) "
            "OR EXISTS (SELECT 1 FROM evaluations e WHERE e.experiment_id=r.experiment_id "
            "AND e.implementer=r.agent))"
        )
    try:
        row = c.execute(
            "SELECT r.run_id, r.ts, ea.attempt_id, ea.profile_id, "
            "ea.requested_provider, ea.requested_model, ea.selected_model, "
            "ea.reported_model, ea.resolved_provider, ea.resolved_model, "
            "ea.runner_version, ea.cli_version, ea.status "
            "FROM runs r JOIN execution_attempts ea "
            "ON ea.run_id=r.run_id WHERE "
            + " AND ".join(clauses)
            + " ORDER BY r.ts DESC, COALESCE(ea.completed_ts,ea.recorded_ts,0) DESC, "
            "ea.attempt_ordinal DESC, ea.attempt_id DESC LIMIT 1",
            params,
        ).fetchone()
    finally:
        if close:
            c.close()
    if not row:
        return None
    keys = (
        "run_id",
        "run_ts",
        "attempt_id",
        "profile_id",
        "requested_provider",
        "requested_model",
        "selected_model",
        "reported_model",
        "resolved_provider",
        "resolved_model",
        "runner_version",
        "cli_version",
        "status",
    )
    return dict(zip(keys, row))


def _latest_model_for_agent(c: sqlite3.Connection, agent: str) -> str | None:
    identity = latest_worker_identity_for_agent(agent, conn=c)
    return identity.get("resolved_model") if identity else None


@_journaled
def record_run(
    run_id,
    target,
    task_type,
    agent,
    mode=None,
    reasoning_level=None,
    decomposition=None,
    rationale=None,
    pr_number=None,
    experiment_id=None,
    ts=None,
    model=None,
    source=None,
    assignment=None,
    work_type=None,
    role_name=None,
    routing_metadata=None,
    influenced_by_role_run_ids=None,
    influenced_by_skill_event_ids=None,
    influenced_by_workflow_ids=None,
    capability_ids=None,
    capability_version_ids=None,
    acceptance_gate_ids=None,
    *,
    conn: sqlite3.Connection | None = None,
    lock_deadline: float | None = None,
):
    if conn is not None:
        _record_run_in_conn(
            conn,
            run_id,
            target,
            task_type,
            agent,
            mode=mode,
            reasoning_level=reasoning_level,
            decomposition=decomposition,
            rationale=rationale,
            pr_number=pr_number,
            experiment_id=experiment_id,
            ts=ts,
            model=model,
            source=source,
            assignment=assignment,
            work_type=work_type,
            role_name=role_name,
            routing_metadata=routing_metadata,
            influenced_by_role_run_ids=influenced_by_role_run_ids,
            influenced_by_skill_event_ids=influenced_by_skill_event_ids,
            influenced_by_workflow_ids=influenced_by_workflow_ids,
            capability_ids=capability_ids,
            capability_version_ids=capability_version_ids,
            acceptance_gate_ids=acceptance_gate_ids,
        )
        return
    with _conn() if lock_deadline is None else _conn(deadline=lock_deadline) as c:
        if lock_deadline is not None:
            # Read the retained metadata after the lock holder commits. Reading before
            # waiting for the write lock can replace that update with stale values.
            c.execute("BEGIN IMMEDIATE")
        _record_run_in_conn(
            c,
            run_id,
            target,
            task_type,
            agent,
            mode=mode,
            reasoning_level=reasoning_level,
            decomposition=decomposition,
            rationale=rationale,
            pr_number=pr_number,
            experiment_id=experiment_id,
            ts=ts,
            model=model,
            source=source,
            assignment=assignment,
            work_type=work_type,
            role_name=role_name,
            routing_metadata=routing_metadata,
            influenced_by_role_run_ids=influenced_by_role_run_ids,
            influenced_by_skill_event_ids=influenced_by_skill_event_ids,
            influenced_by_workflow_ids=influenced_by_workflow_ids,
            capability_ids=capability_ids,
            capability_version_ids=capability_version_ids,
            acceptance_gate_ids=acceptance_gate_ids,
        )


def _record_run_in_conn(
    c: sqlite3.Connection,
    run_id,
    target,
    task_type,
    agent,
    mode=None,
    reasoning_level=None,
    decomposition=None,
    rationale=None,
    pr_number=None,
    experiment_id=None,
    ts=None,
    model=None,
    source=None,
    assignment=None,
    work_type=None,
    role_name=None,
    routing_metadata=None,
    influenced_by_role_run_ids=None,
    influenced_by_skill_event_ids=None,
    influenced_by_workflow_ids=None,
    capability_ids=None,
    capability_version_ids=None,
    acceptance_gate_ids=None,
):
    existing = c.execute(
        "SELECT model, source, work_type, role_name, routing_metadata FROM runs WHERE run_id=?",
        (run_id,),
    ).fetchone()
    run_model = model or (existing[0] if existing and existing[0] else None)
    run_source = _derive_source(run_id, mode, source) or (
        existing[1] if existing and existing[1] else None
    )
    run_assignment = _derive_assignment(run_source, assignment)
    run_work_type = work_type or (existing[2] if existing and existing[2] else None)
    run_role = role_name or (existing[3] if existing and existing[3] else None)
    run_routing_metadata = _json_or_none(routing_metadata) or (
        existing[4] if existing and existing[4] else None
    )
    c.execute(
        "INSERT OR REPLACE INTO runs "
        "(run_id, ts, target, task_type, agent, mode, reasoning_level, model, "
        "decomposition, rationale, pr_number, experiment_id, source, assignment, work_type, role_name, "
        "routing_metadata) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            ts or int(time.time()),
            target,
            task_type,
            agent,
            mode,
            reasoning_level,
            run_model,
            json.dumps(decomposition) if decomposition else None,
            rationale,
            pr_number,
            experiment_id,
            run_source,
            run_assignment,
            run_work_type,
            run_role,
            run_routing_metadata,
        ),
    )
    # feedback.py IS the Brain — exercised by every recorded run, never selected for a task.
    # Coalesced daily: at ~48 runs/day a per-invocation heartbeat would add ~17,500 events a
    # year to one record, and `heartbeat` scans that list on every call. (2026-08-09)
    _capability_daily_heartbeat("feedback-store", "invocation", ref="record_run")
    capability_ids = list(capability_ids or [])
    capability_version_ids = list(capability_version_ids or [])
    if capability_version_ids and len(capability_ids) != len(capability_version_ids):
        raise ValueError("capability identity/version lineage length mismatch")
    # Resolve versions from the ledger when the caller supplied ids without them. Callers
    # legitimately know WHICH capabilities they used but not the version hash; before lineage
    # adoption (2026-08-09) no capability had one, so this always fell through and attribution
    # was dropped. Never invents a version: a capability without lineage stays unresolved.
    if capability_ids and not capability_version_ids:
        capability_version_ids = _resolve_capability_versions(capability_ids)
    direct_capability_id = (
        capability_ids[0] if len(capability_ids) == 1 and len(capability_version_ids) == 1 else None
    )
    direct_capability_version_id = (
        capability_version_ids[0] if len(capability_version_ids) == 1 else None
    )
    payload = {
        "capability_ids": capability_ids,
        "acceptance_gate_ids": list(acceptance_gate_ids or []),
        "role_ids": list(influenced_by_role_run_ids or []),
        "skill_ids": list(influenced_by_skill_event_ids or []),
        "workflow_ids": list(influenced_by_workflow_ids or []),
        "delivery": {
            "pr_number": pr_number,
            "target_id": target,
            "task_type": task_type,
            "experiment_id": experiment_id,
        },
    }
    _record_completion_event_in_conn(
        c,
        run_id,
        event_type="decision",
        phase="trigger",
        producer=run_source or "feedback.record_run",
        capability_id=direct_capability_id,
        capability_version_id=direct_capability_version_id,
        status="recorded",
        payload=payload,
        timestamp=ts,
    )
    event = _record_completion_event_in_conn(
        c,
        run_id,
        event_type="decision",
        phase="decision",
        producer=run_source or "feedback.record_run",
        capability_id=direct_capability_id,
        capability_version_id=direct_capability_version_id,
        status="recorded",
        payload=payload,
        timestamp=ts,
    )
    # ONE EDGE PER CAPABILITY. A work process routinely uses several capabilities, but the
    # completion event carries a single capability_id column, so `direct_capability_id` is set
    # only in the one-capability case — which meant a run declaring TWO capabilities recorded
    # attribution for NEITHER (the multi-capability case was the worst-served one, 2026-08-09).
    # Edges are the many-to-many surface, and `capability` is already a valid influence type.
    # Compiled capabilities earn accepted credit only through record_capability_consumption
    # (producer/consumer receipt). record_run may still tag independently proven infrastructure.
    selected_id = (
        routing_metadata.get("selected_capability_id")
        if isinstance(routing_metadata, dict)
        else None
    )
    if len(capability_ids) == len(capability_version_ids):
        for cap_id, cap_version in zip(capability_ids, capability_version_ids):
            if str(cap_id) not in RECORD_RUN_INSTRUMENTED_CAPABILITIES or cap_id == selected_id:
                continue
            _record_influence_edge_in_conn(
                c,
                target_run_id=run_id,
                target_event_id=event["event_id"],
                influence_type="capability",
                influence_id=str(cap_id),
                accepted=True,
                capability_id=str(cap_id),
                capability_version_id=str(cap_version),
                acceptance_gate_id=(list(acceptance_gate_ids or []) or [None])[0],
            )
    for role_run_id in influenced_by_role_run_ids or []:
        _record_influence_edge_in_conn(
            c,
            target_run_id=run_id,
            target_event_id=event["event_id"],
            influence_type="role",
            influence_id=str(role_run_id),
            source_run_id=str(role_run_id),
            accepted=True,
            acceptance_gate_id=(list(acceptance_gate_ids or []) or [None])[0],
        )
        # INHERIT the role run's capability attribution onto THIS run.
        #
        # Why this is required for measurement. A role run is advisory: it proposes and never
        # produces a PR, so no `outcomes` row is ever written for it. Its own capability edge is
        # therefore permanently unresolvable — measured 2026-08-18, all 170 capability edges
        # targeted `role:triage:*` runs and 0 carried a verdict or durability, so
        # capability_effectiveness reported `not_yet_measurable` forever with a populated
        # numerator and no denominator.
        #
        # The run that ACTS on the proposal does terminate, and `_record_outcome_in_conn`
        # already back-propagates over accepted edges. So re-attributing the capability to the
        # acting run is the whole fix: no new table, no second store, and outcome resolution
        # arrives for free on the existing path. `source_run_id` preserves the provenance chain
        # back to the proposal, so this adds a claim about WHERE the capability was used, not a
        # stronger claim than the evidence supports.
        for inherited_id, inherited_version in _capability_attribution_of(c, str(role_run_id)):
            if inherited_id in capability_ids:
                continue  # the run declared it directly; don't double-count
            _record_influence_edge_in_conn(
                c,
                target_run_id=run_id,
                target_event_id=event["event_id"],
                influence_type="capability",
                influence_id=str(inherited_version),
                source_run_id=str(role_run_id),
                accepted=True,
                capability_id=str(inherited_id),
                capability_version_id=str(inherited_version),
                acceptance_gate_id=(list(acceptance_gate_ids or []) or [None])[0],
            )
    for skill_event_id in influenced_by_skill_event_ids or []:
        source = c.execute(
            "SELECT run_id FROM completion_events WHERE event_id=?", (skill_event_id,)
        ).fetchone()
        _record_influence_edge_in_conn(
            c,
            target_run_id=run_id,
            target_event_id=event["event_id"],
            influence_type="skill",
            influence_id=str(skill_event_id),
            source_run_id=source[0] if source else None,
            source_event_id=str(skill_event_id),
            accepted=True,
            acceptance_gate_id=(list(acceptance_gate_ids or []) or [None])[0],
        )
    for workflow_id in influenced_by_workflow_ids or []:
        source_run = f"workflow:{workflow_id}"
        source_event = _record_completion_event_in_conn(
            c,
            source_run,
            event_type="workflow",
            phase="trigger",
            producer="feedback.record_run",
            status="accepted",
            payload={"workflow_ids": [workflow_id]},
        )
        _record_influence_edge_in_conn(
            c,
            target_run_id=run_id,
            target_event_id=event["event_id"],
            influence_type="workflow",
            influence_id=str(workflow_id),
            source_run_id=source_run,
            source_event_id=source_event["event_id"],
            accepted=True,
            acceptance_gate_id=(list(acceptance_gate_ids or []) or [None])[0],
        )


def _require_quarantine_feedback_db() -> None:
    selected_db = Path(DB_PATH).expanduser().resolve()
    live_db = (Path.home() / ".codex" / "orchestrator" / "feedback" / "orchestrator.db").resolve()
    if selected_db == live_db or "quarantine" not in selected_db.name.lower():
        raise ValueError(
            "trial feedback recording is allowed only in an explicitly named quarantine database"
        )


def ingest_profile_trial(
    result: dict[str, Any],
    *,
    manifest: dict[str, Any],
    attempts: list[dict[str, Any]],
    auxiliary_traces: list[dict[str, Any]] | None = None,
    ts: int | None = None,
    commit_ingest_marker: bool = True,
) -> dict[str, Any]:
    """Write one trial's runs, attempts, outcomes, and traces in a single transaction.

    ``trial_id`` is the idempotency key: a successful verified ingest is recorded in
    ``profile_trial_ingests`` and later calls return without duplicating rows.
    When the result and the manifest both name a trial, those ids must agree, and
    that one id is what the rows store. An empty attempt list does not seal the
    key: sealing nothing would drop the real write on the next call.
    Transport-only recording may omit the marker so a later verified ingest can seal it.
    Omitted token counts stay NULL. A missing measurement must not be stored as zero,
    which the cost learners would treat as free. An explicit zero stays zero.
    """
    result_trial = str(result.get("trial_id") or "").strip()
    manifest_trial = str(manifest.get("trial_id") or "").strip()
    if result_trial and manifest_trial and result_trial != manifest_trial:
        raise ValueError("profile trial ingest trial_id does not match the manifest")
    trial_id = result_trial or manifest_trial
    if not trial_id:
        raise ValueError("profile trial ingest requires trial_id")
    if not attempts:
        raise ValueError("profile trial ingest requires attempts")
    _require_quarantine_feedback_db()
    timestamp = int(ts if ts is not None else time.time())
    traces = list(auxiliary_traces or [])

    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        try:
            existing = c.execute(
                "SELECT applied_ts FROM profile_trial_ingests WHERE trial_id=?", (trial_id,)
            ).fetchone()
            if existing:
                c.execute("COMMIT")
                return {
                    "trial_id": trial_id,
                    "status": "already_ingested",
                    "applied_ts": int(existing[0]),
                    "recorded_attempt_ids": [],
                }
            weights_before = {
                "v1": c.execute("SELECT COUNT(*) FROM route_weights").fetchone()[0],
                "v2": c.execute("SELECT COUNT(*) FROM route_weights_v2").fetchone()[0],
            }
            recorded_attempt_ids: list[str] = []
            for attempt in attempts:
                profile = execution_profiles.get_profile(attempt["profile_id"])
                record_run(
                    attempt["run_id"],
                    trial_id,
                    "instrumentation:model_profile_trial",
                    "codex",
                    mode="trial",
                    reasoning_level="high",
                    source="instrumentation",
                    assignment="instrumentation",
                    work_type="model_profile_trial",
                    routing_metadata={
                        "trial_id": trial_id,
                        "profile_id": attempt["profile_id"],
                        "packet_hash": manifest["packet_hash"],
                        "learning_enabled": False,
                    },
                    ts=timestamp,
                    conn=c,
                )
                provider_resolved_model = attempt.get("provider_resolved_model")
                recorded_attempt_ids.append(
                    record_execution_attempt(
                        attempt["run_id"],
                        attempt_id=f"attempt:trial:{attempt['run_id']}",
                        attempt_ordinal=int(attempt.get("attempt_ordinal") or 1),
                        operation_role="worker",
                        profile_id=attempt["profile_id"],
                        requested_provider=profile["provider"],
                        requested_model=attempt["requested_model"],
                        selected_model=attempt.get("selected_model"),
                        reported_model=attempt.get("reported_model"),
                        resolved_provider=(
                            attempt.get("provider_resolved_provider")
                            if provider_resolved_model
                            else None
                        ),
                        resolved_model=provider_resolved_model,
                        fallback_reason=attempt.get("fallback_reason"),
                        runner_version=attempt.get("runner_version"),
                        cli_version=attempt.get("cli_version"),
                        status=attempt.get("status"),
                        tokens_in=attempt.get("tokens_in"),
                        tokens_out=attempt.get("tokens_out"),
                        latency_s=float(attempt.get("latency_s") or 0.0),
                        source="model-profile-trial",
                        raw_ref=attempt.get("artifact_ref"),
                        completed_ts=timestamp,
                        conn=c,
                    )
                )
                # Worker execution success is not an adjudicated quality or durability
                # verdict. Retain a pending outcome until that evidence arrives.
                _record_outcome_in_conn(c, attempt["run_id"])
            for index, trace in enumerate(traces, start=1):
                record_execution_trace(
                    trace.get("run_id") or attempts[0]["run_id"],
                    trace_id=trace.get("trace_id") or f"trial-evaluator-{index}",
                    provider=trace.get("provider"),
                    model=trace.get("model"),
                    operation=trace.get("operation") or "evaluate_pr_compare",
                    operation_role=trace.get("operation_role"),
                    status=trace.get("status"),
                    source="model-profile-trial",
                    conn=c,
                )
            weights_after = {
                "v1": c.execute("SELECT COUNT(*) FROM route_weights").fetchone()[0],
                "v2": c.execute("SELECT COUNT(*) FROM route_weights_v2").fetchone()[0],
            }
            if weights_after != weights_before:
                raise AssertionError("instrumentation trial altered route weights")
            if commit_ingest_marker:
                c.execute(
                    "INSERT INTO profile_trial_ingests (trial_id, applied_ts) VALUES (?,?)",
                    (trial_id, timestamp),
                )
            c.execute("COMMIT")
        except BaseException:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise
    return {
        "trial_id": trial_id,
        "status": "ingested",
        "applied_ts": timestamp,
        "recorded_attempt_ids": recorded_attempt_ids,
    }


@_journaled
def record_outcome(
    run_id,
    verifier_verdict=None,
    adjudicated_verdict=None,
    merged=None,
    ci_status=None,
    durability=None,
    notes=None,
    influenced_by_run_id=None,
    failure_class=None,
):
    with _conn() as c:
        _record_outcome_in_conn(
            c,
            run_id,
            verifier_verdict=verifier_verdict,
            adjudicated_verdict=adjudicated_verdict,
            merged=merged,
            ci_status=ci_status,
            durability=durability,
            notes=notes,
            influenced_by_run_id=influenced_by_run_id,
            failure_class=failure_class,
        )


@_journaled
def mark_transient_infra(run_id: str, reason: str = "") -> bool:
    """Classify a NON-merged outcome as transient infrastructure failure (item 9 two-tier enum):
    the work never got a fair chance (agent signal-killed, environment broke), so the learners
    must not count it as a capability failure. Only non-merged rows are eligible — a merged PR is
    a real outcome regardless of infra noise around it. Idempotent; returns True when a row was
    newly classified."""
    with _conn() as c:
        cur = c.execute(
            "UPDATE outcomes SET failure_class='transient_infra', failure_class_origin='own', "
            "notes=COALESCE(notes,'') || CASE WHEN ?!='' THEN ' [infra: ' || ? || ']' ELSE '' END "
            "WHERE run_id=? AND COALESCE(merged,0)=0 "
            "AND (COALESCE(failure_class,'') != 'transient_infra' "
            "OR COALESCE(failure_class_origin,'') != 'own')",
            (reason, reason, run_id),
        )
        return cur.rowcount > 0


# --- item 16f: resume-token registry ------------------------------------------------------------
RESUME_COMMANDS = {
    "claude_session": "claude --resume {token}",
    "codex_session": "codex exec resume {token}",
    "cursor_chat": "cursor-agent --resume={token}",
}


def record_resume_token(run_id, agent, kind, token, cwd=None) -> None:
    """Store a per-run CLI resume identifier (harvested from run logs by ledger_reconcile)."""
    with closing(_conn()) as c, c:  # closed per call: see record_cost
        c.execute(
            "INSERT OR REPLACE INTO resume_tokens VALUES (?,?,?,?,?,?)",
            (run_id, agent, kind, token, cwd, int(time.time())),
        )


def resume_hint(run_id) -> dict | None:
    """The stored resume identifier + a paste-ready resume command (None command for kinds
    without a known resume CLI — the raw token is still useful forensics)."""
    with _conn() as c:
        row = c.execute(
            "SELECT agent, kind, token, cwd, captured_ts FROM resume_tokens WHERE run_id=?",
            (run_id,),
        ).fetchone()
    if not row:
        return None
    agent, kind, token, cwd, ts = row
    cmd = RESUME_COMMANDS.get(kind)
    return {
        "run_id": run_id,
        "agent": agent,
        "kind": kind,
        "token": token,
        "cwd": cwd,
        "captured_ts": ts,
        "command": cmd.format(token=token) if cmd else None,
    }


# What the completion step found in a local run's worktree (pushed_branches.py). Two statuses,
# because "could not look" and "looked, and the run pushed nothing" are different facts and only the
# second is a measurement: `read` (its branch list may be empty) and `unreadable` (with a reason).
RUN_PUSH_STATUSES = frozenset({"read", "unreadable"})


def record_run_pushes(
    run_id,
    *,
    status,
    window_start,
    window_end,
    branches=(),
    reason=None,
    workspace=None,
) -> None:
    """Store the push record for one finished run, replacing any earlier one for the same run."""
    if status not in RUN_PUSH_STATUSES:
        raise ValueError(f"unknown push record status: {status!r}")
    if (status == "unreadable") != bool(reason):
        raise ValueError("an unreadable push record names its reason, and only an unreadable one")
    start, end = int(window_start), int(window_end)
    if start > end:
        raise ValueError(f"push record window ends before it starts: {start} > {end}")
    rows = []
    for item in branches or ():
        branch = str((item or {}).get("branch") or "").strip()
        if not branch:
            raise ValueError(f"push record branch has no name: {item!r}")
        rows.append(
            {
                "branch": branch,
                "sha": str(item.get("sha") or ""),
                "pushed_ts": int(item.get("pushed_ts") or 0),
            }
        )
    if status == "unreadable" and rows:
        raise ValueError("an unreadable push record cannot list branches")
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO run_pushes (run_id, status, reason, workspace, window_start, "
            "window_end, branches_json, recorded_ts) VALUES (?,?,?,?,?,?,?,?)",
            (
                run_id,
                status,
                reason,
                str(workspace) if workspace else None,
                start,
                end,
                json.dumps(rows, sort_keys=True),
                int(time.time()),
            ),
        )


def record_testgen_gate_run(run_id, *, status, results=()) -> None:
    """Store what the test-generation gate saved for one finished run (testgen_gate.py)."""
    if status not in ("saved", "none", "unreadable") or (status == "saved") != bool(results):
        raise ValueError(f"gate record {status!r} does not match its {len(results)} results")
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO testgen_gate_runs (run_id, status, results_json, recorded_ts) "
            "VALUES (?,?,?,?)",
            (run_id, status, json.dumps(list(results), sort_keys=True), int(time.time())),
        )


def run_pushes(run_id) -> dict | None:
    """The run's push record, or None when its completion step never recorded one."""
    with _conn() as c:
        row = c.execute(
            "SELECT status, reason, workspace, window_start, window_end, branches_json, recorded_ts "
            "FROM run_pushes WHERE run_id=?",
            (run_id,),
        ).fetchone()
    if not row:
        return None
    status, reason, workspace, start, end, branches_json, recorded_ts = row
    return {
        "run_id": run_id,
        "status": status,
        "reason": reason,
        "workspace": workspace,
        "window_start": int(start),
        "window_end": int(end),
        "branches": json.loads(branches_json),
        "recorded_ts": recorded_ts,
    }


# --- item 16g: Bradley-Terry strengths from the A/B/C duel data ----------------------------------
def bt_strengths(
    task_type: str | None = None,
    *,
    window_days: int = 120,
    min_comparisons: int = 8,
    iterations: int = 200,
) -> dict:
    """Pairwise-duel ranking (2026-07-08, item 16g). Each judge's scores WITHIN one experiment
    yield head-to-head wins (i beats j when score_i > score_j; ties skipped) — far more
    sample-efficient than independent success rates for ranking agents on identical work (the
    method behind Elo/LMArena). Standard Bradley-Terry MM fit; strengths normalized to mean 1.0.
    Data-gated: under `min_comparisons` decisive pairs returns ready=False and callers keep their
    hand-set table priors."""
    since = int(time.time()) - window_days * 86400
    with _conn() as c:
        if task_type:
            rows = c.execute(
                "SELECT e.experiment_id, e.implementer, e.evaluator, e.score FROM evaluations e "
                "JOIN runs r ON r.experiment_id=e.experiment_id AND r.agent=e.implementer "
                "WHERE e.ts>=? AND r.task_type=?",
                (since, task_type),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT experiment_id, implementer, evaluator, score FROM evaluations WHERE ts>=?",
                (since,),
            ).fetchall()
    by_judge: dict = {}
    for exp, impl, evaluator, score in rows:
        try:
            by_judge.setdefault((str(exp), str(evaluator)), {})[str(impl)] = float(score)
        except (TypeError, ValueError):
            continue
    wins: dict = {}
    agents: set = set()
    comparisons = 0
    for scores in by_judge.values():
        impls = sorted(scores)
        agents.update(impls)
        for i, a in enumerate(impls):
            for b in impls[i + 1 :]:
                if scores[a] > scores[b]:
                    wins[(a, b)] = wins.get((a, b), 0) + 1
                    comparisons += 1
                elif scores[b] > scores[a]:
                    wins[(b, a)] = wins.get((b, a), 0) + 1
                    comparisons += 1
    if comparisons < min_comparisons or len(agents) < 2:
        return {
            "ready": False,
            "comparisons": comparisons,
            "agents": sorted(agents),
            "task_type": task_type,
        }
    strengths = {a: 1.0 for a in agents}
    for _ in range(iterations):
        new = {}
        for a in agents:
            won = sum(wins.get((a, b), 0) for b in agents if b != a)
            denom = 0.0
            for b in agents:
                if b == a:
                    continue
                n_ab = wins.get((a, b), 0) + wins.get((b, a), 0)
                if n_ab:
                    denom += n_ab / (strengths[a] + strengths[b])
            new[a] = max((won / denom) if denom else strengths[a], 1e-6)
        mean = sum(new.values()) / len(new)
        strengths = {a: v / mean for a, v in new.items()} if mean > 0 else new
    return {
        "ready": True,
        "comparisons": comparisons,
        "task_type": task_type,
        "strengths": {a: round(v, 4) for a, v in sorted(strengths.items())},
    }


# --- item 16h: interrupt-as-data owner questions (defaults apply; nothing ever blocks) -----------
def _question_id(question: str, scope: str) -> str:
    return "q-" + hashlib.sha1(f"{scope}::{question}".encode()).hexdigest()[:16]


def normalize_owner_question_text(question: str | None) -> str:
    """Canonical key for repeat detection: ignore case and spacing."""
    return " ".join(str(question or "").strip().lower().split())


def record_owner_question(
    question,
    default_action,
    *,
    run_id=None,
    target=None,
    repo=None,
    options=None,
    expires_days: float = 7.0,
    deliverable: bool | None = None,
) -> dict:
    """Record a product-level owner question WITH the default the agent is proceeding on.
    Non-blocking by contract: work continues with the default; an unanswered question is
    auto-ratified at expiry (expire_owner_questions). Dedupe: the same question in the same
    scope (`repo or target or 'fleet'`) stays a single row while open, informational, answered,
    settled, or duplicate; an expired question (`expired_default`) or a different scope may be
    asked independently."""
    question = str(question or "").strip()
    default_action = str(default_action or "").strip()
    if not question or not default_action or " " not in question:
        raise ValueError("owner question requires question and default_action")
    scope = str(repo or target or "fleet")
    qid = _question_id(question, scope)
    now = int(time.time())
    if deliverable is None:
        deliverable = True
    status = "open" if deliverable else "informational"
    with _conn() as c:
        row = c.execute(
            "SELECT status, ts FROM owner_questions WHERE question_id=?", (qid,)
        ).fetchone()
        if row and row[0] in ("open", "answered", "informational", "settled", "duplicate"):
            return {"question_id": qid, "status": row[0], "deduped": True}
        # A new occurrence (after expiry or first ask) gets a fresh row ts strictly after every
        # prior event so append-only history stays scoped by ts < that row ts.
        if row:
            if row[0] == "expired_default":
                ratified = c.execute(
                    "SELECT answered_ts FROM owner_questions WHERE question_id=?", (qid,)
                ).fetchone()
                if ratified and ratified[0] is not None:
                    now = max(now, int(ratified[0]) + 1)
            elif row[1] is not None:
                now = max(now, int(row[1]) + 1)
        last_event = c.execute(
            "SELECT MAX(ts) FROM owner_question_events WHERE question_id=?", (qid,)
        ).fetchone()[0]
        if last_event is not None:
            now = max(now, int(last_event) + 1)
        _drop_owner_question_snapshot()
        c.execute(
            "INSERT OR REPLACE INTO owner_questions "
            "(question_id, ts, run_id, target, repo, question, default_action, options, "
            "expires_ts, status, answer, answered_ts, settled_evidence, duplicate_of) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                qid,
                now,
                run_id,
                target,
                repo,
                question,
                default_action,
                json.dumps(list(options or [])),
                now + int(float(expires_days) * 86400),
                status,
                None,
                None,
                None,
                None,
            ),
        )
    return {"question_id": qid, "status": status, "deduped": False}


def answer_owner_question(question_id, answer) -> bool:
    ans = str(answer)
    now = int(time.time())
    with _conn() as c:
        row = c.execute(
            "SELECT question, status, duplicate_of FROM owner_questions WHERE question_id=?",
            (question_id,),
        ).fetchone()
        if row is None:
            return False
        target_qid = question_id
        question_text, status, dup_of = row
        if status == "duplicate" and dup_of:
            parent = c.execute(
                "SELECT question, status FROM owner_questions WHERE question_id=?",
                (dup_of,),
            ).fetchone()
            if parent is None or parent[1] != "open":
                return False
            target_qid = dup_of
            question_text = parent[0]
        elif status != "open":
            return False
        cur = c.execute(
            "UPDATE owner_questions SET status='answered', answer=?, answered_ts=? "
            "WHERE question_id=? AND status='open'",
            (ans, now, target_qid),
        )
        answered = cur.rowcount > 0
        if answered:
            c.execute(
                "UPDATE owner_questions SET status='answered', answer=?, answered_ts=? "
                "WHERE duplicate_of=? AND status IN ('open','informational','duplicate')",
                (ans, now, target_qid),
            )
            norm = normalize_owner_question_text(question_text)
            if norm:
                peers = c.execute(
                    "SELECT question_id, question FROM owner_questions "
                    "WHERE question_id!=? AND status IN ('open','informational','duplicate')",
                    (target_qid,),
                ).fetchall()
                for peer_qid, peer_text in peers:
                    if normalize_owner_question_text(peer_text) == norm:
                        c.execute(
                            "UPDATE owner_questions "
                            "SET status='answered', answer=?, answered_ts=?, "
                            "duplicate_of=COALESCE(duplicate_of, ?) "
                            "WHERE question_id=?",
                            (ans, now, target_qid, peer_qid),
                        )
    if answered:
        _drop_owner_question_snapshot()
    return answered


def expire_owner_questions(now: int | None = None) -> int:
    """Auto-ratify defaults on expired open questions (owner constraint: no mounting backlog)."""
    now = int(now if now is not None else time.time())
    with _conn() as c:
        cur = c.execute(
            "UPDATE owner_questions SET status='expired_default', answered_ts=? "
            "WHERE status IN ('open','informational') AND expires_ts < ?",
            (now, now),
        )
        expired = cur.rowcount
        # Copy canonical row's decision (answer, default, or settled) to its marked repeats so
        # every asking run still receives a decision under its own scope.
        dup_rows = c.execute(
            "SELECT d.question_id, p.status, p.answer, p.default_action, p.answered_ts, "
            "p.settled_evidence, d.expires_ts "
            "FROM owner_questions d "
            "LEFT JOIN owner_questions p ON p.question_id = d.duplicate_of "
            "WHERE d.status = 'duplicate'"
        ).fetchall()
        for d_qid, p_status, p_ans, p_def, p_ats, p_ev, d_exp in dup_rows:
            if p_status == "answered":
                c.execute(
                    "UPDATE owner_questions SET status='answered', answer=?, answered_ts=? "
                    "WHERE question_id=?",
                    (p_ans, p_ats or now, d_qid),
                )
            elif p_status == "expired_default":
                c.execute(
                    "UPDATE owner_questions SET status='expired_default', default_action=?, "
                    "answered_ts=? WHERE question_id=?",
                    (p_def, p_ats or now, d_qid),
                )
                expired += 1
            elif p_status == "settled":
                c.execute(
                    "UPDATE owner_questions SET status='settled', settled_evidence=? "
                    "WHERE question_id=?",
                    (p_ev, d_qid),
                )
            elif p_status is None and int(d_exp or 0) < now:
                c.execute(
                    "UPDATE owner_questions SET status='expired_default', answered_ts=? "
                    "WHERE question_id=?",
                    (now, d_qid),
                )
                expired += 1
        return expired


def open_owner_questions(limit: int = 20) -> list[dict]:
    with _conn() as c:
        rows = c.execute(
            "SELECT question_id, ts, target, repo, question, default_action, expires_ts "
            "FROM owner_questions WHERE status='open' ORDER BY ts DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [
        {
            "question_id": q,
            "ts": ts,
            "target": tgt,
            "repo": rp,
            "question": qq,
            "default_action": d,
            "expires_ts": e,
        }
        for q, ts, tgt, rp, qq, d, e in rows
    ]


def owner_questions_with_target_prefix(prefix: str) -> list[dict]:
    """Every owner question whose target starts with `prefix`, any status, oldest first. A raiser
    that must not re-ask, and must count what it asked in a window, reads its own history here
    rather than keeping a second store."""
    with _conn() as c:
        rows = c.execute(
            "SELECT question_id, ts, run_id, target, status, answer, expires_ts "
            "FROM owner_questions WHERE substr(target, 1, ?) = ? ORDER BY ts",
            (len(prefix), prefix),
        ).fetchall()
    keys = ("question_id", "ts", "run_id", "target", "status", "answer", "expires_ts")
    return [dict(zip(keys, row)) for row in rows]


def owner_decisions_for(repo=None, target=None, limit: int = 5) -> list[dict]:
    """Resolved decisions for prompt injection: explicit answers, plus expiry-ratified defaults.
    Scoped to the repo/target; most recent first."""
    clauses, params = ["status IN ('answered','expired_default')"], []
    scopes = [s for s in (repo, target) if s]
    if scopes:
        placeholders = ",".join("?" for _ in scopes)
        clauses.append(f"(repo IN ({placeholders}) OR target IN ({placeholders}))")
        params.extend(scopes)
        params.extend(scopes)
    with _conn() as c:
        rows = c.execute(
            "SELECT question, default_action, status, answer FROM owner_questions "
            f"WHERE {' AND '.join(clauses)} ORDER BY COALESCE(answered_ts, ts) DESC LIMIT ?",
            (*params, int(limit)),
        ).fetchall()
    return [
        {
            "question": q,
            "decision": (a if s == "answered" and a else d),
            "source": "owner" if s == "answered" else "default_ratified",
        }
        for q, d, s, a in rows
    ]


# --- 2026-12-13: the session-start surface — open owner questions reach an attended session --------
# Until this, an open question reached the owner only if the interactive session that raised it
# happened to ask (9 of 129 ever answered, every one within minutes of being raised; 93 expired).
# Unattended runs cannot call AskUserQuestion, and AskUserQuestion is how the owner records a
# decision. The surface is a Claude SessionStart hook that lists a few open questions to a top-level
# attended session, which asks them in one batch. Nothing blocks on it: every question keeps its
# default and expiry.
#
# One AskUserQuestion call carries at most four questions, so a session is offered at most four.
OWNER_QUESTION_SESSION_BATCH = 4
# The owner's attention bound (global CLAUDE.md: about 30 minutes a week per system). Measured
# 2026-12-13 over 90 days: 71 questions raised, 5.5 a week on average, 19 in the busiest week. At
# about 3 minutes for a briefed decision, 8 asks a week costs at most 24 minutes. An ask is a
# question ANSWERED or DEFERRED in the window. The window rolls, and this one constant is both the
# window the cap counts and the one it drains over: an ask stops counting 7 days after it was made,
# with nothing having to run.
OWNER_QUESTION_WEEKLY_ASKS = 8
OWNER_QUESTION_WINDOW_S = 7 * 86400
# Owner decisions the value-chain monitor waits on (switch-review, capability-improvement) go first.
OWNER_QUESTION_PRIORITY_PREFIXES = ("switch:", "capability-improve:", "rejudge:")
# Native replacement-recheck owner controls (`outcomes._rejudge`); exact targets only — never from
# ledger harvest or agent OWNER_QUESTION JSON.
OWNER_QUESTION_REJUDGE_REPLACEMENT_TARGET = "rejudge:replacement-recheck"
OWNER_QUESTION_REJUDGE_KEEPALIVE_TARGET = "rejudge:keepalive-replacement-recheck"
OWNER_QUESTION_REJUDGE_TARGETS = frozenset(
    {
        OWNER_QUESTION_REJUDGE_REPLACEMENT_TARGET,
        OWNER_QUESTION_REJUDGE_KEEPALIVE_TARGET,
    }
)
OWNER_QUESTION_EVENTS = ("surfaced", "deferred")
_OWNER_QUESTION_EVENT_OCCURRENCE_JOIN = (
    "JOIN owner_questions q ON q.question_id = e.question_id AND e.occurrence_ts = q.ts"
)
# The surface's pass number is read once this many post-deploy questions are resolved.
OWNER_QUESTION_PASS_MIN = 10
OWNER_QUESTION_OPEN_PASS_MIN = 9
OWNER_QUESTION_SURFACE_ENV = "ORCH_OWNER_QUESTION_SURFACE"
# 2026-12-25 (issue #2110): read-only two-model settlement checks before offering a question.
OWNER_QUESTION_CHECK_VERDICTS = frozenset({"settled", "open", "unclear", "error"})
OWNER_QUESTION_EVIDENCE_KINDS = frozenset(
    {"merged_pr", "closed_issue", "commit", "recorded_decision"}
)
OWNER_QUESTION_SETTLED_MIN_MODELS = 2
OWNER_QUESTION_CHECK_TTL_S = 24 * 3600
OWNER_QUESTION_WEEKLY_FIRST_CHECKS = OWNER_QUESTION_WEEKLY_ASKS
_MERGED_PR_REF_RE = re.compile(
    r"(?:/pull/\d+|\bpr\s*#?\d+|[\w.-]+/[\w.-]+#\d+|#\d+)",
    re.IGNORECASE,
)
_CLOSED_ISSUE_REF_RE = re.compile(
    r"(?:/issues/\d+|\bissue\s*#?\d+|[\w.-]+/[\w.-]+#\d+|#\d+)",
    re.IGNORECASE,
)
_COMMIT_SHA_RE = re.compile(
    r"\b(?:[0-9a-f]{40}|(?=[0-9a-f]{7,39}\b)(?=[0-9a-f]*\d)[0-9a-f]{7,39})\b"
)
_DECISION_REF_RE = re.compile(
    r"(?:\b20\d{2}-\d{2}-\d{2}\b|\bq-[0-9a-f]{6,}\b|\b[\w.-]+\.(?:md|json|py)\b|\badr[- ]?\d+\b|\bitem\s+\w+\b)",
    re.IGNORECASE,
)
# How long the session-start hook waits on a locked Brain, to read and then to record. The Brain's
# journal mode is `delete`, so a tick's write blocks readers too. The session transcripts from
# 2026-12-15 13:30 to 2026-12-17 show 9 of 184 hook outputs "unreadable (database is locked)", all
# between 00:00 and 00:04 UTC on 2026-12-17. (The hook's run record said 37: a test without a
# private state folder had been writing to it.) A run waits at most once to read and once to
# write, so both together stay inside the hook's 15 s timeout in ~/.claude/settings.json.
OWNER_QUESTION_HOOK_READ_TIMEOUT_S = 5.0
OWNER_QUESTION_HOOK_WRITE_TIMEOUT_S = 4.0
# A wait cannot cover a lock held for minutes: on 2026-12-17 from 00:00 to 00:04 UTC, 9 of 12 hook
# runs printed "unreadable". So every live read also saves what it read, and a run that finds the
# Brain locked lists that snapshot instead, if it is younger than this. Session starts come every
# 15 minutes (the scheduled tasks), so a snapshot is normally minutes old; answering or deferring a
# question deletes it, so an answered question is never listed from it. An older snapshot, or none,
# still prints "unreadable", which is the visible failure.
OWNER_QUESTION_SNAPSHOT_MAX_AGE_S = 6 * 3600
OWNER_QUESTION_SNAPSHOT_FILE = "owner-question-surface-snapshot.json"
# `surfaced` events a run could not write (locked Brain) wait here, with their own time, and the next
# run that reads the Brain writes them first. The funnel counts questions by their surfaced event, so
# an event dropped is a listed question missing from the pass number.
OWNER_QUESTION_PENDING_FILE = "owner-question-pending-events.jsonl"
# The brief and carry-out procedure for capability-improve:* questions, relative to the checkout root
# (the mirror ships docs/). It was the prompt of the weekly scheduled task
# `capability-improvement-conversation` until that task retired on 2026-12-15: the task ran
# unattended and recorded 0 answers in its 2 runs.
OWNER_QUESTION_CAPABILITY_PROCEDURE = (
    "docs/CAPABILITY_IMPROVE_PROCEDURE.md"  # "0" turns the surface off
)
_OWNER_QUESTION_TEXT_MAX = 600


def owner_question_reachable(repo=None, target=None) -> bool:
    """Whether a recorded question can reach a later delegated run via `owner_decisions_for`.

    Offload runs whose only target is `offload:<path>` with no trusted repo/subject do not.
    Agent-written `repo`/`target` fields in OWNER_QUESTION JSON are never consulted here."""
    t = str(target or "").strip()
    if t in OWNER_QUESTION_REJUDGE_TARGETS:
        return True
    if t.startswith(OWNER_QUESTION_PRIORITY_PREFIXES):
        return True
    if work_item_subject(t):
        return True
    rp = str(repo or "").strip()
    return bool(_REPO_SLUG.fullmatch(rp))


def owner_question_producer(target, repo=None) -> str:
    """The producer a question came from, read from its target: the `prefix` of `prefix:...`
    (switch, capability-improve, offload), else `target`, `repo` or `fleet` by what the row has."""
    t = str(target or "")
    if ":" in t and not t.startswith("/"):
        return t.split(":", 1)[0]
    if t:
        return "target"
    return "repo" if repo else "fleet"


def _owner_question_read_conn(timeout: float) -> sqlite3.Connection:
    """A read-only Brain connection with no schema step. `_conn` first runs the schema (a write),
    and in a process that has not opened the Brain before, a lock makes it wait twice: once for
    that write and once for the schema check after it. The 2026-12-17 live check of the hook took
    10.8 s of its 15 s that way. Read-only, the session-start read waits once."""
    return sqlite3.connect(
        DB_PATH.resolve().as_uri() + "?mode=ro",
        uri=True,
        timeout=timeout,
        factory=_ClosingConnection,
    )


def classify_settlement_evidence(
    evidence: str | None, evidence_kind: str | None = None
) -> str | None:
    """Validate that a `settled` verdict names a merged PR, closed issue, commit, or recorded
    decision. Returns the canonical evidence kind or None when the evidence is missing, vague,
    or contradicts settlement (e.g. 'unmerged' or 'still open')."""
    text = " ".join(str(evidence or "").strip().split())
    if not text:
        return None
    low = text.lower()
    kind = str(evidence_kind or "").strip().lower()
    if kind not in OWNER_QUESTION_EVIDENCE_KINDS:
        kind = ""

    def _is_merged_pr() -> bool:
        if not _MERGED_PR_REF_RE.search(text):
            return False
        if re.search(
            r"\b(?:unmerged|not\s+merged|never\s+merged|without\s+merg\w*|"
            r"still\s+open|is\s+open|remains\s+open|not\s+found|no\s+merged\s+pr)\b",
            low,
        ):
            return False
        return kind == "merged_pr" or bool(re.search(r"\bmerged\b", low))

    def _is_closed_issue() -> bool:
        if not _CLOSED_ISSUE_REF_RE.search(text):
            return False
        if re.search(
            r"\b(?:still\s+open|is\s+open|remains\s+open|reopened|"
            r"not\s+closed|never\s+closed|not\s+found)\b",
            low,
        ):
            return False
        # A closed/unmerged PR (without an explicit issue reference) is not a closed issue.
        has_pr_only = bool(re.search(r"(?:/pull/\d+|\bpr\s*#?\d+)", text, re.IGNORECASE)) and not (
            re.search(r"(?:/issues/\d+|\bissue\s*#?\d+)", text, re.IGNORECASE)
        )
        if has_pr_only:
            return False
        return kind == "closed_issue" or bool(re.search(r"\b(?:closed|resolved|completed)\b", low))

    def _is_commit() -> bool:
        match = _COMMIT_SHA_RE.search(low)
        if not match:
            return False
        if re.search(r"\b(?:no\s+commit|not\s+found|never\s+landed|not\s+landed)\b", low):
            return False
        sha = match.group(0)
        has_hex_letter = any(ch in "abcdef" for ch in sha)
        has_explicit_commit = bool(re.search(r"(?:\bcommit\b|\bsha\b|/commit/)", low))
        if not has_hex_letter and not has_explicit_commit:
            return False
        return (
            kind == "commit"
            or has_explicit_commit
            or bool(re.search(r"(?:\blanded\b|\bpushed\b)", low))
        )

    def _is_recorded_decision() -> bool:
        if re.search(
            r"\b(?:not\s+decided|undecided|no\s+decision|not\s+recorded|"
            r"no\s+mention|nothing\s+found|not\s+found|no\s+evidence)\b",
            low,
        ):
            return False
        has_decision_word = bool(
            re.search(
                r"\b(?:decision|decided|answered|owner_questions|ratified|recorded)\b",
                low,
            )
        )
        has_ref = bool(_DECISION_REF_RE.search(text))
        if kind == "recorded_decision":
            has_strong_ref = bool(
                re.search(
                    r"(?:\b20\d{2}-\d{2}-\d{2}\b|\bq-[0-9a-f]{6,}\b|\badr[- ]?\d+\b)",
                    text,
                    re.IGNORECASE,
                )
            )
            return has_ref and (has_decision_word or has_strong_ref)
        return has_decision_word and has_ref

    checks = (
        ("merged_pr", _is_merged_pr),
        ("closed_issue", _is_closed_issue),
        ("commit", _is_commit),
        ("recorded_decision", _is_recorded_decision),
    )
    if kind:
        for name, fn in checks:
            if name == kind and fn():
                return name
    for name, fn in checks:
        if fn():
            return name
    return None


def _should_close_as_settled(latest_by_model: dict[str, dict]) -> list[dict]:
    """Return the settling verdicts iff at least OWNER_QUESTION_SETTLED_MIN_MODELS distinct models
    all report `settled` with concrete evidence and no non-error model disagrees."""
    non_error = [row for row in latest_by_model.values() if row.get("verdict") != "error"]
    if len(non_error) < OWNER_QUESTION_SETTLED_MIN_MODELS:
        return []
    valid_settled = [
        row
        for row in non_error
        if row.get("verdict") == "settled"
        and classify_settlement_evidence(row.get("evidence"), row.get("evidence_kind")) is not None
    ]
    if len(valid_settled) >= OWNER_QUESTION_SETTLED_MIN_MODELS and len(valid_settled) == len(
        non_error
    ):
        return valid_settled
    return []


def _latest_checks_by_model_in_conn(
    c: sqlite3.Connection,
    question_id: str,
    *,
    since_ts: int,
    until_ts: int | None = None,
) -> dict[str, dict]:
    try:
        if until_ts is None:
            rows = c.execute(
                "SELECT model, verdict, evidence, evidence_kind, checked_ts "
                "FROM owner_question_checks "
                "WHERE question_id=? AND checked_ts >= ? "
                "ORDER BY checked_ts DESC, rowid DESC",
                (question_id, int(since_ts)),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT model, verdict, evidence, evidence_kind, checked_ts "
                "FROM owner_question_checks "
                "WHERE question_id=? AND checked_ts >= ? AND checked_ts <= ? "
                "ORDER BY checked_ts DESC, rowid DESC",
                (question_id, int(since_ts), int(until_ts)),
            ).fetchall()
    except sqlite3.OperationalError:
        return {}
    latest: dict[str, dict] = {}
    for model, verdict, evidence, evidence_kind, checked_ts in rows:
        key = str(model)
        if key not in latest:
            latest[key] = {
                "model": key,
                "verdict": str(verdict),
                "evidence": evidence,
                "evidence_kind": evidence_kind,
                "checked_ts": int(checked_ts or 0),
            }
    return latest


def _owner_question_still_open_in_conn(
    c: sqlite3.Connection,
    question_id: str,
    now: int,
    *,
    ttl_s: int = OWNER_QUESTION_CHECK_TTL_S,
) -> int | None:
    """Return 1 if confirmed still open when shown, 0 if settled/not open, None if unknown."""
    row = c.execute(
        "SELECT status, expires_ts, answered_ts FROM owner_questions WHERE question_id=?",
        (question_id,),
    ).fetchone()
    if row is None:
        return None
    status = str(row[0] or "")
    expires_ts = int(row[1] or 0)
    answered_ts = int(row[2]) if row[2] is not None else None
    if expires_ts < now:
        return 0
    resolved_after_show = False
    if status in ("answered", "expired_default"):
        if answered_ts is None or answered_ts <= now:
            return 0
        resolved_after_show = True
    elif status != "open":
        return 0
    latest = _latest_checks_by_model_in_conn(
        c,
        question_id,
        since_ts=now - int(ttl_s),
        until_ts=now if resolved_after_show else None,
    )
    if _should_close_as_settled(latest):
        return 0
    non_error = [r for r in latest.values() if r.get("verdict") != "error"]
    open_models = [r for r in non_error if r.get("verdict") == "open"]
    if len(open_models) >= OWNER_QUESTION_SETTLED_MIN_MODELS and len(open_models) == len(non_error):
        return 1
    return None


def record_owner_question_check(
    question_id: str,
    model: str,
    verdict: str,
    evidence: str | None = None,
    *,
    evidence_kind: str | None = None,
    checked_ts: int | None = None,
    evaluate: bool = True,
    timeout: float = 5.0,
) -> dict:
    """Store one model's settlement check verdict for an owner question, and optionally evaluate
    whether two-model consensus closes the question as settled."""
    qid = str(question_id or "").strip()
    model_name = str(model or "").strip()
    norm_verdict = str(verdict or "").strip().lower()
    if not qid or not model_name:
        raise ValueError("owner question check requires question_id and model")
    if norm_verdict not in OWNER_QUESTION_CHECK_VERDICTS:
        raise ValueError(
            f"owner question check verdict must be one of {sorted(OWNER_QUESTION_CHECK_VERDICTS)}"
        )
    ts = int(checked_ts if checked_ts is not None else time.time())
    clean_evidence = str(evidence).strip() if evidence is not None else None
    if clean_evidence == "":
        clean_evidence = None
    validated_kind = (
        classify_settlement_evidence(clean_evidence, evidence_kind)
        if norm_verdict == "settled"
        else None
    )
    with _conn(timeout=timeout) as c:
        c.execute(
            "INSERT OR REPLACE INTO owner_question_checks "
            "(question_id, model, verdict, evidence, evidence_kind, checked_ts) "
            "VALUES (?,?,?,?,?,?)",
            (qid, model_name, norm_verdict, clean_evidence, validated_kind, ts),
        )
    result = {
        "question_id": qid,
        "model": model_name,
        "verdict": norm_verdict,
        "evidence": clean_evidence,
        "evidence_kind": validated_kind,
        "checked_ts": ts,
        "settled": False,
    }
    if evaluate:
        eval_res = evaluate_owner_question_checks(qid, now=ts, timeout=timeout)
        result["settled"] = bool(eval_res["settled"])
        result["status"] = eval_res["status"]
    return result


def evaluate_owner_question_checks(
    question_id: str,
    *,
    now: int | None = None,
    ttl_s: int = OWNER_QUESTION_CHECK_TTL_S,
    timeout: float = 5.0,
) -> dict:
    """Close `question_id` as settled ONLY when at least two distinct models both say `settled`
    with valid concrete evidence (merged PR, closed issue, commit, or recorded decision) and no
    model in the recent check window disagrees. Every other outcome leaves the question eligible."""
    now = int(now if now is not None else time.time())
    since_ts = now - int(ttl_s)
    settled_now = False
    settled_evidence: str | None = None
    with _conn(timeout=timeout) as c:
        row = c.execute(
            "SELECT status, question FROM owner_questions WHERE question_id=?", (question_id,)
        ).fetchone()
        current_status = str(row[0]) if row else None
        question_text = str(row[1]) if row and row[1] is not None else ""
        latest = _latest_checks_by_model_in_conn(c, question_id, since_ts=since_ts)
        valid_settled = _should_close_as_settled(latest)
        if valid_settled and current_status in ("open", "informational"):
            payload = [
                {
                    "model": r["model"],
                    "evidence_kind": classify_settlement_evidence(
                        r.get("evidence"), r.get("evidence_kind")
                    ),
                    "evidence": r.get("evidence"),
                    "checked_ts": r.get("checked_ts"),
                }
                for r in sorted(valid_settled, key=lambda item: item["model"])
            ]
            settled_evidence = json.dumps(payload, sort_keys=True)
            c.execute(
                "UPDATE owner_questions SET status='settled', settled_evidence=? "
                "WHERE question_id=? AND status IN ('open','informational')",
                (settled_evidence, question_id),
            )
            c.execute(
                "UPDATE owner_questions SET status='settled', settled_evidence=? "
                "WHERE duplicate_of=? AND status IN ('open','informational','duplicate')",
                (settled_evidence, question_id),
            )
            norm = normalize_owner_question_text(question_text)
            if norm:
                peers = c.execute(
                    "SELECT question_id, question FROM owner_questions "
                    "WHERE question_id!=? AND status IN ('open','informational','duplicate')",
                    (question_id,),
                ).fetchall()
                for peer_qid, peer_text in peers:
                    if normalize_owner_question_text(peer_text) == norm:
                        c.execute(
                            "UPDATE owner_questions "
                            "SET status='settled', settled_evidence=?, "
                            "duplicate_of=COALESCE(duplicate_of, ?) "
                            "WHERE question_id=?",
                            (settled_evidence, question_id, peer_qid),
                        )
            c.execute(
                "UPDATE owner_question_events SET still_open=0 "
                "WHERE question_id=? AND event='surfaced' AND still_open IS NULL "
                "AND occurrence_ts=(SELECT ts FROM owner_questions WHERE question_id=?) "
                "AND ABS(ts - ?) <= ?",
                (question_id, question_id, now, int(ttl_s)),
            )
            current_status = "settled"
            settled_now = True
        elif not valid_settled:
            non_error = [r for r in latest.values() if r.get("verdict") != "error"]
            open_models = [r for r in non_error if r.get("verdict") == "open"]
            if len(open_models) >= OWNER_QUESTION_SETTLED_MIN_MODELS and len(open_models) == len(
                non_error
            ):
                c.execute(
                    "UPDATE owner_question_events SET still_open=1 "
                    "WHERE question_id=? AND event='surfaced' AND still_open IS NULL "
                    "AND occurrence_ts=(SELECT ts FROM owner_questions WHERE question_id=?) "
                    "AND ABS(ts - ?) <= ?",
                    (question_id, question_id, now, int(ttl_s)),
                )
    if settled_now:
        _drop_owner_question_snapshot()
    return {
        "question_id": question_id,
        "settled": settled_now or current_status == "settled",
        "status": current_status,
        "evidence": settled_evidence,
        "verdicts": latest,
    }


def owner_question_checks_for(
    question_id: str,
    *,
    now: int | None = None,
    ttl_s: int | None = None,
    timeout: float = 2.0,
) -> list[dict]:
    """Stored check verdicts for `question_id`, newest first."""
    clauses = ["question_id=?"]
    params: list = [question_id]
    if ttl_s is not None:
        ref = int(now if now is not None else time.time())
        clauses.append("checked_ts >= ?")
        params.append(ref - int(ttl_s))
    with _conn(timeout=timeout) as c:
        rows = c.execute(
            "SELECT question_id, model, verdict, evidence, evidence_kind, checked_ts "
            f"FROM owner_question_checks WHERE {' AND '.join(clauses)} "
            "ORDER BY checked_ts DESC, model ASC",
            params,
        ).fetchall()
    keys = ("question_id", "model", "verdict", "evidence", "evidence_kind", "checked_ts")
    return [dict(zip(keys, row)) for row in rows]


def owner_question_has_recent_check(
    question_id: str,
    *,
    now: int | None = None,
    ttl_s: int = OWNER_QUESTION_CHECK_TTL_S,
    timeout: float = 2.0,
) -> bool:
    """Whether `question_id` has a complete two-model non-error verdict within the last `ttl_s`."""
    ref = int(now if now is not None else time.time())
    with _conn(timeout=timeout) as c:
        latest = _latest_checks_by_model_in_conn(c, question_id, since_ts=ref - int(ttl_s))
    non_error = [r for r in latest.values() if r.get("verdict") in ("settled", "open", "unclear")]
    return len(non_error) >= OWNER_QUESTION_SETTLED_MIN_MODELS


def owner_question_ever_checked(question_id: str, *, timeout: float = 2.0) -> bool:
    """Whether `question_id` has any stored check record (including a prior failed attempt)."""
    with _conn(timeout=timeout) as c:
        row = c.execute(
            "SELECT 1 FROM owner_question_checks WHERE question_id=? LIMIT 1",
            (question_id,),
        ).fetchone()
    return row is not None


def owner_question_first_checks_in_window(
    now: int | None = None,
    *,
    window_s: int = OWNER_QUESTION_WINDOW_S,
    timeout: float = 2.0,
) -> int:
    """Count distinct questions checked for the FIRST time within the rolling window."""
    ref = int(now if now is not None else time.time())
    since_ts = ref - int(window_s)
    with _conn(timeout=timeout) as c:
        row = c.execute(
            "SELECT COUNT(*) FROM ("
            "SELECT question_id, MIN(checked_ts) AS first_ts "
            "FROM owner_question_checks GROUP BY question_id "
            "HAVING first_ts >= ? AND first_ts <= ?"
            ")",
            (since_ts, ref),
        ).fetchone()
    return int(row[0] or 0)


def mark_owner_question_repeats(
    repeat_links: list[tuple[str, str]],
    *,
    timeout: float = 2.0,
) -> int:
    """Mark repeat rows as `status='duplicate', duplicate_of=<canonical_id>` without deleting.
    If the canonical row is already `answered` or `settled`, propagate its decision immediately."""
    if not repeat_links:
        return 0
    marked = 0
    with _conn(timeout=timeout) as c:
        for dup_qid, canonical_qid in repeat_links:
            if not dup_qid or not canonical_qid or dup_qid == canonical_qid:
                continue
            parent = c.execute(
                "SELECT status, answer, answered_ts, settled_evidence "
                "FROM owner_questions WHERE question_id=?",
                (canonical_qid,),
            ).fetchone()
            if parent and parent[0] == "answered":
                cur = c.execute(
                    "UPDATE owner_questions SET status='answered', answer=?, answered_ts=?, "
                    "duplicate_of=? WHERE question_id=? AND status IN ('open','informational')",
                    (parent[1], parent[2], canonical_qid, dup_qid),
                )
                if cur.rowcount:
                    c.execute(
                        "UPDATE owner_questions SET status='answered', answer=?, answered_ts=?, "
                        "duplicate_of=? WHERE duplicate_of=? AND question_id!=? "
                        "AND status IN ('open','informational','duplicate')",
                        (parent[1], parent[2], canonical_qid, dup_qid, canonical_qid),
                    )
            elif parent and parent[0] == "settled":
                cur = c.execute(
                    "UPDATE owner_questions SET status='settled', settled_evidence=?, "
                    "duplicate_of=? WHERE question_id=? AND status IN ('open','informational')",
                    (parent[3], canonical_qid, dup_qid),
                )
                if cur.rowcount:
                    c.execute(
                        "UPDATE owner_questions SET status='settled', settled_evidence=?, "
                        "duplicate_of=? WHERE duplicate_of=? AND question_id!=? "
                        "AND status IN ('open','informational','duplicate')",
                        (parent[3], canonical_qid, dup_qid, canonical_qid),
                    )
            else:
                cur = c.execute(
                    "UPDATE owner_questions SET status='duplicate', duplicate_of=? "
                    "WHERE question_id=? AND status IN ('open','informational')",
                    (canonical_qid, dup_qid),
                )
                if cur.rowcount:
                    # Flatten any existing repeats that pointed at `dup_qid` so answers and defaults
                    # on `canonical_qid` reach every asking scope in one hop.
                    c.execute(
                        "UPDATE owner_questions SET duplicate_of=? "
                        "WHERE duplicate_of=? AND question_id!=?",
                        (canonical_qid, dup_qid, canonical_qid),
                    )
            marked += cur.rowcount
    if marked:
        _drop_owner_question_snapshot()
    return marked


def record_owner_question_shown_open(
    question_id: str,
    still_open: bool,
    *,
    session: str | None = None,
    timeout: float = 2.0,
) -> int:
    """Record whether a shown (`surfaced`) question was still open when shown."""
    val = 1 if still_open else 0
    with _conn(timeout=timeout) as c:
        if session is not None:
            cur = c.execute(
                "UPDATE owner_question_events SET still_open=? "
                "WHERE question_id=? AND event='surfaced' AND session=? "
                "AND occurrence_ts=(SELECT ts FROM owner_questions WHERE question_id=?)",
                (val, question_id, str(session), question_id),
            )
        else:
            cur = c.execute(
                "UPDATE owner_question_events SET still_open=? "
                "WHERE question_id=? AND event='surfaced' "
                "AND occurrence_ts=(SELECT ts FROM owner_questions WHERE question_id=?)",
                (val, question_id, question_id),
            )
        return cur.rowcount


def owner_question_shown_pass(
    since_ts: int | None = None,
    *,
    timeout: float = 5.0,
) -> dict:
    """Score the first 10 showings since the supplied live activation time."""
    with _conn(timeout=timeout) as c:
        # A session records its whole batch at the same second, in display order.
        rows = c.execute(
            "SELECT e.still_open, q.question FROM owner_question_events e "
            "JOIN owner_questions q ON q.question_id = e.question_id "
            "WHERE e.event='surfaced' AND (:since IS NULL OR e.ts >= :since) "
            "ORDER BY e.ts, e.rowid LIMIT :target",
            {
                "since": int(since_ts) if since_ts is not None else None,
                "target": OWNER_QUESTION_PASS_MIN,
            },
        ).fetchall()
    shown = len(rows)
    still_open = sum(1 for flag, _ in rows if flag == 1)
    not_open = sum(1 for flag, _ in rows if flag == 0)
    unchecked = sum(1 for flag, _ in rows if flag is None)
    repeats_shown = shown - len({normalize_owner_question_text(text) for _, text in rows})
    measured = still_open + not_open
    enough_open = still_open >= OWNER_QUESTION_OPEN_PASS_MIN
    pass_ready = shown == OWNER_QUESTION_PASS_MIN and (
        repeats_shown > 0 or enough_open or still_open + unchecked < OWNER_QUESTION_OPEN_PASS_MIN
    )
    return {
        "shown": shown,
        "still_open": still_open,
        "not_open": not_open,
        "unchecked": unchecked,
        "repeats_shown": repeats_shown,
        "measured": measured,
        "target": OWNER_QUESTION_PASS_MIN,
        "min_open": OWNER_QUESTION_OPEN_PASS_MIN,
        "pass_ready": pass_ready,
        "passed": pass_ready and enough_open and repeats_shown == 0,
    }


def owner_questions_for_session(
    now: int | None = None,
    *,
    batch: int = OWNER_QUESTION_SESSION_BATCH,
    weekly: int = OWNER_QUESTION_WEEKLY_ASKS,
    timeout: float = 2.0,
    mark_repeats: bool = True,
) -> dict:
    """What the session-start surface offers.

    `open`: distinct non-expired waiting questions (after collapsing repeats by normalised text).
    `eligible`: those not deferred, decision producers first, then soonest expiry. `asks`:
    questions answered or deferred in the rolling window; `selected` is at most `batch` and never
    more than the week has left. `next_slot_ts` is when the oldest ask leaves the window (set only
    when the week's asks are used up), so a full week prints what drains it.

    Repeats (same normalised text, case and spacing ignored) are collapsed only within the
    concurrent waiting (`live_rows`) set: the row that can reach a later run is kept as canonical
    and the others are marked as repeats of it (`status='duplicate'`, `duplicate_of=<canonical>`)
    when `mark_repeats=True`. Historical `answered` and `settled` rows are never linked across
    scopes or time."""
    now = int(now if now is not None else time.time())
    window_start = now - OWNER_QUESTION_WINDOW_S
    check_since = now - OWNER_QUESTION_CHECK_TTL_S
    with _owner_question_read_conn(timeout) as c:
        oq_cols = {row[1] for row in c.execute("PRAGMA table_info(owner_questions)").fetchall()}
        has_dup_col = "duplicate_of" in oq_cols
        dup_expr = "duplicate_of" if has_dup_col else "NULL"
        dup_ask_filter = " AND (duplicate_of IS NULL OR duplicate_of = '')" if has_dup_col else ""
        rows = c.execute(
            "SELECT question_id, ts, target, repo, question, default_action, options, expires_ts, "
            f"status, {dup_expr} FROM owner_questions "
            "WHERE status IN ('open','informational','duplicate','settled') AND expires_ts >= ?",
            (now,),
        ).fetchall()
        deferred = {
            q
            for (q,) in c.execute(
                "SELECT DISTINCT e.question_id FROM owner_question_events e "
                f"{_OWNER_QUESTION_EVENT_OCCURRENCE_JOIN} WHERE e.event='deferred'"
            ).fetchall()
        }
        surfaced = {
            q
            for (q,) in c.execute(
                "SELECT DISTINCT e.question_id FROM owner_question_events e "
                f"{_OWNER_QUESTION_EVENT_OCCURRENCE_JOIN} WHERE e.event='surfaced'"
            ).fetchall()
        }
        ask_ts = [
            int(ts)
            for (ts,) in c.execute(
                "SELECT answered_ts FROM owner_questions "
                f"WHERE status='answered' AND answered_ts >= ?{dup_ask_filter}",
                (window_start,),
            ).fetchall()
        ]
        ask_ts += [
            int(ts)
            for (ts,) in c.execute(
                "SELECT MIN(e.ts) FROM owner_question_events e "
                f"{_OWNER_QUESTION_EVENT_OCCURRENCE_JOIN} WHERE e.event='deferred' "
                "GROUP BY e.question_id HAVING MIN(e.ts) >= ?",
                (window_start,),
            ).fetchall()
        ]
        recent_checks: dict[str, dict[str, str]] = {}
        try:
            check_rows = c.execute(
                "SELECT question_id, model, verdict FROM owner_question_checks "
                "WHERE checked_ts >= ? ORDER BY checked_ts DESC, rowid DESC",
                (check_since,),
            ).fetchall()
            for c_qid, c_model, c_verdict in check_rows:
                by_model = recent_checks.setdefault(str(c_qid), {})
                mkey = str(c_model)
                if mkey not in by_model:
                    by_model[mkey] = str(c_verdict)
        except sqlite3.OperationalError:
            recent_checks = {}

    live_rows = []
    existing_dup_n = 0
    settled_n = 0
    for qid, ts, target, repo, question, default, options, expires, status, dup_of in rows:
        if status == "settled":
            if dup_of:
                existing_dup_n += 1
            else:
                settled_n += 1
            continue
        if status == "duplicate":
            existing_dup_n += 1
            continue
        try:
            opts = [str(o) for o in json.loads(options or "[]")]
        except (TypeError, ValueError):
            opts = []
        live_rows.append(
            {
                "question_id": qid,
                "ts": int(ts or 0),
                "target": target,
                "repo": repo,
                "producer": owner_question_producer(target, repo),
                "status": status,
                "question": question,
                "default_action": default,
                "options": opts,
                "expires_ts": int(expires or 0),
            }
        )

    def _is_reachable_row(row: dict) -> bool:
        return row["status"] == "open" and (
            row["producer"] != "offload" or owner_question_reachable(row["repo"], row["target"])
        )

    def _canonical_rank(row: dict) -> tuple:
        reachable = _is_reachable_row(row)
        qid = row["question_id"]
        is_deferred = qid in deferred
        is_surfaced = qid in surfaced
        has_recent_check = any(
            v in ("settled", "open", "unclear") for v in recent_checks.get(qid, {}).values()
        )
        decision = str(row["target"] or "").startswith(OWNER_QUESTION_PRIORITY_PREFIXES)
        has_subject = bool(work_item_subject(row["target"]))
        has_repo = bool(str(row["repo"] or "").strip())
        return (
            0 if reachable else 1,
            0 if is_deferred else 1,
            0 if is_surfaced else 1,
            0 if has_recent_check else 1,
            0 if decision else 1,
            0 if has_subject else (1 if has_repo else 2),
            row["expires_ts"],
            row["ts"],
            qid,
        )

    groups: dict[str, list[dict]] = {}
    for row in live_rows:
        groups.setdefault(normalize_owner_question_text(row["question"]), []).append(row)

    open_rows: list[dict] = []
    repeat_links: list[tuple[str, str]] = []
    for group in groups.values():
        ordered = sorted(group, key=_canonical_rank)
        canonical = ordered[0]
        open_rows.append(canonical)
        for dup in ordered[1:]:
            repeat_links.append((dup["question_id"], canonical["question_id"]))

    if mark_repeats and repeat_links:
        mark_owner_question_repeats(repeat_links, timeout=timeout)

    def _rank(row: dict) -> tuple:
        decision = str(row["target"] or "").startswith(OWNER_QUESTION_PRIORITY_PREFIXES)
        return (0 if decision else 1, row["expires_ts"], row["ts"], row["question_id"])

    informational_n = sum(1 for row in open_rows if row["status"] == "informational")
    reachable_rows = [row for row in open_rows if _is_reachable_row(row)]
    eligible = sorted((r for r in reachable_rows if r["question_id"] not in deferred), key=_rank)
    unchecked_n = 0
    for row in open_rows:
        by_model = recent_checks.get(row["question_id"], {})
        non_error = [v for v in by_model.values() if v in ("settled", "open", "unclear")]
        if len(non_error) < OWNER_QUESTION_SETTLED_MIN_MODELS:
            row["check_status"] = "unchecked"
            unchecked_n += 1
        elif all(v == "open" for v in non_error):
            row["check_status"] = "open"
        else:
            row["check_status"] = "checked"
    used = len(ask_ts)
    room = max(0, min(int(batch), int(weekly) - used))
    return {
        "now": now,
        "open": len(open_rows),
        "reachable": len(reachable_rows),
        "informational": int(informational_n),
        "repeats_dropped": len(repeat_links) + existing_dup_n,
        "repeat_links": repeat_links,
        "settled": settled_n,
        "unchecked": unchecked_n,
        "checked": len(open_rows) - unchecked_n,
        "eligible": eligible,
        "selected": eligible[:room],
        "asks": used,
        "weekly": int(weekly),
        "next_slot_ts": (min(ask_ts) + OWNER_QUESTION_WINDOW_S) if used >= int(weekly) else None,
    }


def record_owner_question_events(
    question_ids,
    event: str,
    session: str = "",
    *,
    timeout: float = 2.0,
    ts: int | None = None,
    occurrence_ts: int | None = None,
) -> int:
    """Record `surfaced` or `deferred` for known questions; returns how many rows were new. An
    unknown id records nothing (a typo must not read as a deferral). Deferring keeps the question
    open: its default still applies at expiry, it is only no longer listed. `ts` is the event's own
    time when it is written later than it happened (a queued `surfaced`)."""
    if event not in OWNER_QUESTION_EVENTS:
        raise ValueError(f"owner question event must be one of {OWNER_QUESTION_EVENTS}")
    ids = [str(q).strip() for q in question_ids or [] if str(q).strip()]
    if not ids:
        return 0
    event_ts_explicit = ts is not None
    now = int(ts if ts is not None else time.time())
    added = 0
    with _conn(timeout=timeout) as c:
        for qid in ids:
            q_row = c.execute(
                "SELECT status, duplicate_of FROM owner_questions WHERE question_id=?", (qid,)
            ).fetchone()
            if not q_row:
                continue
            target_qid = (
                str(q_row[1])
                if event == "deferred" and q_row[0] == "duplicate" and q_row[1]
                else qid
            )
            occ_row = c.execute(
                "SELECT ts FROM owner_questions WHERE question_id=?", (target_qid,)
            ).fetchone()
            live_occ_ts = int(occ_row[0] or 0) if occ_row else 0
            bound_occ_ts = int(occurrence_ts) if occurrence_ts is not None else live_occ_ts
            if occurrence_ts is not None and live_occ_ts and bound_occ_ts != live_occ_ts:
                continue
            row_now = now
            if (
                occurrence_ts is None
                and event == "deferred"
                and event_ts_explicit
                and live_occ_ts
                and row_now < live_occ_ts
            ):
                continue
            if not event_ts_explicit and live_occ_ts:
                row_now = max(row_now, live_occ_ts)
            session_str = str(session or "")
            still_open = (
                _owner_question_still_open_in_conn(c, target_qid, row_now)
                if event == "surfaced"
                else None
            )
            cur = c.execute(
                "INSERT OR IGNORE INTO owner_question_events "
                "(question_id, event, session, occurrence_ts, ts, still_open) "
                "VALUES (?,?,?,?,?,?)",
                (target_qid, event, session_str, bound_occ_ts, row_now, still_open),
            )
            added += cur.rowcount
    if event == "deferred":
        _drop_owner_question_snapshot()
    return added


def _owner_question_state_path(name: str) -> Path:
    state_dir = os.environ.get("ORCH_STATE_DIR") or str(Path.home() / ".codex" / "orchestrator")
    return Path(state_dir) / name


def _write_json_atomic(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(obj, sort_keys=True))
    os.replace(tmp, path)


def _save_owner_question_snapshot(view: dict) -> None:
    """Keep what a live read found, for a run that finds the Brain locked. Best effort."""
    try:
        _write_json_atomic(_owner_question_state_path(OWNER_QUESTION_SNAPSHOT_FILE), view)
    except (OSError, TypeError, ValueError):
        pass


def _drop_owner_question_snapshot() -> None:
    """An answer or a deferral changes what may be listed, so the snapshot goes."""
    try:
        _owner_question_state_path(OWNER_QUESTION_SNAPSHOT_FILE).unlink()
    except OSError:
        pass


def _owner_question_snapshot(now: int) -> dict | None:
    """The last live read, re-dated to `now`, or None when there is none, it is unreadable, or it
    is older than OWNER_QUESTION_SNAPSHOT_MAX_AGE_S. Questions expired since are dropped."""
    try:
        view = json.loads(_owner_question_state_path(OWNER_QUESTION_SNAPSHOT_FILE).read_text())
        read_ts = int(view["now"])
        if not isinstance(view.get("eligible"), list) or not isinstance(view.get("selected"), list):
            return None
    except (OSError, ValueError, TypeError, KeyError):
        return None
    if now - read_ts > OWNER_QUESTION_SNAPSHOT_MAX_AGE_S or read_ts > now:
        return None

    def live(rows: list) -> list:
        return [r for r in rows if isinstance(r, dict) and int(r.get("expires_ts") or 0) >= now]

    return {
        **view,
        "now": now,
        "eligible": live(view["eligible"]),
        "selected": live(view["selected"]),
        "snapshot_ts": read_ts,
    }


def _queue_owner_question_events(
    question_ids,
    event: str,
    session: str,
    ts: int,
    *,
    occurrence_ts: int | None = None,
) -> bool:
    """Append events the Brain could not take now. False when even the queue cannot be written."""
    path = _owner_question_state_path(OWNER_QUESTION_PENDING_FILE)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as fh:
            for qid in question_ids:
                row: dict[str, Any] = {
                    "question_id": qid,
                    "event": event,
                    "session": session,
                    "ts": int(ts),
                }
                if occurrence_ts is not None:
                    row["occurrence_ts"] = int(occurrence_ts)
                fh.write(json.dumps(row) + "\n")
        return True
    except OSError:
        return False


def owner_question_pending_events() -> list[dict]:
    """The queued events, oldest first; a malformed line is skipped."""
    try:
        text = _owner_question_state_path(OWNER_QUESTION_PENDING_FILE).read_text()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
            if isinstance(row, dict) and row.get("question_id") and row.get("event"):
                out.append(row)
        except ValueError:
            continue
    return out


def flush_owner_question_pending_events(*, timeout: float = 2.0) -> int:
    """Write the queued events to the Brain at their own times; returns how many were taken from
    the queue. The queue is claimed by renaming it, so two runs never write one entry twice (and
    the table's key makes a second write a no-op anyway). When the Brain refuses, the claimed
    entries go back on the queue and the error is raised."""
    path = _owner_question_state_path(OWNER_QUESTION_PENDING_FILE)
    claimed = path.with_name(f".{path.name}.{os.getpid()}.claimed")
    try:
        os.replace(path, claimed)
    except OSError:
        return 0
    rows = []
    try:
        for line in claimed.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("question_id") and row.get("event"):
                rows.append(row)
    except OSError:
        rows = []
    done = 0
    try:
        for row in rows:
            occ = row.get("occurrence_ts")
            record_owner_question_events(
                [row["question_id"]],
                str(row["event"]),
                str(row.get("session") or ""),
                timeout=timeout,
                ts=int(row.get("ts") or 0) or None,
                occurrence_ts=int(occ) if occ is not None else None,
            )
            done += 1
    except Exception:
        for row in rows[done:]:
            occ = row.get("occurrence_ts")
            _queue_owner_question_events(
                [row["question_id"]],
                str(row["event"]),
                str(row.get("session") or ""),
                int(row.get("ts") or 0),
                occurrence_ts=int(occ) if occ is not None else None,
            )
        raise
    finally:
        try:
            claimed.unlink()
        except OSError:
            pass
    return done


OWNER_QUESTION_FUNNEL_POPULATIONS = ("listed", "raised")


def owner_question_funnel(
    since_ts: int | None = None, now: int | None = None, population: str = "listed"
) -> dict:
    """The surface's pass number: of the owner questions the surface LISTED to a session since
    `since_ts`, the share the owner answered, over the ones resolved (answered or expired to their
    default).

    The population is what the surface acted on, whenever the question was raised. Until
    2026-12-16 it was the questions RAISED since `since_ts`, which left out the questions already
    open when the surface started: on that day the owner answered 4 listed questions in the first
    session that reached him, all raised before the fix, and the pass number still read 0 of 10,
    with 1 question raised in two days. `population="raised"` keeps the old definition, for the
    baseline (`--since 0 --raised`), which cannot use listings because none existed before.

    `since_ts` defaults to the first `surfaced` event, which is when the surface first ran live.
    With no such event and no `since_ts`, the surface has never run: `measurable` is False and the
    share is None. That is not a zero. A zero is a measured share (questions resolved, none
    answered). The share is `pass_ready` once OWNER_QUESTION_PASS_MIN questions are resolved.
    An answer counts wherever it was recorded, including by the session that raised it.
    The open-when-shown trial requires an explicit `since_ts` for its activation time."""
    if population not in OWNER_QUESTION_FUNNEL_POPULATIONS:
        raise ValueError(f"population must be one of {OWNER_QUESTION_FUNNEL_POPULATIONS}")
    now = int(now if now is not None else time.time())
    trial_since_ts = since_ts
    with _conn(timeout=5.0) as c:
        if since_ts is None:
            first = c.execute(
                "SELECT MIN(ts) FROM owner_question_events WHERE event='surfaced'"
            ).fetchone()[0]
            if first is None:
                return {
                    "measurable": False,
                    "reason": "the session-start surface has never listed a question "
                    "(no `surfaced` event), so there is no post-deploy population",
                    "since_ts": None,
                    "answered_share": None,
                    "pass_ready": False,
                    "hook_runs": owner_question_hook_runs(),
                }
            since_ts = int(first)
        if population == "raised":
            rows = c.execute(
                "SELECT question_id, target, repo, status, expires_ts FROM owner_questions "
                "WHERE ts >= ?",
                (int(since_ts),),
            ).fetchall()
        else:
            rows = c.execute(
                "SELECT question_id, target, repo, status, expires_ts FROM owner_questions "
                "WHERE question_id IN (SELECT question_id FROM owner_question_events "
                "WHERE event='surfaced' AND ts >= ?)",
                (int(since_ts),),
            ).fetchall()
        events: dict[str, set] = {}
        for qid, event in c.execute(
            "SELECT question_id, event FROM owner_question_events"
        ).fetchall():
            events.setdefault(qid, set()).add(event)

    def _blank() -> dict:
        return {
            "counted": 0,
            "surfaced": 0,
            "deferred": 0,
            "answered": 0,
            "expired_default": 0,
            "open": 0,
        }

    total = _blank()
    by_producer: dict[str, dict] = {}
    for qid, target, repo, status, expires in rows:
        # An open row past its expiry has resolved to its default; the expiry sweep just has
        # not written that yet.
        if status == "open" and int(expires or 0) < now:
            status = "expired_default"
        bucket = by_producer.setdefault(owner_question_producer(target, repo), _blank())
        for tally in (total, bucket):
            tally["counted"] += 1
            tally["surfaced"] += int("surfaced" in events.get(qid, ()))
            tally["deferred"] += int("deferred" in events.get(qid, ()))
            if status in ("answered", "expired_default", "open"):
                tally[status] += 1
    resolved = total["answered"] + total["expired_default"]
    return {
        "measurable": True,
        "since_ts": int(since_ts),
        "population": population,
        **total,
        "resolved": resolved,
        "answered_share": (total["answered"] / resolved) if resolved else None,
        "pass_ready": resolved >= OWNER_QUESTION_PASS_MIN,
        "pass_min": OWNER_QUESTION_PASS_MIN,
        "by_producer": by_producer,
        "shown_pass": (
            owner_question_shown_pass(trial_since_ts) if trial_since_ts is not None else None
        ),
        "hook_runs": owner_question_hook_runs(),
    }


def _format_owner_question_hook_runs(runs: dict | None) -> str:
    """One line: the hook's runs by result, so `surfaced 0` can be told apart as a refusing gate,
    a full week, nothing open, or a hook that never ran."""
    if not runs:
        return "  session-start hook: no run recorded"
    counts = runs.get("counts") or {}
    since = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(runs.get("first_ts") or 0)))
    last = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(runs.get("last_ts") or 0)))
    return (
        f"  session-start hook since {since}: "
        + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
        + f"; last run {last} ({runs.get('last_result')})"
        + f"; surfaced events queued {int(runs.get('queued') or 0)}"
    )


def format_owner_question_funnel(f: dict) -> str:
    if not f.get("measurable"):
        return (
            f"owner-question surface pass number: NOT MEASURABLE: {f.get('reason')}\n"
            + _format_owner_question_hook_runs(f.get("hook_runs"))
        )
    since = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(f["since_ts"]))
    share = f["answered_share"]
    share_txt = f"{share:.1%}" if share is not None else "no question resolved yet"
    head = (
        f"owner-question surface pass number: answered share {share_txt} "
        f"({f['answered']} answered of {f['resolved']} resolved; {f['population']} since {since}: "
        f"{f['counted']}, open {f['open']}, surfaced {f['surfaced']}, deferred {f['deferred']})"
    )
    status = (
        "READY to read"
        if f["pass_ready"]
        else f"pending: {f['resolved']} of {f['pass_min']} resolved questions needed"
    )
    lines = [head, f"  {status}"]
    shown_pass = f.get("shown_pass")
    if isinstance(shown_pass, dict):
        lines.append(
            f"  open-when-shown pass number: {shown_pass['still_open']}/{shown_pass['shown']} "
            f"still open when shown ({shown_pass['not_open']} not open, "
            f"{shown_pass['unchecked']} unchecked, {shown_pass['repeats_shown']} repeats; "
            f"target >= {shown_pass['min_open']}/{shown_pass['target']} open and 0 repeats)"
        )
    elif "shown_pass" in f:
        lines.append(
            "  Set --since to the feature's live activation time to score the first 10 showings."
        )
    lines.append(_format_owner_question_hook_runs(f.get("hook_runs")))
    for name, t in sorted(f["by_producer"].items()):
        lines.append(
            f"  {name}: {f['population']} {t['counted']}, surfaced {t['surfaced']}, answered {t['answered']}, "
            f"deferred {t['deferred']}, expired {t['expired_default']}, open {t['open']}"
        )
    return "\n".join(lines)


def owner_question_session_gate(env=None) -> tuple[bool, str]:
    """Whether this Claude session can put a question to the owner. The hook must be running inside
    Claude Code (`CLAUDECODE=1`, which Claude Code sets for every hook it runs): Cursor's agent also
    runs ~/.claude/settings.json hooks and sets none of Claude Code's markers, and on the first live
    day 5 of 5 surfacings went to closer-core's Cursor judges. Inside Claude Code, an unattended
    session (`claude -p` sets CLAUDE_CODE_SESSION_ATTENDED=0 itself) or one without AskUserQuestion
    cannot ask. An unset attendance marker allows, so a missing marker does not silence it.

    CLAUDE_CODE_CHILD_SESSION is NOT a refusal. It means "this CLI was spawned by a host", and the
    desktop app sets it to 1 for the owner's own top-level sessions as well as for side sessions
    (measured 2026-12-15 in two top-level transcripts whose first message was the owner's). The first
    version refused on it, and from 2026-12-13 08:47 to 2026-12-15 the surface reached no owner
    session at all. No environment marker is known to tell a side session from a top-level one, so
    the printed block itself tells a session nobody is typing in to ignore it."""
    env = os.environ if env is None else env

    def _flag(name: str) -> str:
        return str(env.get(name, "")).strip().lower()

    if _flag(OWNER_QUESTION_SURFACE_ENV) in ("0", "false", "off", "no"):
        return False, f"{OWNER_QUESTION_SURFACE_ENV}=0"
    if _flag("CLAUDECODE") != "1":
        return False, "not a Claude Code session"
    if _flag("CLAUDE_CODE_SESSION_ATTENDED") in ("0", "false", "no"):
        return False, "unattended session"
    if _flag("CLAUDE_CODE_ENABLE_ASK_USER_QUESTION_TOOL") in ("0", "false", "no"):
        return False, "AskUserQuestion unavailable"
    return True, ""


def format_owner_question_status_line(view: dict) -> str:
    """One-line check/dedup status: `N waiting, M repeats dropped, S settled, U not yet checked`.
    An unrun check always shows in U, never as zero settled."""
    waiting = int(view.get("open") or 0)
    repeats = int(view.get("repeats_dropped") or 0)
    settled = int(view.get("settled") or 0)
    unchecked = int(view["unchecked"] if "unchecked" in view else waiting)
    return (
        f"{waiting} waiting, {repeats} repeats dropped, "
        f"{settled} settled, {unchecked} not yet checked"
    )


def format_owner_question_surface(
    view: dict, *, cli: str, switch_report: str | None, procedure: str | None = None
) -> str:
    """The context block a SessionStart hook prints. Empty when there is nothing to offer."""
    open_n, selected = view["open"], view["selected"]
    repeats_n = int(view.get("repeats_dropped") or 0)
    settled_n = int(view.get("settled") or 0)
    status_line = format_owner_question_status_line(view)
    if "reachable" in view:
        reachable_n = int(view["reachable"] or 0)
        reach_note = f", {reachable_n} can reach a later run" if reachable_n != open_n else ""
    else:
        reach_note = ""
    if not view["eligible"]:
        if open_n == 0 and repeats_n == 0 and settled_n == 0:
            return ""
        budget = f"asks this week {view['asks']}/{view['weekly']}"
        if view.get("snapshot_ts"):
            as_of = time.strftime("%H:%M UTC", time.gmtime(int(view["snapshot_ts"])))
            budget += f" (as of {as_of}; the Brain was busy)"
        return (
            f"## Open owner questions (Orchestrator): {open_n} waiting{reach_note}, none offered: "
            f"{budget}. Each default applies at its expiry; "
            "nothing waits on an answer.\n"
            f"{status_line}\n"
        )
    budget = f"asks this week {view['asks']}/{view['weekly']}"
    if view.get("snapshot_ts"):
        # Listed from the last live read because the Brain was locked: say how old it is.
        as_of = time.strftime("%H:%M UTC", time.gmtime(int(view["snapshot_ts"])))
        budget += f" (as of {as_of}; the Brain was busy)"
    if not selected:
        slot = view.get("next_slot_ts")
        when = (
            time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(slot))
            if slot
            else "when an ask ages out"
        )
        return (
            f"## Open owner questions (Orchestrator): {open_n} waiting{reach_note}, none offered: "
            f"{budget} (full; next slot opens {when}). Each default applies at its expiry; "
            "nothing waits on an answer.\n"
            f"{status_line}\n"
        )
    lines = [
        f"## Open owner questions (Orchestrator): {len(selected)} to ask, "
        f"{open_n} waiting{reach_note}, {budget}",
        status_line,
        "Each question carries a default that applies by itself at expiry; nothing waits on it.",
        "Ask ONLY if the owner is typing in this session. A session started by another session, "
        "a scheduled task or any unattended run ignores this block and records nothing.",
        "When the owner's first request in this session is handled, ask these in ONE "
        "AskUserQuestion call: one question per item, each with a short brief (what it decides, "
        "the default, what each option changes) and the default among its options.",
    ]
    if switch_report and any(
        str(r["target"] or "").startswith(OWNER_QUESTION_PRIORITY_PREFIXES) for r in selected
    ):
        lines.append(
            f"For switch:* and capability-improve:* items, brief from the item's line in "
            f"{switch_report}."
        )
    if procedure and any(
        str(r["target"] or "").startswith("capability-improve:") for r in selected
    ):
        lines.append(f"For capability-improve:* items, brief and carry out by {procedure}.")
    lines += [
        f'Record an answer:   {cli} answer <question_id> "<answer>"',
        f"Record a skipped item (default stands, not listed again):   {cli} questions defer "
        "<question_id> ...",
        "Then carry out what the owner decided.",
        "",
    ]
    for i, row in enumerate(selected, 1):
        days = max(0, (row["expires_ts"] - view["now"]) // 86400)
        text = str(row["question"] or "")
        if len(text) > _OWNER_QUESTION_TEXT_MAX:
            text = text[: _OWNER_QUESTION_TEXT_MAX - 1] + "…"
        scope = str(row["target"] or row["repo"] or "fleet")
        if len(scope) > 80:
            scope = scope[:79] + "…"
        lines.append(f"{i}. [{row['question_id']}] {scope} (expires in {days}d)")
        lines.append(f"   Q: {text}")
        lines.append(f"   Default: {row['default_action']}")
        if row["options"]:
            lines.append("   Options: " + " | ".join(row["options"]))
    return "\n".join(lines) + "\n"


def _session_hook_input(stream=None) -> dict:
    """The SessionStart hook's JSON on stdin ({session_id, source, ...}), or {} when there is none.
    Never blocks: a terminal or an idle pipe yields {}."""
    stream = sys.stdin if stream is None else stream
    try:
        if stream.isatty():
            return {}
        try:
            stream.fileno()
        except Exception:  # an in-memory stream: nothing to wait on
            pass
        else:
            import select

            ready, _, _ = select.select([stream], [], [], 0.5)
            if not ready:
                return {}
        data = json.loads(stream.read() or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _owner_question_hook_record_path() -> Path:
    return _owner_question_state_path("owner-question-hook.json")


def _record_owner_question_hook_run(result: str, now: int | None = None) -> None:
    """Count each session-start run by its result, so a gate that refuses every session is visible
    in `questions --funnel` rather than reading as a quiet week (2026-12-15: two days of refusals
    showed only as `surfaced 0`). Best effort: a hook never fails on its own bookkeeping."""
    path = _owner_question_hook_record_path()
    try:
        try:
            rec = json.loads(path.read_text())
        except (OSError, ValueError):
            rec = {}
        if not isinstance(rec, dict):
            rec = {}
        raw_counts = rec.get("counts")
        counts: dict = raw_counts if isinstance(raw_counts, dict) else {}
        counts[result] = int(counts.get(result, 0)) + 1
        ts = int(now if now is not None else time.time())
        rec = {
            "first_ts": int(rec.get("first_ts") or ts),
            "last_ts": ts,
            "last_result": result,
            "counts": counts,
        }
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(rec, sort_keys=True))
        os.replace(tmp, path)
    except OSError:
        pass


def owner_question_hook_runs() -> dict | None:
    """The session-start hook's run counts, or None when it has never recorded a run."""
    try:
        rec = json.loads(_owner_question_hook_record_path().read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(rec, dict):
        return None
    # The queue is the drain of "offered (surfaced queued)": shown beside the counts, so events
    # waiting on the Brain cannot read as listed questions the funnel simply missed.
    rec["queued"] = len(owner_question_pending_events())
    return rec


def owner_question_session_start(env=None, stream=None, now: int | None = None) -> str:
    """Run the surface for one session start and return what the hook prints. Records `surfaced`
    for each question offered. A store error is printed as one line, never raised: a hook that
    dies silently would look exactly like a week with no questions."""
    ok, why = owner_question_session_gate(env)
    if not ok:
        # Outside Claude Code (Cursor runs these hooks too) nothing is recorded: those runs are not
        # sessions the surface is for, and they would outnumber the owner's.
        if why != "not a Claude Code session":
            _record_owner_question_hook_run(f"refused: {why}", now)
        return ""
    session = str(_session_hook_input(stream).get("session_id") or "")
    run_ts = int(now if now is not None else time.time())
    try:
        view = owner_questions_for_session(
            run_ts, timeout=OWNER_QUESTION_HOOK_READ_TIMEOUT_S, mark_repeats=False
        )
    except sqlite3.Error as exc:
        # A lock can outlast any wait (2026-12-17: four minutes), so list the last live read.
        snap = _owner_question_snapshot(run_ts)
        if snap is None:
            _record_owner_question_hook_run("unreadable", now)
            return (
                f"## Open owner questions (Orchestrator): unreadable ({type(exc).__name__}: "
                f"{exc}; no snapshot under {OWNER_QUESTION_SNAPSHOT_MAX_AGE_S // 3600} h)\n"
            )
        view = snap
    except Exception as exc:  # noqa: BLE001 - reported, never raised into session start
        _record_owner_question_hook_run("unreadable", now)
        return f"## Open owner questions (Orchestrator): unreadable ({type(exc).__name__}: {exc})\n"
    from_snapshot = "snapshot_ts" in view
    recorded = "recorded"
    busy = from_snapshot
    if not from_snapshot:
        # The read just found the owner tables, so the writes below skip `_conn`'s full-length
        # schema wait (it retries the schema step at SCHEMA_RETRY_BUSY_MS instead).
        key = _schema_key(DB_PATH)
        if key is not None:
            _SCHEMA_ENSURED.add(key)
        try:
            # Events earlier runs could not write go first, at their own times.
            flush_owner_question_pending_events(timeout=OWNER_QUESTION_HOOK_WRITE_TIMEOUT_S)
            if view.get("repeat_links"):
                mark_owner_question_repeats(
                    view["repeat_links"], timeout=OWNER_QUESTION_HOOK_WRITE_TIMEOUT_S
                )
        except sqlite3.Error:
            # Still queued. The Brain is busy, so this run's record is queued too rather than
            # waiting a second time: one write wait per run keeps the hook inside its 15 s.
            busy = True
        # Save the fresh post-dedup snapshot AFTER mark_owner_question_repeats (which drops any
        # pre-dedup snapshot) so a subsequent Brain lock still has this live read available.
        _save_owner_question_snapshot(view)
    if view["selected"]:
        ids = [r["question_id"] for r in view["selected"]]
        try:
            if busy:
                raise sqlite3.OperationalError("the Brain is busy")
            record_owner_question_events(
                ids, "surfaced", session, timeout=OWNER_QUESTION_HOOK_WRITE_TIMEOUT_S, ts=run_ts
            )
        except sqlite3.Error:
            # The list was read: show it, and queue its listing record for the next run.
            queued = True
            for row in view["selected"]:
                if not _queue_owner_question_events(
                    [row["question_id"]],
                    "surfaced",
                    session,
                    run_ts,
                    occurrence_ts=int(row["ts"]),
                ):
                    queued = False
            recorded = "queued" if queued else "unrecorded"
    tag = " (snapshot)" if from_snapshot else ""
    if view["selected"]:
        _record_owner_question_hook_run(
            "offered" + tag if recorded == "recorded" else f"offered{tag} (surfaced {recorded})",
            now,
        )
    elif view["eligible"]:
        _record_owner_question_hook_run("week full" + tag, now)
    else:
        _record_owner_question_hook_run("nothing open" + tag, now)
    # The path as invoked, not resolved: the mirror is a symlink to a generation directory that a
    # later sync replaces, so a resolved path printed into a session goes stale.
    here = Path(__file__).absolute()
    # Where the tick writes the readable switch review (orchestrate.sh: "$STAMP_DIR/switch-review.md").
    state_dir = os.environ.get("ORCH_STATE_DIR") or str(Path.home() / ".codex" / "orchestrator")
    state_report = Path(state_dir) / "switch-review.md"
    procedure = paths.checkout_root(here.parent) / OWNER_QUESTION_CAPABILITY_PROCEDURE
    return format_owner_question_surface(
        view,
        cli=f"{sys.executable or 'python3'} {here}",
        switch_report=str(state_report) if state_report.exists() else None,
        procedure=str(procedure) if procedure.exists() else None,
    )


def _capability_attribution_of(c: sqlite3.Connection, run_id: str) -> list[tuple[str, str]]:
    """(capability_id, capability_version_id) pairs already attributed to `run_id`.

    Reads the existing edge table rather than re-deriving from prompts or entrypoints, so an
    inherited attribution can never be stronger than the attribution it came from. Only an ACCEPTED
    edge is an attribution: a counterfactual one says the capability's contribution was rejected,
    and `capability_outcome_bridge.backfill_role_capability_edges` inherits by the same rule.
    Returns [] on any failure: attribution telemetry must never break the run that is recording it.
    """
    try:
        rows = c.execute(
            "SELECT DISTINCT capability_id, capability_version_id FROM influence_edges "
            "WHERE target_run_id=? AND influence_type='capability' AND accepted=1 "
            "AND capability_id IS NOT NULL AND capability_version_id IS NOT NULL",
            (str(run_id),),
        ).fetchall()
    except sqlite3.Error:
        return []
    return [(r[0], r[1]) for r in rows]


def _role_outcome_aggregate(c: sqlite3.Connection, role_run_id: str):
    """One attributable failure dominates exclusions/passes, independent of arrival order.

    A role may influence several acting runs. Prefer an attributable failure, then durable
    evidence, then a provisional success, then other eligible outcomes, then exclusions.
    Within a tier use run_id for a stable representative.
    """
    rows = c.execute(
        "SELECT o.verifier_verdict,o.adjudicated_verdict,o.merged,o.ci_status,"
        "o.durability,o.notes,o.failure_class,e.target_run_id FROM influence_edges e "
        "JOIN outcomes o ON o.run_id=e.target_run_id WHERE e.source_run_id=? "
        "AND e.influence_type='role' AND e.accepted=1",
        (role_run_id,),
    ).fetchall()
    failures = {"reverted", "reworked", "reopened", "broke_later", "abandoned"}

    def rank(row):
        vv, av, _merged, _ci, durability, _notes, excluded, run_id = row
        if excluded in LEARNING_EXCLUDED_FAILURE_CLASSES:
            tier = 0
        elif durability in failures or str(av or vv or "").upper() in {
            "FAIL",
            "FAILURE",
            "NON_PASS",
        }:
            tier = 4
        elif durability == "durable":
            tier = 3
        elif _is_success(durability, av, vv):
            tier = 2
        else:
            tier = 1
        return tier, str(run_id)

    return max(rows, key=rank) if rows else None


def _propagate_outcome_lineage_in_conn(c: sqlite3.Connection, target_run_id: str) -> int:
    """Back-propagate a target's current terminal state over accepted edges only."""
    outcome = c.execute(
        "SELECT verifier_verdict,adjudicated_verdict,merged,ci_status,durability,notes,"
        "failure_class FROM outcomes WHERE run_id=?",
        (target_run_id,),
    ).fetchone()
    if outcome is None:
        return 0
    vv, av, merged, ci_status, durability, downstream_notes, failure_class = outcome
    # A role inherits the acting run's verdict, so it inherits that verdict's exclusion too: copying
    # every other field and dropping this one is how 7 role:triage runs trained on closed-issue
    # labels their acting runs were never judged by. Only an excluded class travels; None writes
    # nothing in a generic patch. Role aggregation below clears only inherited exclusions,
    # preserving a role's own infrastructure class across subsequent propagation.
    role_failure_class = (
        failure_class if failure_class in LEARNING_EXCLUDED_FAILURE_CLASSES else None
    )
    terminal_verdict = av or vv or ci_status
    target_event_id = _latest_completion_event_id(c, target_run_id)
    rows = c.execute(
        "SELECT edge_id,source_event_id,source_run_id,influence_type,influence_id "
        "FROM influence_edges WHERE target_run_id=? AND accepted=1",
        (target_run_id,),
    ).fetchall()
    propagated = 0
    for edge_id, source_event_id, source_run_id, influence_type, influence_id in rows:
        now = int(time.time())
        c.execute(
            "UPDATE influence_edges SET target_event_id=COALESCE(?,target_event_id),"
            "outcome_verdict=?,merged=?,durability=?,propagated_ts=? WHERE edge_id=?",
            (
                target_event_id,
                terminal_verdict,
                int(merged) if merged is not None else None,
                durability,
                now,
                edge_id,
            ),
        )
        if source_event_id:
            row = c.execute(
                "SELECT run_id,event_type,phase,producer,status,payload_json,attempt_id,"
                "capability_id,capability_version_id "
                "FROM completion_events WHERE event_id=?",
                (source_event_id,),
            ).fetchone()
            if row:
                (
                    source_event_run,
                    event_type,
                    phase,
                    producer,
                    status,
                    payload_json,
                    attempt_id,
                    capability_id,
                    capability_version_id,
                ) = row
                try:
                    source_payload = json.loads(payload_json or "{}")
                except json.JSONDecodeError:
                    source_payload = {}
                source_payload = _merge_completion_payload(
                    source_payload,
                    {
                        "result": {
                            "influenced_run_id": target_run_id,
                            "outcome_verdict": terminal_verdict,
                            "influence_type": influence_type,
                            "influence_id": influence_id,
                        },
                        "delivery": {"merged": bool(merged) if merged is not None else None},
                        "durability": {"status": durability},
                    },
                )
                _record_completion_event_in_conn(
                    c,
                    source_event_run,
                    event_type=event_type,
                    phase=phase,
                    producer=producer,
                    status=status,
                    payload=source_payload,
                    attempt_id=attempt_id,
                    capability_id=capability_id,
                    capability_version_id=capability_version_id,
                    event_id=source_event_id,
                )
        if influence_type == "role" and source_run_id:
            role_row = c.execute(
                "SELECT role_name FROM runs WHERE run_id=?", (source_run_id,)
            ).fetchone()
            if role_row and role_row[0]:
                role_notes = f"automatically influenced {target_run_id}"
                if downstream_notes:
                    role_notes += f"; downstream notes: {downstream_notes}"
                aggregate = _role_outcome_aggregate(c, source_run_id)
                if aggregate:
                    (
                        role_vv,
                        role_av,
                        role_merged,
                        role_ci,
                        role_durability,
                        aggregate_notes,
                        role_class,
                        aggregate_run,
                    ) = aggregate
                    role_notes = f"automatically influenced {aggregate_run}"
                    if aggregate_notes:
                        role_notes += f"; downstream notes: {aggregate_notes}"
                else:
                    role_vv, role_av, role_merged, role_ci, role_durability = (
                        vv,
                        av,
                        merged,
                        ci_status,
                        durability,
                    )
                    aggregate_notes, role_class = role_notes, role_failure_class
                role_class_origin = "inherited" if role_class is not None else None
                previous = c.execute(
                    "SELECT failure_class,failure_class_origin FROM outcomes WHERE run_id=?",
                    (source_run_id,),
                ).fetchone()
                if (
                    previous
                    and previous[0] in LEARNING_EXCLUDED_FAILURE_CLASSES
                    and previous[1] != "inherited"
                ):
                    # A role's own infrastructure exclusion is not inherited attribution debt.
                    role_class = previous[0]
                    role_class_origin = "own"
                    role_notes = f"role own exclusion {role_class}; {role_notes}"
                # Generic late updates deliberately ignore None; a role aggregate replaces the
                # inherited verdict, delivery, durability, and exclusion fields atomically so a
                # newly-excluded acting run cannot leave stale PASS/durable credit behind when
                # another acting run (e.g. a pending peer) becomes the aggregate representative.
                _record_outcome_in_conn(
                    c,
                    source_run_id,
                    verifier_verdict=role_vv,
                    adjudicated_verdict=role_av,
                    merged=role_merged,
                    ci_status=role_ci,
                    durability=role_durability,
                    notes=role_notes,
                    propagate_lineage=False,
                    failure_class=role_class,
                    failure_class_origin=role_class_origin,
                    replace_nulls=True,
                )
        propagated += 1
    accepted_role = c.execute(
        "SELECT source_run_id FROM influence_edges WHERE target_run_id=? "
        "AND accepted=1 AND influence_type='role' AND source_run_id IS NOT NULL "
        "ORDER BY created_ts,edge_id LIMIT 1",
        (target_run_id,),
    ).fetchone()
    if accepted_role:
        c.execute(
            "UPDATE outcomes SET influenced_by_run_id=COALESCE(influenced_by_run_id,?) "
            "WHERE run_id=?",
            (accepted_role[0], target_run_id),
        )
    return propagated


def _record_outcome_in_conn(
    c: sqlite3.Connection,
    run_id,
    verifier_verdict=None,
    adjudicated_verdict=None,
    merged=None,
    ci_status=None,
    durability=None,
    notes=None,
    influenced_by_run_id=None,
    propagate_lineage: bool = True,
    failure_class=None,
    failure_class_origin="own",
    *,
    replace_nulls: bool = False,
):
    row = c.execute("SELECT run_id FROM outcomes WHERE run_id=?", (run_id,)).fetchone()
    values = [
        ("verifier_verdict", verifier_verdict),
        ("adjudicated_verdict", adjudicated_verdict),
        ("merged", merged),
        ("ci_status", ci_status),
        ("durability", durability),
        ("notes", notes),
        ("influenced_by_run_id", influenced_by_run_id),
        ("failure_class", failure_class),
        ("failure_class_origin", failure_class_origin if failure_class is not None else None),
    ]
    if row:  # late-arriving update (e.g. a durability sweep days later) — patch, don't clobber
        sets, vals = [], []
        for k, v in values:
            if replace_nulls and k != "influenced_by_run_id":
                if k == "durability" and v is None:
                    v = "pending"
                sets.append(f"{k}=?")
                vals.append(int(v) if isinstance(v, bool) else v)
            elif v is not None:
                sets.append(f"{k}=?")
                vals.append(int(v) if isinstance(v, bool) else v)
        if durability is not None:
            # A closure receipt is a first-action deadline fact, not a fresh sweep.
            # Keep its first timestamp even when the deterministic receipt is retried.
            sets.append(
                "durability_checked_ts=COALESCE(durability_checked_ts,?)"
                if str(run_id).startswith("supervisor-close:")
                else "durability_checked_ts=?"
            )
            vals.append(int(time.time()))
        elif replace_nulls and not str(run_id).startswith("supervisor-close:"):
            sets.append("durability_checked_ts=?")
            vals.append(None)
        if not sets:
            return
        vals.append(run_id)
        c.execute(f"UPDATE outcomes SET {','.join(sets)} WHERE run_id=?", vals)
    else:
        c.execute(
            "INSERT INTO outcomes "
            "(run_id, verifier_verdict, adjudicated_verdict, merged, ci_status, durability, "
            "durability_checked_ts, notes, influenced_by_run_id, failure_class,failure_class_origin) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                run_id,
                verifier_verdict,
                adjudicated_verdict,
                int(merged) if merged is not None else None,
                ci_status,
                durability or "pending",
                int(time.time()) if durability else None,
                notes,
                influenced_by_run_id,
                failure_class,
                failure_class_origin if failure_class is not None else None,
            ),
        )
    stored = c.execute(
        "SELECT verifier_verdict,adjudicated_verdict,merged,ci_status,durability,"
        "durability_checked_ts FROM outcomes WHERE run_id=?",
        (run_id,),
    ).fetchone()
    if stored:
        vv, av, stored_merged, stored_ci, stored_durability, checked_ts = stored
        payload = {
            "verification": {
                "verifier_verdict": vv,
                "adjudicated_verdict": av,
            },
            "delivery": {
                "merged": bool(stored_merged) if stored_merged is not None else None,
                "ci_status": stored_ci,
            },
            "durability": {"status": stored_durability, "checked_ts": checked_ts},
            "result": {"outcome_verdict": av or vv},
        }
        run_delivery = c.execute(
            "SELECT target,pr_number FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if stored_merged and run_delivery and run_delivery[1] is not None:
            target, pr_number = run_delivery
            repo = str(target or "").split("#", 1)[0]
            pr_ref = f"github-pr:{repo}#{int(pr_number)}"
            _record_completion_event_in_conn(
                c,
                run_id,
                event_type="completion",
                phase="artifact",
                producer="feedback.record_outcome",
                status="merged",
                payload={
                    **payload,
                    "artifact_refs": [
                        {
                            "artifact_id": pr_ref,
                            "kind": "github-pr",
                            "content_hash": _completion_hash(pr_ref),
                            "ref_class": "delivery",
                        }
                    ],
                },
            )
        if vv is not None or av is not None:
            # NAME THE GATE. The miner refuses an episode whose verification does not say WHAT
            # passed (`unnamed_verification`) -- correctly, because "it passed" is precisely the
            # gameable label the evidence contract exists to reject. This payload carried the
            # verdicts but never the gate, so every otherwise-complete episode was ineligible.
            #
            # `acceptance_gate_ids` is the top-level field `normalize_episode` falls back to, and
            # it is named ONLY when a gate actually ran: CI is a real, checkable gate whose status
            # travels in `delivery.ci_status` in this same payload, so the claim is substantiated.
            # With no CI there is nothing to point at, so the verification stays unnamed and the
            # episode stays ineligible -- the honest outcome, not a gap to paper over with a
            # constant. (A caller-supplied gate id would be better still; this uses evidence
            # record_outcome already holds rather than inventing a parameter.)
            verification_payload: dict[str, Any] = dict(payload)
            if stored_ci:
                verification_payload["acceptance_gate_ids"] = ["ci"]
            _record_completion_event_in_conn(
                c,
                run_id,
                event_type="verification",
                phase="verification",
                producer="feedback.record_outcome",
                status=av or vv,
                payload=verification_payload,
            )
        if stored_merged is not None or stored_ci is not None:
            _record_completion_event_in_conn(
                c,
                run_id,
                event_type="delivery",
                phase="delivery",
                producer="feedback.record_outcome",
                status="merged" if stored_merged else stored_ci,
                payload=payload,
            )
        _record_completion_event_in_conn(
            c,
            run_id,
            event_type="completion",
            phase="outcome",
            producer="feedback.record_outcome",
            status=av or vv or stored_ci or "recorded",
            payload=payload,
        )
        if durability is not None:
            _record_completion_event_in_conn(
                c,
                run_id,
                event_type="durability",
                phase="durability",
                producer="feedback.record_outcome",
                status=stored_durability,
                payload=payload,
            )
    if propagate_lineage:
        _propagate_outcome_lineage_in_conn(c, run_id)


def role_task_type(role_name: str) -> str:
    """Task-type namespace for learning backend fit for an agent-role."""
    role = (role_name or "").strip().lower().replace("_", "-")
    if not role:
        raise ValueError("role_name is required")
    return f"role:{role}"


@_journaled
def record_role_run(
    run_id: str,
    role_name: str,
    target: str,
    agent: str,
    *,
    mode: str | None = "role",
    reasoning_level: str | None = None,
    backend_run_id: str | None = None,
    action: str | None = None,
    decision_source: str | None = None,
    proposal: dict | None = None,
    rationale: str | None = None,
    model: str | None = None,
    ts: int | None = None,
    batch_id: str | None = None,
    source: str | None = None,
    report_state: str | None = None,
    cost_tokens_in: int | None = None,
    cost_tokens_out: int | None = None,
    imputed: bool | None = None,
):
    """Record a role invocation as its own learnable run.

    `model` is COST TELEMETRY, not provenance. A role run is advisory (non-worker), and the value
    may be a synthetic adapter tag like `codex:assess:default`, so it must never be read as a
    provider-resolved identity for a worker attempt. Recording it closes a real gap: 450 local role
    runs carried `model=NULL`, which makes their spend unattributable -- and missing cost telemetry
    must never read as free.

    The backend's raw offload/delegate run remains separate. This role run is the
    unit that later receives the downstream outcome it influenced, giving the
    learner a per-role `(role:<name>, backend)` surface without contaminating the
    normal task-type weights.
    """
    for count in (cost_tokens_in, cost_tokens_out):
        if count is not None and (type(count) is not int or count < 0):
            raise ValueError("role token usage must be nonnegative integers or None")
    metadata = {
        "cost_tokens_in": cost_tokens_in,
        "cost_tokens_out": cost_tokens_out,
        "imputed": (
            imputed if imputed is not None else cost_tokens_in is None and cost_tokens_out is None
        ),
        "cost_scale": COST_SCALE,
        "role": role_name,
        "backend_run_id": backend_run_id,
        "action": action,
        "decision_source": decision_source,
        "proposal": proposal,
        "source": source,
        "report_state": report_state,
    }
    if batch_id is not None:
        metadata["batch_id"] = batch_id

    # Roles are the ONE production path that already knows which capability it is, so they are
    # where capability attribution can start. Until 2026-08-11 the id was passed only into a
    # completion-event payload and never to record_run, so no influence edge was ever tagged with
    # a capability — 81 edges, 0 tagged. `reconcile_causal_lifecycle` reads exactly those tagged
    # edges, so capability-level causal evidence stayed at zero no matter how much work ran, and
    # every gate was unliftable by construction. record_run resolves the version from the ledger
    # (all role capabilities carry lineage since adoption), so passing the id here is what makes
    # the evidence loop turn.
    role_capability_id = f"role-{str(role_name).strip().lower()}"
    # An offload PRODUCED this proposal whenever there is a backend run id, and the role's
    # capability attribution inherits onto whatever run acts on the advice — so tagging it here is
    # how the transport finally gets an outcome instead of only an invocation count. Recorded link,
    # not a guess: backend_run_id IS the offload's run. Omitted when the proposal was replayed
    # offline, because then no offload ran. (2026-08-21)
    capability_ids = [role_capability_id]
    if backend_run_id:
        capability_ids.append("offload")
    record_run(
        run_id,
        target,
        role_task_type(role_name),
        agent,
        mode=mode,
        reasoning_level=reasoning_level,
        decomposition={k: v for k, v in metadata.items() if v is not None},
        rationale=rationale or decision_source,
        ts=ts,
        role_name=role_name,
        model=model,
        source=source if source == "retrospective" else None,
        capability_ids=capability_ids,
    )
    if cost_tokens_in is not None or cost_tokens_out is not None:
        # Token effort is a proxy, never complete-source USD. Record-only retries
        # must not overwrite a richer session receipt that arrived meanwhile.
        with _conn() as c:
            c.execute(
                "INSERT INTO costs (run_id,tokens_in,tokens_out,cost_usd,latency_s,source,pulled_ts) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
                "tokens_in=excluded.tokens_in,tokens_out=excluded.tokens_out,pulled_ts=excluded.pulled_ts "
                "WHERE costs.source='ledger'",
                (
                    run_id,
                    cost_tokens_in or 0,
                    cost_tokens_out or 0,
                    0.0,
                    0.0,
                    "ledger",
                    int(time.time()),
                ),
            )
    record_completion_event(
        run_id,
        event_type="role",
        phase="execution",
        producer="feedback.record_role_run",
        status=action or "recorded",
        payload={
            "role_ids": [role_name],
            "capability_ids": [f"role-{str(role_name).strip().lower()}"],
            "result": {
                "action_id": action,
                "decision_source_id": decision_source,
                "backend_run_id": backend_run_id,
                "proposal_hash": _completion_hash(proposal) if proposal else None,
            },
        },
    )


def role_cost_report(run_id: str | None, agent: str | None, db: Path | None = None) -> dict:
    """Read whole-run dollars or an explicitly imputed estimate on the existing scale.

    Estimates never enter costs or masquerade as native usage. No eligible pool
    means UNMEASURED, rather than an invented zero-dollar observation.
    """
    result = {
        "scale": COST_SCALE,
        "status": "unmeasured",
        "cost_usd": None,
        "imputed": False,
        "source": "no_eligible_pool",
    }
    with sqlite3.connect(f"file:{(db or DB_PATH).resolve()}?mode=ro", uri=True) as c:
        row = c.execute("SELECT cost_usd,source FROM costs WHERE run_id=?", (run_id,)).fetchone()
        if (
            row
            and row[1] in COMPLETE_COST_SOURCES
            and isinstance(row[0], (int, float))
            and math.isfinite(row[0])
            and row[0] > 0
        ):
            return {
                **result,
                "status": "measured",
                "cost_usd": row[0],
                "imputed": False,
                "source": row[1],
            }
        since = int(time.time()) - RELEARN_WINDOW_DAYS * 86400
        agents = {
            r[0]
            for r in c.execute(
                "SELECT DISTINCT agent FROM runs WHERE ts>=? AND agent IS NOT NULL", (since,)
            )
        }
        telemetry = _cost_telemetry(c, agents, since)
        marks = ",".join("?" for _ in COMPLETE_COST_SOURCES)
        pools = [
            (a, cost)
            for a, cost in c.execute(
                "SELECT r.agent,co.cost_usd FROM runs r JOIN costs co ON r.run_id=co.run_id "
                f"WHERE r.ts>=? AND r.agent IS NOT NULL AND co.source IN ({marks}) AND co.cost_usd>0",
                (since, *sorted(COMPLETE_COST_SOURCES)),
            )
            if telemetry[a]["valid"] and math.isfinite(cost)
        ]
        own = [cost for a, cost in pools if a == agent]
        if own:
            return {
                **result,
                "status": "imputed",
                "imputed": True,
                "cost_usd": sum(own) / len(own),
                "source": "agent_global",
            }
        all_costs = sorted(cost for _a, cost in pools)
        if all_costs:
            return {
                **result,
                "status": "imputed",
                "imputed": True,
                "cost_usd": all_costs[len(all_costs) // 2],
                "source": "global_median",
            }
    return result


@_journaled
def record_role_selector_event(
    role_name: str,
    selector_status: str,
    *,
    reason: str,
    target: str | None = None,
    matched: bool = False,
    invoked: bool = False,
    accepted: bool | None = None,
    disagreement: bool = False,
    role_run_id: str | None = None,
) -> dict:
    """Record a bounded role-selector decision in the existing completion-event plane.

    Selector misses are learning evidence too: ``no_matching_work`` is intentionally
    distinct from ``matched_not_invoked`` (gate, capacity, or per-cycle cap).  The
    event contains IDs and booleans only; no prompt, issue body, or backend output is
    copied into the Brain.
    """
    role = str(role_name or "").strip().lower().replace("_", "-")
    if not role:
        raise ValueError("role_name is required")
    selector_status = str(selector_status or "").strip().lower()
    if selector_status not in {"no_matching_work", "matched_not_invoked", "invoked"}:
        raise ValueError(f"invalid role selector status={selector_status!r}")
    identity = role_run_id or (
        "role-selector:"
        + hashlib.sha256(
            f"{role}|{target or ''}|{selector_status}|{reason}|{time.time_ns()}".encode()
        ).hexdigest()[:24]
    )
    return record_completion_event(
        identity,
        event_type="role",
        phase="trigger" if not invoked else "decision",
        producer="roles",
        status="recorded",
        payload={
            "role_ids": [role],
            "capability_ids": [f"role-{role}"],
            "result": {
                "selector_status": selector_status,
                "selector_reason_id": str(reason or "unspecified")[:96],
                "matched": bool(matched),
                "invoked": bool(invoked),
                "accepted": accepted,
                "disagreement": bool(disagreement),
            },
        },
    )


def role_activation_metrics(*, conn: sqlite3.Connection | None = None) -> dict:
    """Summarize role activation, linkage, durability, and evidence readiness."""
    c = conn or _conn()
    close = conn is None
    roles = ("redirect", "prompt", "decomposer", "triage", "adjudicator")
    try:
        rows = c.execute(
            "SELECT payload_json FROM completion_events "
            "WHERE event_type='role' AND producer='roles'"
        ).fetchall()
        selector: dict[str, dict[str, Any]] = {
            role: {
                "matched": 0,
                "invoked": 0,
                "accepted": 0,
                "rejected": 0,
                "disagreement": 0,
                "no_matching_work": 0,
                "matched_not_invoked": 0,
            }
            for role in roles
        }
        for (raw,) in rows:
            try:
                payload = json.loads(raw or "{}")
            except (TypeError, json.JSONDecodeError):
                continue
            role_ids = payload.get("role_ids") or []
            if not role_ids or role_ids[0] not in selector:
                continue
            out: dict[str, Any] = selector[role_ids[0]]
            result = payload.get("result") or {}
            status = result.get("selector_status")
            if status in out:
                out[status] += 1
            # ``invoked`` is already represented by the selector status above.
            # Counting its redundant payload boolean would report every invocation twice.
            for key in ("matched", "disagreement"):
                if result.get(key) is True:
                    out[key] += 1
            if result.get("accepted") is True:
                out["accepted"] += 1
            elif result.get("accepted") is False:
                out["rejected"] += 1

        for role in roles:
            linked, durable = c.execute(
                "SELECT COUNT(*),SUM(CASE WHEN ie.durability='durable' THEN 1 ELSE 0 END) "
                "FROM influence_edges ie JOIN runs r ON r.run_id=ie.source_run_id "
                "WHERE ie.influence_type='role' AND ie.accepted=1 AND r.role_name=?",
                (role,),
            ).fetchone()
            role_runs = int(
                c.execute("SELECT COUNT(*) FROM runs WHERE role_name=?", (role,)).fetchone()[0]
            )
            out = selector[role]
            out["role_runs"] = role_runs
            out["linked"] = int(linked or 0)
            out["durable"] = int(durable or 0)
            # Role-specific observations are intentionally conservative.  This is
            # promotion readiness, not a benchmark or autonomy switch.
            out["evidence_readiness"] = (
                "ready_for_review"
                if out["linked"] >= 5 and out["durable"] >= 3 and out["rejected"] >= 1
                else "collecting"
            )
            out["profile_fit"] = "observed" if role_runs >= 3 else "insufficient_role_runs"
        return {"roles": selector}
    finally:
        if close:
            c.close()


@_journaled
def join_role_to_outcome(
    role_run_id: str,
    influenced_run_id: str,
    *,
    accepted: bool = True,
    notes: str | None = None,
) -> dict:
    """Join a role invocation to the downstream outcome it influenced.

    `influenced_by_run_id` is stamped on the downstream outcome for auditability.
    When the downstream outcome already exists and the role's advice was accepted,
    the same outcome is mirrored onto the role run so existing `relearn_quality`
    can learn backend fit for `task_type='role:<name>'`.
    """
    if not role_run_id or not influenced_run_id:
        raise ValueError("role_run_id and influenced_run_id are required")
    with _conn() as c:
        role_row = c.execute(
            "SELECT role_name, task_type FROM runs WHERE run_id=?", (role_run_id,)
        ).fetchone()
        if not role_row or not role_row[0]:
            raise ValueError(f"{role_run_id!r} is not a recorded role run")
        edge = _record_influence_edge_in_conn(
            c,
            target_run_id=influenced_run_id,
            influence_type="role",
            influence_id=role_run_id,
            source_run_id=role_run_id,
            accepted=accepted,
            metadata={"notes_hash": _completion_hash(notes) if notes else None},
            # DECLARED UNLINKED: the influenced run may be an advisory role run, which is written to
            # `runs` but never emits a completion envelope, so there is no event to point at. That
            # is a legitimate ASSOCIATION and not causal evidence -- `capability_causal_evidence`
            # correctly refuses to consume it. Saying so here is what keeps the guard meaningful for
            # every other caller.
            allow_unlinked=True,
        )
        downstream = c.execute(
            "SELECT verifier_verdict, adjudicated_verdict, merged, ci_status, durability, notes "
            "FROM outcomes WHERE run_id=?",
            (influenced_run_id,),
        ).fetchone()
        if downstream is None:
            return {
                "role_run_id": role_run_id,
                "influenced_run_id": influenced_run_id,
                "linked": False,
                "synced": False,
                "edge_id": edge["edge_id"],
                "reason": "influenced run has no outcome yet",
            }
        if not accepted:
            return {
                "role_run_id": role_run_id,
                "influenced_run_id": influenced_run_id,
                "linked": True,
                "synced": False,
                "edge_id": edge["edge_id"],
                "reason": "role proposal was not accepted/applied",
            }
        _propagate_outcome_lineage_in_conn(c, influenced_run_id)
        if notes:
            c.execute(
                "UPDATE outcomes SET notes=? || CASE WHEN COALESCE(notes,'')<>'' "
                "THEN '; ' || notes ELSE '' END WHERE run_id=?",
                (notes, role_run_id),
            )
    return {
        "role_run_id": role_run_id,
        "influenced_run_id": influenced_run_id,
        "linked": True,
        "synced": True,
        "task_type": role_row[1],
        "edge_id": edge["edge_id"],
    }


def record_skill_invocation(
    skill_id: str,
    version_hash: str,
    *,
    phase: str = "execution",
    artifacts: list[dict] | None = None,
    influenced_run_ids: list[str] | None = None,
    result: str = "recorded",
    accepted: bool = True,
    invocation_id: str | None = None,
    acceptance_gate_id: str | None = None,
) -> dict:
    """Lightweight local skill protocol: IDs/hashes in, bounded lineage out."""
    skill_id = str(skill_id or "").strip()
    if not skill_id:
        raise ValueError("skill_id is required")
    normalized_phase = str(phase or "execution").strip().lower().replace("-", "_")
    if normalized_phase in {"invoke", "invocation", "run"}:
        normalized_phase = "execution"
    if normalized_phase not in VALID_COMPLETION_PHASES:
        raise ValueError(f"invalid skill phase={phase!r}")
    version = str(version_hash or "").strip()
    if not re.fullmatch(r"(?:sha256:)?[a-fA-F0-9]{64}", version):
        version = _completion_hash(version)
    invocation_id = invocation_id or (
        "skill-invocation:"
        + hashlib.sha256(f"{skill_id}|{version}|{time.time_ns()}".encode()).hexdigest()[:24]
    )
    run_id = f"skill:{skill_id}:{invocation_id.rsplit(':', 1)[-1]}"
    with _conn() as c:
        event = _record_completion_event_in_conn(
            c,
            run_id,
            event_type="skill",
            phase=normalized_phase,
            producer="feedback.record_skill_invocation",
            status=result,
            payload={
                "skill_ids": [skill_id],
                "skill": {
                    "skill_id": skill_id,
                    "version_hash": version,
                    "phase": normalized_phase,
                    "result": result,
                    "accepted": bool(accepted),
                },
                "artifact_refs": artifacts or [],
                "result": {"status": result},
            },
            event_id=invocation_id,
        )
        edges = []
        for target_run_id in influenced_run_ids or []:
            edge = _record_influence_edge_in_conn(
                c,
                target_run_id=target_run_id,
                influence_type="skill",
                influence_id=skill_id,
                source_run_id=run_id,
                source_event_id=event["event_id"],
                accepted=accepted,
                acceptance_gate_id=acceptance_gate_id,
                metadata={"version_hash": version},
            )
            _propagate_outcome_lineage_in_conn(c, target_run_id)
            edges.append(edge["edge_id"])
    return {
        "invocation_id": invocation_id,
        "event_id": event["event_id"],
        "run_id": run_id,
        "edge_ids": edges,
        "accepted": bool(accepted),
    }


def completion_event_health(*, conn: sqlite3.Connection | None = None) -> dict:
    """Compact lineage/completeness metrics shared by reports and capability miners."""
    c = conn or _conn()
    close = conn is None
    try:
        total = int(c.execute("SELECT COUNT(*) FROM completion_events").fetchone()[0])
        complete = int(
            c.execute(
                "SELECT COUNT(DISTINCT run_id) FROM completion_events "
                "WHERE phase IN ('outcome','durability') AND validation_status='accepted'"
            ).fetchone()[0]
        )
        redacted = int(
            c.execute(
                "SELECT COUNT(*) FROM completion_events WHERE validation_status='redacted'"
            ).fetchone()[0]
        )
        rejected = int(
            c.execute(
                "SELECT COUNT(*) FROM completion_events WHERE validation_status='rejected'"
            ).fetchone()[0]
        )
        durable = int(
            c.execute(
                "SELECT COUNT(DISTINCT ce.run_id) FROM completion_events ce JOIN outcomes o "
                "ON o.run_id=ce.run_id WHERE o.durability='durable'"
            ).fetchone()[0]
        )
        accepted = int(
            c.execute("SELECT COUNT(*) FROM influence_edges WHERE accepted=1").fetchone()[0]
        )
        accepted_linked = int(
            c.execute(
                "SELECT COUNT(*) FROM influence_edges WHERE accepted=1 AND propagated_ts IS NOT NULL "
                "AND (outcome_verdict IS NOT NULL OR durability IS NOT NULL)"
            ).fetchone()[0]
        )
        orphan_edges = int(
            c.execute(
                "SELECT COUNT(*) FROM influence_edges ie WHERE "
                "(ie.target_event_id IS NULL OR NOT EXISTS "
                "(SELECT 1 FROM completion_events ce WHERE ce.event_id=ie.target_event_id)) "
                "OR (ie.source_event_id IS NOT NULL AND NOT EXISTS "
                "(SELECT 1 FROM completion_events ce WHERE ce.event_id=ie.source_event_id))"
            ).fetchone()[0]
        )
        return {
            "schema_version": COMPLETION_EVENT_SCHEMA_VERSION,
            "total": total,
            "complete": complete,
            "redacted": redacted,
            "rejected": rejected,
            "orphan_edges": orphan_edges,
            "durable": durable,
            "accepted_influence_total": accepted,
            "accepted_influence_linked": accepted_linked,
            "accepted_influence_missing_outcome": max(0, accepted - accepted_linked),
            "accepted_influence_link_coverage": (
                round(accepted_linked / accepted, 4) if accepted else None
            ),
        }
    finally:
        if close:
            c.close()


def _table_exists(c: sqlite3.Connection, table: str) -> bool:
    return (
        c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        is not None
    )


def _routing_metadata_dict(raw: str | None) -> dict:
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _normalized_sha256_id(value: str | None) -> str | None:
    text = str(value or "").strip().lower()
    if not text:
        return None
    if re.fullmatch(r"sha256:[a-f0-9]{64}", text):
        return text
    if re.fullmatch(r"[a-f0-9]{64}", text):
        return f"sha256:{text}"
    return _completion_hash(text)


# Research-subject runs exported beyond the recency window (see completion_event_episodes). 807
# existed on 2026-12-13, growing by about 250 a month; the cap bounds the export, not the miner.
RESEARCH_RUN_EXPORT_CAP = 20000


def completion_event_episodes(
    *,
    limit: int = 1000,
    accepted_only: bool = True,
    durable_only: bool = False,
    research_runs: bool = True,
    conn: sqlite3.Connection | None = None,
) -> list[dict]:
    """Canonical pure completion-event boundary for miners and status consumers.

    ``limit`` bounds the newest runs, not events. With ``research_runs`` (the default) every run
    whose experiment names a research subject is exported too, up to ``RESEARCH_RUN_EXPORT_CAP``,
    because those are the runs the pattern miner exists for and a recency window does not reach
    them. Every accepted phase for those runs is
    returned and bound to one deterministic successful worker attempt. Run-level
    events keep their stored NULL attempt in SQLite but expose the canonical
    attempt in this joined envelope; evaluator/verifier models never qualify.
    """
    c = conn or _conn()
    close = conn is None
    try:
        # Instrumentation-only runs prove plumbing; they are not productive
        # completion episodes and must never seed Pattern Miner candidates.
        run_clauses = ["COALESCE(r.assignment,'experimental')<>'instrumentation'"]
        if accepted_only:
            run_clauses.append("ce.validation_status='accepted'")
        if durable_only:
            run_clauses.append(
                "EXISTS (SELECT 1 FROM outcomes o WHERE o.run_id=ce.run_id AND o.durability='durable')"
            )
        run_where = "WHERE " + (" AND ".join(run_clauses) if run_clauses else "1=1")
        run_ids = [
            row[0]
            for row in c.execute(
                "SELECT ce.run_id,MAX(ce.updated_ts) last_ts FROM completion_events ce "
                "LEFT JOIN runs r ON r.run_id=ce.run_id "
                f"{run_where} GROUP BY ce.run_id ORDER BY last_ts DESC,ce.run_id DESC LIMIT ?",
                (max(1, min(int(limit), 10000)),),
            ).fetchall()
        ]
        # THE MINER'S POPULATION IS RESEARCH ROUNDS, AND A RECENCY WINDOW NEVER REACHES THEM.
        # The window above is the newest `limit` runs by their newest event. Production
        # outcome writers re-touch thousands of events an hour, so on 2026-12-13 the 1,000-run
        # window the tick exports spanned about two hours and held 0 of the 807 runs whose
        # experiment names a research subject -- the only runs the miner can accept. It
        # reported "accepted 0 / excluded 4594 no_research_subject" on every run, and the
        # exclusion read as "production-only corpus" when it was the export's window. So
        # every research-subject run is exported as well, whatever its age: the miner
        # mines a complete snapshot, and its independent-subject thresholds need every round.
        if research_runs and _table_exists(c, "research_subject_experiments"):
            seen = set(run_ids)
            for (research_run_id,) in c.execute(
                "SELECT DISTINCT ce.run_id FROM completion_events ce "
                "JOIN runs r ON r.run_id=ce.run_id "
                "JOIN research_subject_experiments x ON x.exp_id=r.experiment_id "
                f"{run_where} ORDER BY ce.run_id LIMIT ?",
                (RESEARCH_RUN_EXPORT_CAP,),
            ).fetchall():
                if research_run_id not in seen:
                    seen.add(research_run_id)
                    run_ids.append(research_run_id)
        if not run_ids:
            return []
        placeholders = ",".join("?" for _ in run_ids)
        event_clauses = [
            f"ce.run_id IN ({placeholders})",
            "ce.phase IN ('trigger','decision','execution','artifact','verification','outcome','durability')",
        ]
        params: list = list(run_ids)
        if accepted_only:
            event_clauses.append("ce.validation_status='accepted'")
        rows = c.execute(
            "SELECT ce.event_id,ce.schema_version,ce.run_id,ce.attempt_id,ce.event_type,"
            "ce.phase,ce.producer,ce.status,ce.validation_status,ce.payload_json,"
            "ce.content_hash,ce.redaction_count,ce.created_ts,ce.updated_ts,"
            "r.target,r.task_type,r.experiment_id,r.routing_metadata,r.agent "
            "FROM completion_events ce LEFT JOIN runs r ON r.run_id=ce.run_id WHERE "
            + " AND ".join(event_clauses)
            + " ORDER BY ce.updated_ts DESC,ce.run_id DESC,"
            "CASE ce.phase WHEN 'trigger' THEN 1 WHEN 'decision' THEN 2 "
            "WHEN 'execution' THEN 3 WHEN 'artifact' THEN 4 WHEN 'verification' THEN 5 "
            "WHEN 'delivery' THEN 6 WHEN 'outcome' THEN 7 WHEN 'durability' THEN 8 END,"
            "ce.event_id",
            params,
        ).fetchall()

        # Raw Brain rows retain multiple producer observations.  The miner
        # boundary exports exactly one canonical event per run/phase.
        def canonical_rank(row: tuple) -> tuple:
            event_type, phase, producer, status = row[4], row[5], row[6], row[7]
            producer_rank = 0
            event_rank = 0
            if phase == "execution":
                event_rank = 2 if event_type == "completion" else 1
            elif phase == "verification":
                producer_rank = {
                    "local_verify": 4,
                    "runtime_ac": 4,
                    "adversarial": 3,
                    "feedback.record_outcome": 1,
                }.get(producer, 2)
                event_rank = 2 if event_type in {"verification", "panel"} else 1
            terminal_rank = (
                1
                if status
                in {
                    "succeeded",
                    "pass",
                    "fail",
                    "needs_review",
                    "merged",
                    "durable",
                    "reverted",
                    "reworked",
                    "reopened",
                    "broke_later",
                    "abandoned",
                }
                else 0
            )
            return producer_rank, event_rank, terminal_rank, int(row[13] or 0), str(row[0])

        canonical_rows: dict[tuple[str, str], tuple] = {}
        for row in rows:
            key = (str(row[2]), str(row[5]))
            if key not in canonical_rows or canonical_rank(row) > canonical_rank(
                canonical_rows[key]
            ):
                canonical_rows[key] = row
        phase_order = {
            "trigger": 1,
            "decision": 2,
            "execution": 3,
            "artifact": 4,
            "verification": 5,
            "outcome": 6,
            "durability": 7,
        }
        rows = sorted(
            canonical_rows.values(),
            key=lambda row: (-int(row[13] or 0), str(row[2]), phase_order.get(str(row[5]), 99)),
        )
        context_by_run: dict[str, dict] = {}
        envelopes = []
        for row in rows:
            (
                event_id,
                schema_version,
                run_id,
                stored_attempt_id,
                event_type,
                phase,
                producer,
                status,
                validation_status,
                payload_json,
                content_hash,
                redaction_count,
                created_ts,
                updated_ts,
                target,
                task_type,
                experiment_id,
                routing_metadata,
                agent,
            ) = row
            context = context_by_run.get(run_id)
            if context is None:
                metadata = _routing_metadata_dict(routing_metadata)
                worker = resolved_worker_identity_for_run(run_id, conn=c)
                attempt_count = int(
                    c.execute(
                        "SELECT COUNT(*) FROM execution_attempts "
                        "WHERE run_id=? AND operation_role='worker'",
                        (run_id,),
                    ).fetchone()[0]
                )
                successful_attempt_count = int(
                    c.execute(
                        "SELECT COUNT(*) FROM execution_attempts ea WHERE run_id=? "
                        "AND operation_role='worker' AND " + _successful_attempt_sql("ea"),
                        (run_id,),
                    ).fetchone()[0]
                )
                arm = None
                if _table_exists(c, "evaluations_v2"):
                    arm = c.execute(
                        "SELECT implementer_arm_id,implementer_member_id,implementer_profile_id "
                        "FROM evaluations_v2 WHERE implementer_member_id=? "
                        "ORDER BY ts DESC,evaluator_id LIMIT 1",
                        (run_id,),
                    ).fetchone()
                arm_id = (arm[0] if arm else None) or metadata.get("arm_id")
                member_id = (arm[1] if arm else None) or metadata.get("member_id")
                profile_id = (
                    (worker or {}).get("profile_id")
                    or (arm[2] if arm else None)
                    or metadata.get("profile_id")
                    or metadata.get("selected_profile_id")
                )
                subject = None
                if (
                    experiment_id
                    and _table_exists(c, "research_subject_experiments")
                    and _table_exists(c, "research_subjects")
                ):
                    subject = c.execute(
                        "SELECT s.subject_id,s.subject_family_id,s.canonical_target,s.task_type,"
                        "s.spec_hash,s.base_sha,s.arms_json,s.profiles_json "
                        "FROM research_subject_experiments x "
                        "JOIN research_subjects s ON s.subject_id=x.subject_id WHERE x.exp_id=?",
                        (experiment_id,),
                    ).fetchone()
                canonical_target = (
                    (subject[2] if subject else None) or str(target or "").strip().lower() or None
                )
                canonical_task_type = (subject[3] if subject else None) or task_type
                spec_hash = (
                    (subject[4] if subject else None)
                    or metadata.get("normalized_spec_hash")
                    or metadata.get("spec_hash")
                )
                base_sha = (subject[5] if subject else None) or metadata.get("base_sha")
                family_id = (subject[1] if subject else None) or metadata.get("subject_family_id")
                subject_id = (subject[0] if subject else None) or metadata.get("subject_id")
                if subject:
                    try:
                        subject_arms = json.loads(subject[6] or "[]")
                    except (TypeError, json.JSONDecodeError):
                        subject_arms = []
                    try:
                        subject_profiles = json.loads(subject[7] or "{}")
                    except (TypeError, json.JSONDecodeError):
                        subject_profiles = {}
                else:
                    subject_arms = metadata.get("arms") or metadata.get("arm_set") or []
                    subject_profiles = metadata.get("profiles") or metadata.get("profile_set") or []
                if (
                    not subject_id
                    and canonical_target
                    and canonical_task_type
                    and spec_hash
                    and base_sha
                ):
                    normalized_spec_hash = _normalized_sha256_id(spec_hash)
                    raw_spec_hash = (
                        normalized_spec_hash.split(":", 1)[1]
                        if normalized_spec_hash and ":" in normalized_spec_hash
                        else normalized_spec_hash
                    )
                    if not experiment_id and not subject_arms and arm_id:
                        subject_arms = [arm_id]
                    if not experiment_id and not subject_profiles and profile_id:
                        subject_profiles = [profile_id]
                    # An experiment missing its canonical subject row must carry the
                    # full arm/profile set. Never derive from one individual arm.
                    if (not experiment_id and (subject_arms or subject_profiles)) or (
                        experiment_id and (metadata.get("arms") or metadata.get("profiles"))
                    ):
                        normalized_arms = sorted(
                            {str(item).strip().lower() for item in subject_arms}
                        )
                        subject_arms = normalized_arms
                        profile_value = subject_profiles or {}
                        # One canonical implementation owns subject/family IDs.
                        # Keep this local import to avoid feedback <-> subject-module
                        # import cycles during module initialization.
                        import research_subjects

                        derived_subject = research_subjects.subject_identity_from_hash(
                            canonical_target,
                            canonical_task_type,
                            str(raw_spec_hash or ""),
                            base_sha,
                            normalized_arms,
                            profile_value,
                        )
                        family_id = derived_subject["subject_family_id"]
                        subject_id = derived_subject["subject_id"]
                repository = (
                    canonical_target.rsplit("#", 1)[0]
                    if canonical_target and "#" in canonical_target
                    else canonical_target
                )
                identity_complete = bool(
                    all(
                        (
                            subject_id,
                            family_id,
                            canonical_target,
                            canonical_task_type,
                            spec_hash,
                            base_sha,
                        )
                    )
                )
                provenance_complete = bool(
                    identity_complete
                    and (profile_id or arm_id)
                    and successful_attempt_count == 1
                    and worker
                    and worker.get("resolved_provider")
                    and worker.get("resolved_model")
                )
                context = {
                    "run_id": run_id,
                    "subject_id": subject_id,
                    "family_id": family_id,
                    "canonical_target": canonical_target,
                    "repository": repository,
                    "task_type": canonical_task_type,
                    "normalized_spec_hash": _normalized_sha256_id(spec_hash),
                    "base_sha": base_sha,
                    "experiment_id": experiment_id,
                    "profile_id": profile_id,
                    "arm_id": arm_id,
                    "member_id": member_id,
                    "subject_arms": subject_arms,
                    "subject_profiles": subject_profiles,
                    "attempt_id": (worker or {}).get("attempt_id"),
                    "attempt_resolution": (
                        "resolved"
                        if successful_attempt_count == 1
                        else "ambiguous" if successful_attempt_count > 1 else "unresolved"
                    ),
                    "resolved_provider": (worker or {}).get("resolved_provider"),
                    "resolved_model": (worker or {}).get("resolved_model"),
                    "attempt_count": attempt_count,
                    "successful_attempt_count": successful_attempt_count,
                    "retry_count": max(0, attempt_count - 1),
                    "identity_complete": identity_complete,
                    "provenance_complete": provenance_complete,
                }
                context_by_run[run_id] = context
            try:
                payload = json.loads(payload_json or "{}")
            except json.JSONDecodeError:
                payload = {}
            identity = {
                key: value
                for key, value in context.items()
                if key not in {"identity_complete", "provenance_complete"}
            }
            import research_subjects

            identity["observation_id"] = research_subjects.completion_observation_id(
                context["subject_id"],
                run_id,
                context["attempt_id"] if context["attempt_resolution"] == "resolved" else None,
            )
            envelopes.append(
                {
                    "schema": "orchestrator.completion-event-envelope",
                    "version": COMPLETION_EVENT_SCHEMA_VERSION,
                    "event": {
                        "schema_version": int(schema_version),
                        "event_id": event_id,
                        "run_id": run_id,
                        "attempt_id": context["attempt_id"],
                        "event_type": event_type,
                        "phase": phase,
                        "producer": producer,
                        "status": status,
                        "validation_status": validation_status,
                        "content_hash": content_hash,
                        "redaction_count": int(redaction_count or 0),
                        "created_ts": created_ts,
                        "updated_ts": updated_ts,
                        "payload": payload,
                    },
                    "identity": identity,
                    "identity_complete": context["identity_complete"],
                    "provenance_complete": context["provenance_complete"],
                }
            )
        return envelopes
    finally:
        if close:
            c.close()


@_journaled
def record_cost(run_id, tokens_in=0, tokens_out=0, cost_usd=0.0, latency_s=0.0, source="ledger"):
    from adapters import CURSOR_CLI_COST_SOURCE, CURSOR_CLI_COST_SOURCES

    # closing(): `with conn:` only commits. A sqlite3 connection's statement cache refers back to the
    # connection, so it is freed only by a full GC pass; ledger_reconcile calls this once per run
    # (~12,000 per tick) and hit the launchd tick's 256 open-file limit at the 254th call, failing
    # every tick from 2026-10-24 ("unable to open database file").
    with closing(_conn()) as c, c:
        # Preserve the run's terminal Cursor result when trace import or ledger reconciliation
        # writes later. A priced terminal measurement may replace an unpriced one.
        # An overlapping reconcile may still have a pre-completion latency of zero.
        c.execute(
            "INSERT INTO costs "
            "(run_id,tokens_in,tokens_out,cost_usd,latency_s,source,pulled_ts) VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(run_id) DO UPDATE SET tokens_in=excluded.tokens_in, "
            "tokens_out=excluded.tokens_out, cost_usd=excluded.cost_usd, "
            "latency_s=CASE WHEN costs.source IN (?,?,?) "
            "THEN MAX(COALESCE(costs.latency_s,0),excluded.latency_s) ELSE excluded.latency_s END, "
            "source=excluded.source, pulled_ts=excluded.pulled_ts "
            "WHERE (COALESCE(costs.source,'') NOT IN (?,?,?) OR excluded.source=?) "
            # One traced call never stands for the whole run (#2281).
            "AND NOT (excluded.source='langsmith' "
            f"AND COALESCE(costs.source,'') IN ({','.join('?' for _ in COMPLETE_COST_SOURCES)}))",
            (
                run_id,
                tokens_in,
                tokens_out,
                cost_usd,
                latency_s,
                source,
                int(time.time()),
                *CURSOR_CLI_COST_SOURCES,
                *CURSOR_CLI_COST_SOURCES,
                CURSOR_CLI_COST_SOURCE,
                *sorted(COMPLETE_COST_SOURCES),
            ),
        )


@_journaled
def record_muse_subscription_cost(
    run_id: str,
    *,
    invocation_count: int,
    window_start_ts: int,
    window_end_ts: int,
    observed_start_ts: int,
    observed_end_ts: int,
    wall_seconds: float,
    raw_exit_codes: list[int],
) -> None:
    """Record Muse's observable subscription consumption without inventing provider billing.

    ``window_*`` is an accounting observation bucket based on local wall time, not a claim about
    Meta's undocumented allowance reset.  ``cost_usd=0`` is a non-null subscription-flat imputation;
    callers and learners must use ``measurement_kind``/``source`` to distinguish it from free or
    measured dollar usage.
    """
    if invocation_count < 1:
        raise ValueError("a Muse cost row requires at least one attempted invocation")
    if window_end_ts <= window_start_ts:
        raise ValueError("Muse observation window must have positive duration")
    if observed_end_ts < observed_start_ts:
        raise ValueError("Muse observed bounds must be ordered")
    if len(raw_exit_codes) != invocation_count:
        raise ValueError("Muse raw exits must correspond one-for-one with invocations")
    window_id = (
        f"observation:rolling-5h:{window_start_ts}-{window_end_ts};"
        f"observed:{observed_start_ts}-{observed_end_ts};provider-reset:unknown"
    )
    with _conn() as c:
        run = c.execute("SELECT agent,mode FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if run != ("muse", "offload"):
            raise ValueError("Muse subscription usage requires a corresponding muse offload run")
        existing = c.execute("SELECT source FROM costs WHERE run_id=?", (run_id,)).fetchone()
        # A later native/provider receipt wins over our subscription accounting estimate.  Do not
        # overwrite a measured historical cost row merely to add the execution facts below.
        if existing is None or existing[0] in {"ledger", "imputed:subscription"}:
            c.execute(
                "INSERT OR REPLACE INTO costs "
                "(run_id,tokens_in,tokens_out,cost_usd,latency_s,source,pulled_ts) VALUES (?,?,?,?,?,?,?)",
                (
                    run_id,
                    None,
                    None,
                    0.0,
                    float(max(0.0, wall_seconds)),
                    "imputed:subscription",
                    int(time.time()),
                ),
            )
        c.execute(
            "INSERT INTO muse_subscription_usage "
            "(run_id,measurement_kind,muse_invocation_count,muse_window_id,muse_window_start_ts,"
            "muse_window_end_ts,muse_observed_start_ts,muse_observed_end_ts,muse_wall_seconds,"
            "muse_raw_exit_codes,recorded_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(run_id) DO UPDATE SET measurement_kind=excluded.measurement_kind,"
            "muse_invocation_count=excluded.muse_invocation_count,muse_window_id=excluded.muse_window_id,"
            "muse_window_start_ts=excluded.muse_window_start_ts,muse_window_end_ts=excluded.muse_window_end_ts,"
            "muse_observed_start_ts=excluded.muse_observed_start_ts,muse_observed_end_ts=excluded.muse_observed_end_ts,"
            "muse_wall_seconds=excluded.muse_wall_seconds,muse_raw_exit_codes=excluded.muse_raw_exit_codes,"
            "recorded_ts=excluded.recorded_ts",
            (
                run_id,
                "imputed_subscription",
                invocation_count,
                window_id,
                window_start_ts,
                window_end_ts,
                observed_start_ts,
                observed_end_ts,
                float(max(0.0, wall_seconds)),
                json.dumps(raw_exit_codes, separators=(",", ":")),
                int(time.time()),
            ),
        )


def record_execution_trace(
    run_id,
    trace_id=None,
    trace_url=None,
    provider=None,
    model=None,
    operation=None,
    status=None,
    latency_s=0.0,
    cost_usd=0.0,
    source="langsmith",
    raw_ref=None,
    trace_key=None,
    operation_role=None,
    profile_id=None,
    requested_provider=None,
    requested_model=None,
    selected_model=None,
    reported_model=None,
    resolved_provider=None,
    resolved_model=None,
    fallback_reason=None,
    runner_version=None,
    cli_version=None,
    attempt_ordinal=None,
    tokens_in=0,
    tokens_out=0,
    started_ts=None,
    completed_ts=None,
    *,
    conn: sqlite3.Connection | None = None,
):
    """Retain a trace plus its causally scoped attempt provenance.

    The legacy trace row remains intact for cost/judge analysis. Worker resolution is
    written only to ``execution_attempts`` and only when the role is explicitly or
    unambiguously worker; evaluator/verifier/replay models never mutate ``runs.model``.
    """
    key_parts = [source, run_id, trace_id or operation or raw_ref or "unknown"]
    key = trace_key or ":".join(str(p) for p in key_parts)
    role = derive_operation_role(operation, operation_role)
    try:
        ordinal = int(attempt_ordinal) if attempt_ordinal is not None else None
        if ordinal is not None and ordinal < 1:
            ordinal = None
    except (TypeError, ValueError):
        ordinal = None
    with nullcontext(conn) if conn is not None else _conn() as c:
        if ordinal is None:
            existing_ordinal = c.execute(
                "SELECT attempt_ordinal FROM execution_attempts "
                "WHERE run_id=? AND trace_key=? AND operation_role=? "
                "AND COALESCE(resolved_provider,'')=COALESCE(?, '') "
                "AND COALESCE(resolved_model,'')=COALESCE(?, '') "
                "AND COALESCE(fallback_reason,'')=COALESCE(?, '') "
                "AND COALESCE(status,'')=COALESCE(?, '') "
                "ORDER BY attempt_ordinal LIMIT 1",
                (
                    run_id,
                    key,
                    role,
                    resolved_provider or provider,
                    resolved_model if role == "worker" else resolved_model or model,
                    fallback_reason,
                    status,
                ),
            ).fetchone()
            ordinal = (
                int(existing_ordinal[0])
                if existing_ordinal
                else int(
                    c.execute(
                        "SELECT COALESCE(MAX(attempt_ordinal),0)+1 "
                        "FROM execution_attempts WHERE run_id=? AND trace_key=?",
                        (run_id, key),
                    ).fetchone()[0]
                )
            )
        c.execute(
            "INSERT OR REPLACE INTO execution_traces VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                key,
                run_id,
                trace_id,
                trace_url,
                provider,
                model,
                operation,
                status,
                latency_s,
                cost_usd,
                source,
                raw_ref,
                int(time.time()),
            ),
        )
        attempt_model = resolved_model
        if role != "worker" and not attempt_model:
            attempt_model = model
        attempt_identity = hashlib.sha256(
            "|".join(
                str(value or "")
                for value in (
                    key,
                    ordinal,
                    role,
                    profile_id,
                    requested_provider,
                    requested_model,
                    selected_model,
                    reported_model,
                    resolved_provider,
                    attempt_model,
                    fallback_reason,
                    runner_version,
                    cli_version,
                )
            ).encode()
        ).hexdigest()[:24]
        _record_execution_attempt_in_conn(
            c,
            run_id=run_id,
            attempt_id=f"attempt:{attempt_identity}",
            attempt_ordinal=ordinal,
            operation_role=role,
            profile_id=profile_id,
            requested_provider=requested_provider,
            requested_model=requested_model,
            selected_model=selected_model,
            reported_model=reported_model,
            resolved_provider=resolved_provider or provider,
            resolved_model=attempt_model,
            fallback_reason=fallback_reason,
            runner_version=runner_version,
            cli_version=cli_version,
            status=status,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_s=latency_s,
            cost_usd=cost_usd,
            trace_key=key,
            source=source,
            raw_ref=raw_ref,
            started_ts=started_ts,
            completed_ts=completed_ts,
        )


def _record_execution_attempt_in_conn(
    c: sqlite3.Connection,
    *,
    run_id: str,
    attempt_id: str,
    attempt_ordinal: int = 1,
    operation_role: str,
    profile_id: str | None = None,
    requested_provider: str | None = None,
    requested_model: str | None = None,
    selected_model: str | None = None,
    reported_model: str | None = None,
    resolved_provider: str | None = None,
    resolved_model: str | None = None,
    fallback_reason: str | None = None,
    runner_version: str | None = None,
    cli_version: str | None = None,
    status: str | None = None,
    tokens_in: int | None = 0,
    tokens_out: int | None = 0,
    latency_s: float = 0.0,
    cost_usd: float = 0.0,
    trace_key: str | None = None,
    source: str | None = None,
    raw_ref: str | None = None,
    started_ts: int | None = None,
    completed_ts: int | None = None,
    recorded_ts: int | None = None,
) -> None:
    role = validate_operation_role(operation_role)
    if role == "worker":
        validate_resolved_worker_model(resolved_model)
    try:
        ordinal = max(1, int(attempt_ordinal or 1))
    except (TypeError, ValueError):
        ordinal = 1
    existing = c.execute(
        "SELECT run_id,attempt_ordinal,operation_role,profile_id,trace_key,resolved_model "
        "FROM execution_attempts WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    if existing:
        prior_identity = existing[:5]
        next_identity = (run_id, ordinal, role, profile_id, trace_key)
        for prior, proposed in zip(prior_identity, next_identity):
            if prior is not None and proposed is not None and prior != proposed:
                raise ValueError(f"attempt identity changed for {attempt_id}")
        if existing[5] and resolved_model and existing[5] != resolved_model:
            raise ValueError(f"resolved model changed for {attempt_id}")
    c.execute(
        "INSERT OR REPLACE INTO execution_attempts "
        "(attempt_id,run_id,attempt_ordinal,operation_role,profile_id,"
        "requested_provider,requested_model,selected_model,reported_model,"
        "resolved_provider,resolved_model,fallback_reason,runner_version,cli_version,"
        "status,tokens_in,tokens_out,latency_s,cost_usd,trace_key,"
        "source,raw_ref,started_ts,completed_ts,recorded_ts) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            attempt_id,
            run_id,
            ordinal,
            role,
            profile_id,
            requested_provider,
            requested_model,
            selected_model,
            reported_model,
            resolved_provider,
            resolved_model,
            fallback_reason,
            runner_version,
            cli_version,
            status,
            # None is unmeasured. Coercing it to 0 would train a missing trial cost as free.
            None if tokens_in is None else int(tokens_in),
            None if tokens_out is None else int(tokens_out),
            float(latency_s or 0.0),
            float(cost_usd or 0.0),
            trace_key,
            source,
            raw_ref,
            started_ts,
            completed_ts,
            recorded_ts or int(time.time()),
        ),
    )
    attempt_payload = {
        "retry_sequence": [
            {
                "attempt_ordinal": ordinal,
                "operation_role": role,
                "profile_id": profile_id,
                "requested_provider": requested_provider,
                "requested_model": requested_model,
                "selected_model": selected_model,
                "reported_model": reported_model,
                "resolved_provider": resolved_provider,
                "resolved_model": resolved_model,
                "fallback_reason_id": (
                    _completion_hash(fallback_reason) if fallback_reason else None
                ),
                "runner_version": runner_version,
                "cli_version": cli_version,
                "status": status,
            }
        ],
        "result": {
            "operation_role": role,
            "status": status,
            "trace_key_hash": _completion_hash(trace_key) if trace_key else None,
        },
    }
    _record_completion_event_in_conn(
        c,
        run_id,
        event_type="attempt",
        phase="execution",
        producer=source or "feedback.execution_attempt",
        attempt_id=attempt_id,
        status=status,
        payload=attempt_payload,
        timestamp=recorded_ts,
    )
    if str(status or "").strip().lower() in SUCCESSFUL_ATTEMPT_STATUSES or completed_ts:
        _record_completion_event_in_conn(
            c,
            run_id,
            event_type="completion",
            phase="execution",
            producer=source or "feedback.execution_attempt",
            attempt_id=attempt_id,
            status=status or "complete",
            payload=attempt_payload,
            timestamp=completed_ts or recorded_ts,
        )


@_journaled
def record_execution_attempt(
    run_id: str,
    *,
    attempt_id: str | None = None,
    attempt_ordinal: int = 1,
    operation_role: str,
    profile_id: str | None = None,
    requested_provider: str | None = None,
    requested_model: str | None = None,
    selected_model: str | None = None,
    reported_model: str | None = None,
    resolved_provider: str | None = None,
    resolved_model: str | None = None,
    fallback_reason: str | None = None,
    runner_version: str | None = None,
    cli_version: str | None = None,
    status: str | None = None,
    tokens_in: int | None = 0,
    tokens_out: int | None = 0,
    latency_s: float = 0.0,
    cost_usd: float = 0.0,
    trace_key: str | None = None,
    source: str = "orchestrator",
    raw_ref: str | None = None,
    started_ts: int | None = None,
    completed_ts: int | None = None,
    conn: sqlite3.Connection | None = None,
    lock_deadline: float | None = None,
) -> str:
    """Record a non-trace or trace-linked execution attempt additively."""
    role = validate_operation_role(operation_role)
    key = (
        attempt_id
        or hashlib.sha256(
            "|".join(
                str(value or "")
                for value in (run_id, attempt_ordinal, role, trace_key, source, raw_ref)
            ).encode()
        ).hexdigest()[:24]
    )
    key = key if str(key).startswith("attempt:") else f"attempt:{key}"
    if conn is not None:
        _record_execution_attempt_in_conn(
            conn,
            run_id=run_id,
            attempt_id=key,
            attempt_ordinal=attempt_ordinal,
            operation_role=role,
            profile_id=profile_id,
            requested_provider=requested_provider,
            requested_model=requested_model,
            selected_model=selected_model,
            reported_model=reported_model,
            resolved_provider=resolved_provider,
            resolved_model=resolved_model,
            fallback_reason=fallback_reason,
            runner_version=runner_version,
            cli_version=cli_version,
            status=status,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_s=latency_s,
            cost_usd=cost_usd,
            trace_key=trace_key,
            source=source,
            raw_ref=raw_ref,
            started_ts=started_ts,
            completed_ts=completed_ts,
        )
        return key
    with _conn() if lock_deadline is None else _conn(deadline=lock_deadline) as c:
        if lock_deadline is not None:
            c.execute("BEGIN IMMEDIATE")
        _record_execution_attempt_in_conn(
            c,
            run_id=run_id,
            attempt_id=key,
            attempt_ordinal=attempt_ordinal,
            operation_role=role,
            profile_id=profile_id,
            requested_provider=requested_provider,
            requested_model=requested_model,
            selected_model=selected_model,
            reported_model=reported_model,
            resolved_provider=resolved_provider,
            resolved_model=resolved_model,
            fallback_reason=fallback_reason,
            runner_version=runner_version,
            cli_version=cli_version,
            status=status,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            latency_s=latency_s,
            cost_usd=cost_usd,
            trace_key=trace_key,
            source=source,
            raw_ref=raw_ref,
            started_ts=started_ts,
            completed_ts=completed_ts,
        )
    return key


def complete_profile_attempt(
    run_id: str,
    *,
    selected_profile_id: str,
    resolved_provider: str,
    resolved_model: str,
    status: str = "complete",
    completed_ts: int | None = None,
    lock_timeout_s: float = 5.0,
) -> str:
    """Complete the pre-dispatch profile attempt with observed resolved identity.

    The caller must supply an actually reported resolved model.  Requested model
    is never copied into resolved identity, and the existing attempt row is
    updated rather than creating a parallel identity.
    """
    if not str(resolved_model or "").strip():
        raise ValueError("profile completion requires actually reported resolved_model")
    # A SEPARATE BINDING, not a reassignment: `validate_resolved_worker_model` returns None for a
    # rejected adapter tag, and the write below must still see that None. Reassigning `resolved_model`
    # (typed `str`) widened it, and coercing the None away — the first fix attempted here — turned a
    # deliberate refusal into an empty string, which broke three provenance tests.
    validated_model: str | None = validate_resolved_worker_model(resolved_model)
    attempt_id = f"attempt:profile:{run_id}"
    with _conn() if lock_timeout_s == 5.0 else _conn(timeout=lock_timeout_s) as c:
        row = c.execute(
            "SELECT profile_id FROM execution_attempts WHERE attempt_id=? AND run_id=? "
            "AND operation_role='worker'",
            (attempt_id, run_id),
        ).fetchone()
        if not row:
            raise ValueError(f"missing selected profile attempt for {run_id}")
        if row[0] != selected_profile_id:
            raise ValueError(f"selected profile changed for {run_id}")
        c.execute(
            # CLEAR THE FALLBACK REASON. An attempt that resolves did not fall back, but this UPDATE
            # left the earlier `resolved_model_not_reported_*` string in place -- so
            # `resolved_model_coverage` reported codex-5.6-terra-high at coverage 1.00 AND
            # fallback_rate 1.00 simultaneously, because the fallback SUM counts
            # `fallback_reason IS NOT NULL`. A fully-resolved profile reading as 100% fallback is a
            # metric that contradicts itself, and it appeared the moment a late sweep started
            # resolving attempts that had already been closed unresolved.
            "UPDATE execution_attempts SET resolved_provider=?,resolved_model=?,status=?,"
            "completed_ts=?,fallback_reason=NULL "
            "WHERE attempt_id=?",
            (
                resolved_provider,
                validated_model,
                status,
                int(completed_ts or time.time()),
                attempt_id,
            ),
        )
    return attempt_id


@_journaled
def complete_profile_attempt_unresolved(
    run_id: str,
    *,
    selected_profile_id: str,
    fallback_reason: str = "resolved_model_not_reported",
    status: str = "unresolved",
    completed_ts: int | None = None,
    lock_timeout_s: float = 5.0,
) -> str:
    """Close a selected profile attempt without inventing resolved identity.

    Some CLIs do not report the provider-resolved model in their bounded session
    output.  Such an attempt is still terminal telemetry: retain the requested
    profile, record an explicit fallback/unresolved reason, and leave both
    resolved identity columns NULL.  A later provider trace may enrich the row,
    but requested identity is never copied into resolved identity.
    """
    reason = str(fallback_reason or "").strip()
    if not reason:
        raise ValueError("unresolved profile completion requires fallback_reason")
    attempt_id = f"attempt:profile:{run_id}"
    with _conn() if lock_timeout_s == 5.0 else _conn(timeout=lock_timeout_s) as c:
        row = c.execute(
            "SELECT profile_id,resolved_model FROM execution_attempts "
            "WHERE attempt_id=? AND run_id=? AND operation_role='worker'",
            (attempt_id, run_id),
        ).fetchone()
        if not row:
            raise ValueError(f"missing selected profile attempt for {run_id}")
        if row[0] != selected_profile_id:
            raise ValueError(f"selected profile changed for {run_id}")
        if row[1]:
            return attempt_id
        c.execute(
            "UPDATE execution_attempts SET resolved_provider=NULL,resolved_model=NULL,"
            "fallback_reason=?,status=?,completed_ts=? WHERE attempt_id=?",
            (reason, status, int(completed_ts or time.time()), attempt_id),
        )
    return attempt_id


def migrate_legacy_execution_attempts(
    *, apply: bool = False, conn: sqlite3.Connection | None = None
) -> dict:
    """Classify legacy traces conservatively without rewriting trace or run rows.

    Known evaluator/verifier/replay operations become non-worker attempts. Ambiguous
    operations are retained as ``unknown`` attempts, so they remain reportable but can
    never resolve worker identity. Re-running the migration is idempotent by trace key.
    """
    c = conn or _conn()
    close = conn is None
    before_traces = c.execute("SELECT COUNT(*) FROM execution_traces").fetchone()[0]
    before_runs = c.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    rows = c.execute(
        "SELECT et.trace_key,et.run_id,et.provider,et.model,et.operation,et.status,"
        "et.latency_s,et.cost_usd,et.source,et.raw_ref,et.pulled_ts,r.model,r.agent "
        "FROM execution_traces et LEFT JOIN runs r ON r.run_id=et.run_id "
        "WHERE NOT EXISTS (SELECT 1 FROM execution_attempts ea "
        "WHERE ea.trace_key=et.trace_key) ORDER BY et.trace_key"
    ).fetchall()
    by_role = {role: 0 for role in sorted(VALID_OPERATION_ROLES)}
    by_operation: dict[str, int] = {}
    collision_runs: set[str] = set()
    collision_runs_by_agent: dict[str, set[str]] = {}
    worker_like_left_unresolved = 0
    for (
        trace_key,
        run_id,
        provider,
        model,
        operation,
        status,
        latency_s,
        cost_usd,
        source,
        raw_ref,
        pulled_ts,
        legacy_run_model,
        run_agent,
    ) in rows:
        derived_role = derive_operation_role(operation)
        # Legacy rows did not carry a producer-validated operation_role. Even a
        # worker-like operation name is insufficient causal proof after the fact.
        if derived_role == "worker":
            role = "unknown"
            worker_like_left_unresolved += 1
        else:
            role = derived_role
        by_role[role] += 1
        operation_key = str(operation or "unknown")
        by_operation[operation_key] = by_operation.get(operation_key, 0) + 1
        if role in {"evaluator", "verifier", "replay"} and model and legacy_run_model == model:
            collision_runs.add(str(run_id))
            agent_key = str(run_agent or "unknown")
            collision_runs_by_agent.setdefault(agent_key, set()).add(str(run_id))
        if apply:
            _record_execution_attempt_in_conn(
                c,
                run_id=run_id,
                attempt_id=f"attempt:{trace_key}:1",
                attempt_ordinal=1,
                operation_role=role,
                resolved_provider=provider,
                resolved_model=model,
                status=status,
                latency_s=latency_s,
                cost_usd=cost_usd,
                trace_key=trace_key,
                source=source,
                raw_ref=raw_ref,
                completed_ts=pulled_ts,
                recorded_ts=pulled_ts,
            )
    if apply:
        c.commit()
    after_traces = c.execute("SELECT COUNT(*) FROM execution_traces").fetchone()[0]
    after_runs = c.execute("SELECT COUNT(*) FROM runs").fetchone()[0]
    attempts_after = c.execute("SELECT COUNT(*) FROM execution_attempts").fetchone()[0]
    if close:
        c.close()
    return {
        "applied": bool(apply),
        "legacy_trace_rows_examined": len(rows),
        "classified_non_worker": sum(
            by_role[role]
            for role in ("evaluator", "verifier", "synthesizer", "role_backend", "replay")
        ),
        "ambiguous_worker_identity_unresolved": by_role["unknown"],
        "worker_like_operations_left_unresolved": worker_like_left_unresolved,
        "by_operation_role": {key: value for key, value in by_role.items() if value},
        "by_operation": dict(sorted(by_operation.items())),
        "legacy_worker_nonworker_model_collision_runs": len(collision_runs),
        "legacy_worker_nonworker_model_collision_run_ids": sorted(collision_runs)[:50],
        "legacy_worker_nonworker_model_collision_runs_by_agent": {
            agent: len(run_ids) for agent, run_ids in sorted(collision_runs_by_agent.items())
        },
        "trace_rows_before": before_traces,
        "trace_rows_after": after_traces,
        "run_rows_before": before_runs,
        "run_rows_after": after_runs,
        "attempt_rows_after": attempts_after,
        "legacy_rows_preserved": before_traces == after_traces and before_runs == after_runs,
    }


def worker_model_provenance_summary(window_days: int = 90) -> dict:
    """Coverage/collision summary for operator reports and dashboard health."""
    since = int(time.time()) - int(window_days) * 86400
    success_sql = _successful_attempt_sql("ea")
    with _conn() as c:
        runs_total = c.execute("SELECT COUNT(*) FROM runs WHERE ts>=?", (since,)).fetchone()[0]
        worker_eligible_sql = (
            "r.ts>=? AND COALESCE(r.role_name,'') IN ('','worker') "
            "AND LOWER(COALESCE(r.task_type,'')) NOT LIKE 'role:%' "
            "AND LOWER(COALESCE(r.task_type,'')) NOT LIKE 'evaluate%' "
            "AND LOWER(COALESCE(r.task_type,'')) NOT LIKE 'verify%' "
            "AND LOWER(COALESCE(r.task_type,'')) NOT LIKE 'replay%' "
            "AND LOWER(COALESCE(r.task_type,'')) NOT LIKE 'synthes%'"
        )
        eligible_worker_runs = c.execute(
            f"SELECT COUNT(*) FROM runs r WHERE {worker_eligible_sql}", (since,)
        ).fetchone()[0]
        worker_attempts = c.execute(
            "SELECT COUNT(*) FROM execution_attempts ea JOIN runs r ON r.run_id=ea.run_id "
            f"WHERE {worker_eligible_sql} AND ea.operation_role='worker'",
            (since,),
        ).fetchone()[0]
        requested_runs = c.execute(
            "SELECT COUNT(DISTINCT r.run_id) FROM runs r JOIN execution_attempts ea "
            f"ON ea.run_id=r.run_id WHERE {worker_eligible_sql} "
            "AND ea.operation_role='worker' "
            "AND (ea.profile_id IS NOT NULL OR ea.requested_provider IS NOT NULL "
            "OR ea.requested_model IS NOT NULL)",
            (since,),
        ).fetchone()[0]
        resolved_runs = c.execute(
            "SELECT COUNT(DISTINCT r.run_id) FROM runs r JOIN execution_attempts ea "
            f"ON ea.run_id=r.run_id WHERE {worker_eligible_sql} "
            "AND ea.operation_role='worker' "
            f"AND {success_sql} AND ea.resolved_model IS NOT NULL",
            (since,),
        ).fetchone()[0]
        role_rows = c.execute(
            "SELECT ea.operation_role,COUNT(*) FROM execution_attempts ea "
            "JOIN runs r ON r.run_id=ea.run_id WHERE r.ts>=? "
            "GROUP BY ea.operation_role ORDER BY ea.operation_role",
            (since,),
        ).fetchall()
        role_overlap = c.execute(
            "SELECT COUNT(*) FROM (SELECT r.run_id FROM runs r "
            "JOIN execution_attempts w ON w.run_id=r.run_id AND w.operation_role='worker' "
            "JOIN execution_attempts e ON e.run_id=r.run_id AND e.operation_role='evaluator' "
            "WHERE r.ts>=? GROUP BY r.run_id)",
            (since,),
        ).fetchone()[0]
        resolved_model_collision = c.execute(
            "SELECT COUNT(*) FROM (SELECT r.run_id FROM runs r "
            "JOIN execution_attempts w ON w.run_id=r.run_id AND w.operation_role='worker' "
            "JOIN execution_attempts e ON e.run_id=r.run_id AND e.operation_role='evaluator' "
            "WHERE r.ts>=? AND w.resolved_model IS NOT NULL "
            "AND w.resolved_model=e.resolved_model GROUP BY r.run_id)",
            (since,),
        ).fetchone()[0]
        legacy_collision = c.execute(
            "SELECT COUNT(*) FROM (SELECT r.run_id FROM runs r "
            "JOIN execution_attempts e ON e.run_id=r.run_id "
            "AND e.operation_role IN ('evaluator','verifier','replay') "
            "WHERE r.ts>=? AND r.model IS NOT NULL AND r.model=e.resolved_model "
            "AND NOT EXISTS (SELECT 1 FROM execution_attempts w WHERE w.run_id=r.run_id "
            "AND w.operation_role='worker' AND w.resolved_model IS NOT NULL AND "
            f"{_successful_attempt_sql('w')}) GROUP BY r.run_id)",
            (since,),
        ).fetchone()[0]
    migration_preview = migrate_legacy_execution_attempts(apply=False)
    unknown_runs = max(0, eligible_worker_runs - resolved_runs)
    denominator = max(1, eligible_worker_runs)
    legacy_collision = max(
        legacy_collision,
        int(migration_preview.get("legacy_worker_nonworker_model_collision_runs") or 0),
    )
    return {
        "window_days": window_days,
        "runs_total": runs_total,
        "eligible_worker_runs": eligible_worker_runs,
        "excluded_nonworker_runs": max(0, runs_total - eligible_worker_runs),
        "worker_attempts": worker_attempts,
        "requested_worker_runs": requested_runs,
        "resolved_worker_runs": resolved_runs,
        "unknown_worker_runs": unknown_runs,
        "requested_worker_coverage": requested_runs / denominator if eligible_worker_runs else None,
        "resolved_worker_coverage": resolved_runs / denominator if eligible_worker_runs else None,
        "unknown_worker_coverage": unknown_runs / denominator if eligible_worker_runs else None,
        "attempts_by_operation_role": dict(role_rows),
        "worker_evaluator_role_overlap_runs": role_overlap,
        "worker_evaluator_resolved_model_collision_runs": resolved_model_collision,
        "legacy_worker_nonworker_model_collision_runs": legacy_collision,
        "unmigrated_legacy_trace_rows": int(
            migration_preview.get("legacy_trace_rows_examined") or 0
        ),
        "legacy_migration_complete": not bool(migration_preview.get("legacy_trace_rows_examined")),
    }


def record_evaluation(experiment_id, implementer, evaluator, score, rank=None, verdict=None):
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO evaluations VALUES (?,?,?,?,?,?,?)",
            (
                experiment_id,
                implementer,
                evaluator,
                score,
                rank,
                json.dumps(verdict) if verdict else None,
                int(time.time()),
            ),
        )


def record_evaluation_v2(
    *,
    experiment_id,
    implementer_arm_id,
    implementer_member_id,
    implementation_agent,
    evaluator_id,
    evaluator_agent,
    score,
    rank=None,
    verdict=None,
    implementer_profile_id=None,
    evaluator_arm_id=None,
    evaluator_profile_id=None,
):
    """Record one causally identified evaluation alongside the legacy projection."""
    if not all(
        str(value or "").strip()
        for value in (
            experiment_id,
            implementer_arm_id,
            implementer_member_id,
            implementation_agent,
            evaluator_id,
            evaluator_agent,
        )
    ):
        raise ValueError("evaluations_v2 requires exact experiment/member/evaluator identity")
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO evaluations_v2 "
            "(experiment_id, implementer_arm_id, implementer_member_id, "
            "implementer_profile_id, implementation_agent, evaluator_id, "
            "evaluator_arm_id, evaluator_profile_id, evaluator_agent, "
            "score, rank, verdict, ts) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                experiment_id,
                implementer_arm_id,
                implementer_member_id,
                implementer_profile_id,
                implementation_agent,
                evaluator_id,
                evaluator_arm_id,
                evaluator_profile_id,
                evaluator_agent,
                score,
                rank,
                json.dumps(verdict) if verdict else None,
                int(time.time()),
            ),
        )


def record_human_calibration(ref, human_verdict, note=None):
    with _conn() as c:
        c.execute(
            "INSERT INTO human_calibration VALUES (?,?,?,?)",
            (int(time.time()), ref, human_verdict, note),
        )


def _is_success(durability: str, adjudicated: str | None, verifier: str | None = None) -> bool:
    """Goal-success = a PASS verdict that DURABLY held (the un-gameable part). A merge that
    reverts/reworks/reopens later is a failure the verdict missed. A verifier failure such
    as FAIL_HOLLOW is also a failure even if the PR later merged."""
    if (verifier or "").upper() in VERIFIER_FAILURES:
        return False
    if durability in ("reverted", "reworked", "reopened", "broke_later", "abandoned"):
        return False
    if durability == "durable":
        return True
    # still 'pending' durability: provisionally credit a PASS, but it's not yet confirmed
    return (adjudicated or "").upper() == "PASS"


def relearn(task_type_priors: dict, window_days: int = RELEARN_WINDOW_DAYS) -> int:
    """Re-estimate per-(task_type, agent) weights from retained outcomes+costs and write a NEW
    versioned route_weights row set. Beta-Binomial: posterior_success = (k*prior + successes)/(k+n);
    score = posterior_success / effective_cost_per_success. Low n -> prior dominates.
    `task_type_priors` = {task_type: {agent: prior_success_in_[0,1]}}. Returns the new version.

    Cost imputation (2026-07-03 audit F1): cost telemetry is sparse (killed ledger completions,
    starved remote artifact chain), and the old `score = post/cps if cps else post` treated a
    MISSING cost as FREE — the only measured cell (implement/codex) scored lowest in its row while
    unmeasured peers kept their raw posteriors. Absence of data must not beat presence of data:
    a cell with no measured cost is imputed from (a) the agent's own measured cps across task
    types, else (b) the global median measured cell cps. Only when NOTHING is measured anywhere
    does score fall back to the raw posterior (a row-constant divisor cannot change ranking).
    The stored cost_per_success column stays the MEASURED value (never fabricated); the rationale
    records cps_src so every weight stays auditable.
    """
    now = int(time.time())
    since = now - window_days * 86400
    with _conn() as c:
        ver = (c.execute("SELECT COALESCE(MAX(version),0) FROM route_weights").fetchone()[0]) + 1
        # Pass 1: per-cell outcome + measured-cost stats. Measured = cost_usd > 0 only — the $0
        # ledger rows are the killed-completion class (audit F2), not evidence of free work — AND
        # the agent's telemetry must be plausible (PLAUSIBLE_TOKENS_PER_RUN), or every one of its
        # cells is unmeasured: absence of data must not beat presence of data, and neither must
        # near-empty data.
        # Judged on costed runs that REPORT tokens: a ledger cost with no token telemetry at all says
        # nothing about plausibility either way and stays measured, exactly as before this rule.
        telemetry = _cost_telemetry(
            c, {a for priors in task_type_priors.values() for a in priors}, since
        )
        cells: dict[tuple[str, str], dict] = {}
        excluded_classes = sorted(LEARNING_EXCLUDED_FAILURE_CLASSES)
        excluded_marks = ",".join("?" for _ in excluded_classes)
        for task_type, priors in task_type_priors.items():
            for agent, prior in priors.items():
                rows = c.execute(
                    "SELECT o.durability, o.adjudicated_verdict, o.verifier_verdict, co.cost_usd, co.source "
                    "FROM runs r JOIN outcomes o ON r.run_id=o.run_id LEFT JOIN costs co ON r.run_id=co.run_id "
                    "WHERE r.task_type=? AND r.agent=? AND r.ts>=? "
                    f"AND {_learning_assignment_sql()} "
                    "AND COALESCE(o.durability_checked_ts, r.ts)>=? "  # broke-later detection floor (#293)
                    # item 9 and 2026-10-04: an excluded class says nothing about the agent
                    f"AND COALESCE(o.failure_class,'') NOT IN ({excluded_marks})",
                    (
                        task_type,
                        agent,
                        model_epoch_floor(agent, since),
                        DURABILITY_DETECTION_SINCE,
                        *excluded_classes,
                    ),
                ).fetchall()
                n = len(rows)
                succ = sum(1 for d, a, v, _cu, _src in rows if _is_success(d, a, v))
                # ONE cost scale: only complete-source rows are measured (COMPLETE_COST_SOURCES);
                # a partial trace or a ledger estimate is a wrong number, so it never enters.
                measured = [
                    cu
                    for d, a, v, cu, src in rows
                    if _is_success(d, a, v) and cu and cu > 0 and src in COMPLETE_COST_SOURCES
                ]
                if not telemetry[agent]["valid"]:
                    measured = []  # the cell is UNMEASURED; imputation below decides its cps
                cells[(task_type, agent)] = {
                    "prior": prior,
                    "n": n,
                    "succ": succ,
                    "m_cost": sum(measured),
                    "m_succ": len(measured),
                    "telemetry": telemetry[agent]["reason"],
                    "cost_cov": _cost_coverage_note(telemetry.get(agent)),
                }
        # Imputation pools: the agent's own measured cps (mean over its measured cells), then the
        # global median of measured cell cps.
        agent_cps: dict[str, list[float]] = {}
        cell_cps: list[float] = []
        for (_task_type, agent), s in cells.items():
            if s["m_succ"]:
                cps_cell = s["m_cost"] / s["m_succ"]
                agent_cps.setdefault(agent, []).append(cps_cell)
                cell_cps.append(cps_cell)
        agent_global = {a: sum(v) / len(v) for a, v in agent_cps.items()}
        global_median = sorted(cell_cps)[len(cell_cps) // 2] if cell_cps else None
        # Pass 2: score with the effective cps and write the version.
        for (task_type, agent), s in cells.items():
            post = (PRIOR_STRENGTH * s["prior"] + s["succ"]) / (PRIOR_STRENGTH + s["n"])
            cps = (s["m_cost"] / s["m_succ"]) if s["m_succ"] else None
            if cps is not None:
                cps_eff, cps_src = cps, "measured"
            elif agent in agent_global:
                cps_eff, cps_src = agent_global[agent], "agent_global"
            elif global_median is not None:
                cps_eff, cps_src = global_median, "global_median"
            else:
                cps_eff, cps_src = None, "none"
            score = (
                (post / max(cps_eff, CPS_FLOOR)) if cps_eff else post
            )  # capacity-per-verified-success; imputed when unmeasured, raw post only if NOTHING measured
            c.execute(
                "INSERT OR REPLACE INTO route_weights VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ver,
                    now,
                    task_type,
                    agent,
                    s["prior"],
                    post,
                    s["n"],
                    (s["succ"] / s["n"]) if s["n"] else None,
                    cps,
                    score,
                    f"k={PRIOR_STRENGTH} n={s['n']} succ={s['succ']} cps_src={cps_src} "
                    f"cost_scale={COST_SCALE} {s['cost_cov']}"
                    + (f" telemetry={s['telemetry']}" if s.get("telemetry") else ""),
                    since,
                    now,
                ),
            )
        return ver


def current_weights(task_type: str, version: int | None = None) -> list[dict]:
    """Learned routing order for a task_type (descending score). The router consults this;
    the hand-set ROUTE_TABLE remains the prior/floor. Empty until relearn() has run."""
    with _conn() as c:
        if version is None:
            version = c.execute("SELECT COALESCE(MAX(version),0) FROM route_weights").fetchone()[0]
        rows = c.execute(
            "SELECT agent, posterior, score, n_obs FROM route_weights "
            "WHERE version=? AND task_type=? ORDER BY score DESC",
            (version, task_type),
        ).fetchall()
        return [{"agent": a, "posterior": p, "score": s, "n_obs": n} for a, p, s, n in rows]


def runs_needing_outcome(mode: str | None = None) -> list:
    """Runs with no recorded outcome yet, OR whose durability is still 'pending' — the work list for the
    outcome/durability sweep (gate #3). Filter by mode (e.g. 'remote' for keepalive-delegated runs).
    """
    with _conn() as c:
        q = (
            "SELECT r.run_id, r.target FROM runs r LEFT JOIN outcomes o ON r.run_id=o.run_id "
            "WHERE (o.run_id IS NULL OR o.durability='pending')"
        )
        params = []
        if mode:
            q += " AND r.mode=?"
            params.append(mode)
        return [{"run_id": rid, "target": t} for rid, t in c.execute(q, params).fetchall()]


def latest_run_id_for_target(target: str, mode: str | None = None) -> str | None:
    """Return the most recent run_id recorded for a target, optionally scoped by mode."""
    with _conn() as c:
        q = "SELECT run_id FROM runs WHERE target=?"
        params: list = [target]
        if mode:
            q += " AND mode=?"
            params.append(mode)
        q += " ORDER BY ts DESC LIMIT 1"
        row = c.execute(q, params).fetchone()
    return row[0] if row else None


def runs_for_target(target: str, mode: str | None = None) -> list[dict]:
    """Every run recorded for a target, newest first (the later-recorded row wins a tie), with the
    `source` that decides how its PR may be credited (`outcomes.needs_delegation_guard`) and
    whether an outcome row already exists for it (`has_outcome`)."""
    with _conn() as c:
        q = (
            "SELECT r.run_id, r.source, r.ts, o.run_id IS NOT NULL FROM runs r "
            "LEFT JOIN outcomes o ON o.run_id=r.run_id WHERE r.target=?"
        )
        params: list = [target]
        if mode:
            q += " AND r.mode=?"
            params.append(mode)
        rows = c.execute(q + " ORDER BY r.ts DESC, r.rowid DESC", params).fetchall()
    return [
        {"run_id": run_id, "source": source, "ts": ts, "has_outcome": bool(has_outcome)}
        for run_id, source, ts, has_outcome in rows
    ]


def snapshot_json(path=None) -> dict:
    """Dump the live store to a human-readable JSON snapshot for the Code/Orchestrator project. The live
    SQLite stays on local disk (Dropbox-safe); THIS is the reviewable, version-controllable copy of the
    growing dataset. Defaults to <project>/data/feedback-snapshot.json."""
    path = Path(path or ORCH / "data" / "feedback-snapshot.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    tables = [
        "runs",
        "outcomes",
        "costs",
        "execution_traces",
        "execution_attempts",
        "completion_events",
        "influence_edges",
        "route_weights",
        "execution_profiles",
        "capacity_pools",
        "execution_profile_pools",
        "routing_decisions_v2",
        "route_weights_v2",
        "evaluations",
        "evaluations_v2",
        "human_calibration",
        "evidence_gaps",
        "evidence_types",
    ]
    dump = {}
    with _conn() as c:
        c.row_factory = sqlite3.Row
        for t in tables:
            dump[t] = [dict(r) for r in c.execute(f"SELECT * FROM {t}").fetchall()]
    path.write_text(json.dumps(dump, indent=2, default=str))
    return {"path": str(path), "rows": {t: len(v) for t, v in dump.items()}}


@_journaled
def record_profile_decision(envelope: dict, *, lock_deadline: float | None = None) -> str:
    """Persist one replayable profile-selection envelope in the additive v2 plane."""
    import execution_profiles

    with _conn() if lock_deadline is None else _conn(deadline=lock_deadline) as c:
        execution_profiles.record_decision(c, envelope)
    return str(envelope["decision_id"])


def record_lane_round(
    agent: str,
    lane: str,
    receiver_reason: str | None,
    exit_status: int,
    error_class: str,
    ts: int,
    relay_decision_id: str | None = None,
) -> str:
    """Record observed relay facts in the v2 decision plane, without a fake profile."""
    if agent not in {"codex", "claude", "cursor", "muse"} or not lane or not error_class:
        raise ValueError("agent, lane and error_class must describe a lane round")
    facts = [agent, lane, receiver_reason, int(exit_status), error_class, int(ts)]
    if relay_decision_id is not None:
        if (
            not relay_decision_id
            or len(relay_decision_id) > RELAY_DECISION_ID_MAX_CHARS
            or any(char.isspace() for char in relay_decision_id)
        ):
            raise ValueError(
                "relay_decision_id must be a nonempty token of at most "
                f"{RELAY_DECISION_ID_MAX_CHARS} characters"
            )
        facts.append(relay_decision_id)
    decision_id = (
        "lane-round:"
        + hashlib.sha256(json.dumps(facts, separators=(",", ":")).encode("utf-8")).hexdigest()[:24]
    )
    with _conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO routing_decisions_v2 "
            "(decision_id,ts,record_kind,agent,lane,receiver_reason,exit_status,error_class,"
            "causal_context_json) VALUES (?,?, 'lane_round',?,?,?,?,?,?)",
            (
                decision_id,
                int(ts),
                agent,
                lane,
                receiver_reason,
                int(exit_status),
                error_class,
                json.dumps({"relay_decision_id": relay_decision_id}) if relay_decision_id else None,
            ),
        )
    return decision_id


# Relay consumption grades on the existing capacity row — no second relay-pacing capability (#812).
RELAY_PACING_CAPABILITY = "windowed-capacity-policy"
RELAY_PACING_VERSION = "relay-pacing-v1"
RELAY_PACING_BACKLOG_CUTOFF = int(datetime(2026, 10, 20, 11, 58, tzinfo=timezone.utc).timestamp())
RELAY_PACING_UNJOINED_REASON = "no round recorded (pre-2026-10-20T11:58Z relay subshell bug)"
# Explicit-join run_ids are ``{prefix}{token}``. `_safe_identifier` allows at most 192
# characters, so the token budget is the remainder after the prefix (payload strings
# still clear MAX_COMPLETION_STRING_CHARS=256).
RELAY_PACING_ID_RUN_PREFIX = "relay-pacing:id:"
RELAY_DECISION_ID_MAX_CHARS = 192 - len(RELAY_PACING_ID_RUN_PREFIX)


def read_relay_pacing_decisions(log: Path, *, end: int) -> dict[str, tuple[int, dict[str, Any]]]:
    """Read validated, deduplicated log decisions without writing Brain state."""
    log_exists = log.exists()
    decisions: dict[str, tuple[int, dict[str, Any]]] = {}
    for line in log.read_text(encoding="utf-8").splitlines() if log_exists else []:
        try:
            raw_stamp, *parts = line.split()
            facts: dict[str, Any] = dict(part.split("=", 1) for part in parts)
            ts = int(
                datetime.strptime(raw_stamp, "%Y-%m-%dT%H:%M:%SZ")
                .replace(tzinfo=timezone.utc)
                .timestamp()
            )
            required = {"source", "lane", "candidates", "chosen", "weights", "states", "fallback"}
            if not required <= facts.keys() or ts > end:
                continue
            agents = {"codex", "claude", "claude_code", "cursor", "muse"}
            candidates = facts["candidates"].split(",")
            if (
                facts["source"] not in agents
                or facts["chosen"] not in candidates
                or not set(candidates) <= agents
                or facts["lane"] not in {"opener", "closer"}
                or facts["fallback"] not in {"yes", "no"}
            ):
                continue
            decision_id = "relay-pacing:" + hashlib.sha256(line.strip().encode()).hexdigest()[:24]
            relay_id = facts.get("decision_id")
            if relay_id is not None:
                # Match record_lane_round: reject empty, oversized, or whitespace tokens.
                if (
                    not relay_id
                    or len(relay_id) > RELAY_DECISION_ID_MAX_CHARS
                    or any(char.isspace() for char in relay_id)
                ):
                    continue
                decision_id = RELAY_PACING_ID_RUN_PREFIX + relay_id
            facts = {key: facts[key] for key in required}
            if relay_id is not None:
                facts["decision_id"] = relay_id
            facts["candidates"] = candidates
            facts["fallback"] = facts["fallback"] == "yes"
            decisions[decision_id] = (ts, facts)
        except (ValueError, OverflowError):
            continue  # incomplete trailing lines and unrelated log prose are not evidence
    return decisions


def ingest_relay_pacing(log: Path, *, now: int | None = None) -> dict:
    """Join explicit relay IDs first, with serial adjacency only for legacy records.

    A legacy join requires exactly one decision between consecutive exits for that lane,
    matching the chosen agent.
    Same-second exits, multiple decisions (including preflight retries), mismatches and unfinished
    rounds retain their decision event but earn no accepted edge. Re-reading is idempotent.
    """
    end = int(time.time()) if now is None else now
    log_exists = log.exists()
    decisions = read_relay_pacing_decisions(log, end=end)
    with _conn() as c:
        # Serialize binding even when the decision event was saved by an earlier invocation.
        c.execute("BEGIN IMMEDIATE")
        c.execute(
            "CREATE INDEX IF NOT EXISTS idx_relay_lane_round "
            "ON routing_decisions_v2(record_kind,lane,ts)"
        )
        events = {}
        for key, event_id, ts, payload in c.execute(
            "SELECT run_id,event_id,created_ts,payload_json FROM completion_events "
            "WHERE capability_id=? AND capability_version_id=? AND phase='decision' "
            "AND producer='feedback.relay_pacing' AND validation_status='accepted' "
            "AND created_ts<=?",
            (RELAY_PACING_CAPABILITY, RELAY_PACING_VERSION, end),
        ):
            events[key] = event_id
            # A saved but unbound decision can outlive a rotated/missing log.
            decisions[key] = (ts, json.loads(payload)["relay_pacing"])
        bound = dict(
            c.execute(
                "SELECT source_run_id,target_run_id FROM influence_edges "
                "WHERE capability_id=? AND capability_version_id=? AND accepted=1",
                (RELAY_PACING_CAPABILITY, RELAY_PACING_VERSION),
            )
        )
        bound_targets = set(bound.values())
        joined = len(set(bound) & decisions.keys())
        for decision_id, (ts, facts) in decisions.items():
            if decision_id not in events:
                events[decision_id] = _record_completion_event_in_conn(
                    c,
                    decision_id,
                    event_type="decision",
                    phase="decision",
                    producer="feedback.relay_pacing",
                    capability_id=RELAY_PACING_CAPABILITY,
                    capability_version_id=RELAY_PACING_VERSION,
                    status="recorded",
                    payload={"relay_pacing": facts},
                    timestamp=ts,
                )["event_id"]
        retired = {
            key for key, (_, facts) in decisions.items() if facts.get("status") == "unjoined"
        }

        def bind_round(key: str, stamp: int, facts: dict[str, Any], row: tuple) -> None:
            nonlocal joined
            round_id, ts, agent, lane, exit_status, error_class = row
            if key in bound or key in retired or round_id in bound_targets:
                return
            if facts["lane"] != lane or facts["chosen"].replace("claude_code", "claude") != agent:
                return
            if stamp > ts:
                return
            status = (
                "completed"
                if exit_status == 0
                else (
                    "rate-limited"
                    if error_class
                    in {
                        "quota_exhausted",
                        "resource_exhausted",
                        "http_429",
                        "rate_limit_exhausted",
                    }
                    else "failed"
                )
            )
            outcome = {
                **facts,
                "round_id": round_id,
                "exit_status": exit_status,
                "error_class": error_class,
                "status": status,
            }
            target = _record_completion_event_in_conn(
                c,
                round_id,
                event_type="completion",
                phase="outcome",
                producer="feedback.relay_pacing",
                capability_id=RELAY_PACING_CAPABILITY,
                capability_version_id=RELAY_PACING_VERSION,
                status="succeeded" if exit_status == 0 else "failed",
                payload={"relay_pacing": outcome},
                timestamp=ts,
            )
            _record_influence_edge_in_conn(
                c,
                source_event_id=events[key],
                source_run_id=key,
                target_event_id=target["event_id"],
                target_run_id=round_id,
                capability_id=RELAY_PACING_CAPABILITY,
                capability_version_id=RELAY_PACING_VERSION,
                influence_type="capability",
                influence_id=RELAY_PACING_VERSION,
                accepted=True,
                timestamp=stamp,
            )
            bound[key] = round_id
            bound_targets.add(round_id)
            joined += 1

        explicit_rounds: dict[str, list[tuple]] = {}
        for row in c.execute(
            "SELECT decision_id,ts,agent,lane,exit_status,error_class,causal_context_json "
            "FROM routing_decisions_v2 WHERE record_kind='lane_round' AND ts<=? "
            "AND causal_context_json IS NOT NULL",
            (end,),
        ):
            relay_id = json.loads(row[-1]).get("relay_decision_id")
            if relay_id:
                explicit_rounds.setdefault(relay_id, []).append(row[:-1])
        for key, (stamp, facts) in decisions.items():
            matches = explicit_rounds.get(facts.get("decision_id", ""), [])
            if len(matches) == 1:
                bind_round(key, stamp, facts, matches[0])

        def join_legacy_rounds() -> None:
            for lane in ("opener", "closer"):
                unbound = [
                    ts
                    for key, (ts, facts) in decisions.items()
                    if key not in bound
                    and key not in retired
                    and not facts.get("decision_id")
                    and facts["lane"] == lane
                ]
                if not unbound:
                    continue
                oldest = min(unbound)
                previous = c.execute(
                    "SELECT MAX(ts) FROM routing_decisions_v2 "
                    "WHERE record_kind='lane_round' AND lane=? AND ts<?",
                    (lane, oldest),
                ).fetchone()[0]
                previous = -1 if previous is None else previous
                lane_rounds = c.execute(
                    "SELECT decision_id,ts,agent,lane,exit_status,error_class,causal_context_json "
                    "FROM routing_decisions_v2 WHERE record_kind='lane_round' "
                    "AND lane=? AND ts>=? AND ts<=? ORDER BY ts,decision_id",
                    (lane, oldest, end),
                ).fetchall()
                ties = Counter(r[1] for r in lane_rounds)
                lane_decisions = sorted(
                    (ts, key, facts)
                    for key, (ts, facts) in decisions.items()
                    if facts["lane"] == lane and not facts.get("decision_id") and key not in retired
                )
                stamps = [item[0] for item in lane_decisions]
                for row in lane_rounds:
                    ts = row[1]
                    lo, hi = bisect_right(stamps, previous), bisect_left(stamps, ts)
                    previous = ts
                    if row[-1] and json.loads(row[-1]).get("relay_decision_id"):
                        continue
                    if ties[ts] != 1 or hi - lo != 1:
                        continue
                    stamp, key, facts = lane_decisions[lo]
                    bind_round(key, stamp, facts, row[:-1])

        join_legacy_rounds()

        # A known pre-fix orphan is terminal telemetry, not an observed outcome. Save its
        # disposition on the decision once so it cannot keep extending the legacy scan.
        # Retire after the join attempt above: any still-unbound pre-cutoff legacy decision
        # is proven unmatched, including ones that follow an earlier exit on the same lane.
        retired_before = len(retired)
        for key, (stamp, facts) in decisions.items():
            if key in bound or key in retired or facts.get("decision_id"):
                continue
            if end < RELAY_PACING_BACKLOG_CUTOFF or stamp >= RELAY_PACING_BACKLOG_CUTOFF:
                continue
            _record_completion_event_in_conn(
                c,
                key,
                event_type="decision",
                phase="decision",
                producer="feedback.relay_pacing",
                capability_id=RELAY_PACING_CAPABILITY,
                capability_version_id=RELAY_PACING_VERSION,
                status="skipped",
                payload={
                    "relay_pacing": {
                        **facts,
                        "status": "unjoined",
                        "unjoined_reason": RELAY_PACING_UNJOINED_REASON,
                    }
                },
                timestamp=end,
            )
            retired.add(key)

        if len(retired) > retired_before:
            join_legacy_rounds()  # Settle newly unblocked legacy decisions in this import.

    return {
        "status": "recorded" if log_exists or decisions else "absent",
        "decisions": len(decisions),
        "joined": joined,
        "unjoined": len(retired),
    }


@_journaled
def attach_profile_attempt_to_decision(
    decision_id: str, attempt_id: str, *, lock_deadline: float | None = None
) -> list[str]:
    """Persist the real profile-attempt ID on its replayable route decision."""
    import execution_profiles

    with _conn() if lock_deadline is None else _conn(deadline=lock_deadline) as c:
        if lock_deadline is not None:
            # Read the latest attached attempts after the lock holder commits so a retry
            # waits on the write lock and does not overwrite concurrent attachments.
            c.execute("BEGIN IMMEDIATE")
        return execution_profiles.attach_profile_attempt(c, decision_id, attempt_id)


def relearn_profiles(task_type_priors: dict) -> int:
    """Write shadow-only profile posteriors without modifying v1 route weights."""
    import execution_profiles

    with _conn() as c:
        return execution_profiles.relearn_route_weights_v2(c, task_type_priors)


def profile_routing_summary() -> dict:
    import execution_profiles

    with _conn() as c:
        return execution_profiles.report(c)


def record_evidence_gap(ref: str, evaluator: str, gap: str):
    """An evaluator declares what it lacked to judge better. The raw material for schema growth."""
    with _conn() as c:
        c.execute(
            "INSERT INTO evidence_gaps VALUES (?,?,?,?,?)",
            (int(time.time()), ref, evaluator, gap, "open"),
        )


def propose_evidence_changes(min_recurrence: int = 3, window_days: int = 120) -> list[dict]:
    """Aggregate open evidence-gaps; a gap recurring >= threshold becomes a proposed new evidence type.
    This is the 'identify what data was needed -> add to reporting' step (human approves before schema
    migration via record_evidence_type)."""
    since = int(time.time()) - window_days * 86400
    with _conn() as c:
        rows = c.execute(
            "SELECT gap, COUNT(*) n FROM evidence_gaps WHERE status='open' AND ts>=? "
            "GROUP BY gap HAVING n>=? ORDER BY n DESC",
            (since, min_recurrence),
        ).fetchall()
    return [{"gap": g, "recurrence": n, "proposal": f"add evidence type for: {g}"} for g, n in rows]


def record_evidence_type(name: str, rationale: str = ""):
    """Approve a new evidence type into the (versioned) registry — the schema GROWS here."""
    with _conn() as c:
        c.execute(
            "INSERT OR IGNORE INTO evidence_types VALUES (?,?,?,?,?)",
            (name, int(time.time()), 0, "active", rationale),
        )


def active_evidence_types() -> list[dict]:
    """Return active evidence-type registry rows for evaluator prompt contracts."""
    with _conn() as c:
        rows = c.execute(
            "SELECT name, added_ts, influence, rationale FROM evidence_types "
            "WHERE status='active' ORDER BY name"
        ).fetchall()
    return [
        {
            "name": name,
            "added_ts": added_ts,
            "influence": influence,
            "rationale": rationale,
        }
        for name, added_ts, influence, rationale in rows
    ]


def normalize_evidence_type_citations(raw) -> list[str]:
    """Normalize reviewer-supplied evidence-type citations without trusting them."""
    if raw is None:
        return []
    values = raw if isinstance(raw, list) else [raw]
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        if isinstance(value, dict):
            name = value.get("name") or value.get("evidence_type") or value.get("type") or ""
        else:
            name = str(value)
        name = " ".join(str(name).strip().split())
        if not name:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(name[:160])
    return out


def record_evidence_type_citations(raw) -> list[str]:
    """Increment influence for cited active evidence types and ignore unknown names."""
    names = normalize_evidence_type_citations(raw)
    if not names:
        return []
    with _conn() as c:
        active = {
            row[0]
            for row in c.execute("SELECT name FROM evidence_types WHERE status='active'").fetchall()
        }
        applied: list[str] = []
        for name in names:
            if name not in active:
                continue
            c.execute(
                "UPDATE evidence_types SET influence=influence+1 WHERE name=?",
                (name,),
            )
            applied.append(name)
    return applied


def approve_evidence_type(
    name: str,
    gap: str,
    *,
    rationale: str = "",
    min_recurrence: int = 3,
    window_days: int = 120,
    apply: bool = False,
) -> dict:
    """Preview or apply approval of a recurring evidence gap as an evidence type.

    The periodic report surfaces recurring evidence gaps as schema-growth proposals.
    This helper is the approval step: preview by default; with apply=True, insert or
    reactivate the evidence type and mark matching open gap rows as approved. The
    write path is recurrence-gated so a one-off evaluator complaint cannot silently
    become a new captured evidence type.
    """
    name = (name or "").strip()
    gap = (gap or "").strip()
    if not name:
        raise ValueError("evidence type name is required")
    if not gap:
        raise ValueError("evidence gap text is required")

    now = int(time.time())
    since = now - window_days * 86400
    with _conn() as c:
        if apply:
            c.execute("BEGIN IMMEDIATE")
        recurrence = c.execute(
            "SELECT COUNT(*) FROM evidence_gaps WHERE gap=? AND status='open' AND ts>=?",
            (gap, since),
        ).fetchone()[0]
        eligible = recurrence >= min_recurrence
        existing = c.execute(
            "SELECT status, rationale FROM evidence_types WHERE name=?", (name,)
        ).fetchone()
        result = {
            "name": name,
            "gap": gap,
            "recurrence": recurrence,
            "min_recurrence": min_recurrence,
            "window_days": window_days,
            "eligible": eligible,
            "applied": False,
            "preview": not apply,
            "gaps_marked": 0,
            "rationale": rationale or None,
            "evidence_type_status": existing[0] if existing else "new",
        }
        if not apply:
            return result
        if not eligible:
            result["blocked_reason"] = f"recurrence {recurrence} < min_recurrence {min_recurrence}"
            return result
        if existing:
            if existing[0] == "retired":
                c.execute(
                    "UPDATE evidence_types SET status='active', rationale=? WHERE name=?",
                    (rationale or existing[1] or "", name),
                )
                result["evidence_type_status"] = "reactivated"
            else:
                if rationale:
                    c.execute(
                        "UPDATE evidence_types SET rationale=? WHERE name=?",
                        (rationale, name),
                    )
                result["evidence_type_status"] = "already_active"
        else:
            c.execute(
                "INSERT INTO evidence_types VALUES (?,?,?,?,?)",
                (name, now, 0, "active", rationale),
            )
            result["evidence_type_status"] = "active"
        cur = c.execute(
            "UPDATE evidence_gaps SET status='approved' WHERE gap=? AND status='open' AND ts>=?",
            (gap, since),
        )
        result["gaps_marked"] = cur.rowcount
    result["applied"] = True
    result["preview"] = False
    return result


def bump_evidence_influence(name: str):
    """An evidence type was actually CITED in a verdict — track influence so dead weight can be pruned."""
    with _conn() as c:
        c.execute("UPDATE evidence_types SET influence=influence+1 WHERE name=?", (name,))


def prune_dead_evidence(min_influence: int = 1) -> list[str]:
    """Evidence types never cited get retired — the dataset stays lean, not hoarded. Returns retired names."""
    with _conn() as c:
        dead = [
            r[0]
            for r in c.execute(
                "SELECT name FROM evidence_types WHERE status='active' AND influence < ?",
                (min_influence,),
            ).fetchall()
        ]
        c.executemany(
            "UPDATE evidence_types SET status='retired' WHERE name=?",
            [(n,) for n in dead],
        )
    return dead


def _has_outcome_evidence(
    durability: str | None,
    adjudicated: str | None,
    verifier: str | None,
    *,
    failure_class: str | None,
) -> bool:
    """Is this outcome evidence about the agent that ran? A row in an excluded class never is.

    `failure_class` is required, with no default, so a caller cannot read outcomes and forget the
    exclusion: relearn_quality and the exploration gate both pass the row's class."""
    if str(failure_class or "") in LEARNING_EXCLUDED_FAILURE_CLASSES:
        return False
    if verifier is not None or adjudicated is not None:
        return True
    return durability in {
        "durable",
        "reverted",
        "reworked",
        "reopened",
        "broke_later",
        "abandoned",
    }


_LOCAL_LOOP_LEGACY_MODES = frozenset({"composer", "full", "cheap", "mid"})


def _canonical_local_target(target: str | None) -> str:
    text = str(target or "").strip()
    if "#" not in text:
        return text.lower()
    repo, number = text.rsplit("#", 1)
    return f"{repo.strip().lower()}#{number.strip()}"


def _is_local_loop_target_row(
    mode: str | None,
    target: str | None,
    experiment_id: str | None,
) -> bool:
    """True for non-experiment local runs bound to a target whose rounds share one PR's fate."""
    if experiment_id:
        return False
    cleaned_target = str(target or "").strip()
    if not cleaned_target:
        return False
    normalized_mode = str(mode or "").strip().lower()
    return normalized_mode == "local" or (
        normalized_mode in _LOCAL_LOOP_LEGACY_MODES and "#" in cleaned_target
    )


def _local_target_evidence_weights(
    local_rows: list[tuple[str, str]],
) -> dict[str, float]:
    """Reciprocal 1/n weight per canonical target for one agent's local-loop outcome rows.

    Uses `research_subjects.reciprocal_evidence_weights` (the same shape as
    `research_subjects.effective_evidence_weights`) so all scored local-loop runs of one agent
    on one target sum to at most 1.0 observation.
    """
    if not local_rows:
        return {}
    by_target: dict[str, list[str]] = {}
    canon: Callable[[str], str]
    reciprocal: Callable[[dict[str, list[str]]], dict[str, float]] | None
    try:
        import research_subjects

        canon = research_subjects.canonical_target
        reciprocal = research_subjects.reciprocal_evidence_weights
    except Exception:
        canon = _canonical_local_target
        reciprocal = None
    for run_id, target in local_rows:
        key = canon(target)
        if key:
            by_target.setdefault(key, []).append(run_id)
    if reciprocal is not None:
        return reciprocal(by_target)
    return {
        run_id: 1.0 / len(run_ids)
        for run_ids in by_target.values()
        if run_ids
        for run_id in run_ids
    }


def relearn_quality(task_type_priors: dict, window_days: int = RELEARN_WINDOW_DAYS) -> int:
    """Quality-MAGNITUDE learner (fixes the binary-label + free-agent-cost flaws). Per (task_type, agent):
    reward q is one observation per run: mean(eval_score)/QUALITY_MAX when a run has cross-eval scores,
    otherwise 1.0/0.0 from production outcome+durability when a run has outcome evidence (with
    local-loop outcome runs weighted reciprocally per (agent, target) so multiple rounds on one PR
    sum to at most 1.0 observation). This lets real
    production outcomes shape routing without double-counting evaluated runs, multi-reviewer panels,
    or multi-round local-loop PRs.
    posterior = (k·prior + Σq)/(k + n); score = posterior times conservative effort multipliers
    over mean MEASURED cost, tokens, and latency (AVG(NULLIF(x,0)) — $0/0-token rows are the
    killed-completion class, audit F2, not evidence of free effort). Unmeasured effort is IMPUTED
    (agent's own measured mean across task types, else the global median cell value) so silence
    cannot earn the best multiplier (2026-07-03 audit F1); a metric measured NOWHERE contributes a
    row-constant zero penalty (cannot change ranking), which also keeps cold-start behavior intact.

    Recency decay (audit item 16a): each evidence weight is halved every
    ORCH_RELEARN_HALF_LIFE_DAYS (default 30) so fresh outcomes dominate stale ones — agents get
    silent model/prompt upgrades the supersession discount can't see. <=0 disables decay.

    If the latest known model/mode for an agent differs from the model that produced an older observation,
    that superseded evidence is discounted. Unknown/NULL models are treated as current for backward
    compatibility with pre-migration rows.
    """
    now = int(time.time())
    since = now - window_days * 86400
    try:
        half_life = float(
            os.environ.get("ORCH_RELEARN_HALF_LIFE_DAYS", "") or DEFAULT_RELEARN_HALF_LIFE_DAYS
        )
    except ValueError:
        half_life = DEFAULT_RELEARN_HALF_LIFE_DAYS
    with _conn() as c:
        ver = (c.execute("SELECT COALESCE(MAX(version),0) FROM route_weights").fetchone()[0]) + 1
        # Pass 1: per-cell quality evidence + MEASURED-only effort telemetry.
        telemetry = _cost_telemetry(
            c, {a for priors in task_type_priors.values() for a in priors}, since
        )
        cells: dict[tuple[str, str], dict] = {}
        for task_type, priors in task_type_priors.items():
            try:
                import research_subjects

                subject_weights = research_subjects.effective_evidence_weights(
                    conn=c, task_type=task_type
                )
            except Exception:
                subject_weights = {}
            stage_rewards = _closer_stage_rewards(c, task_type)
            for agent, prior in priors.items():
                current_model = _latest_model_for_agent(c, agent)
                model_expr = _run_model_expr()
                exact_scores = {
                    (experiment_id, member_id): score / QUALITY_MAX
                    for experiment_id, member_id, score in c.execute(
                        "SELECT experiment_id,implementer_member_id,AVG(score) "
                        "FROM evaluations_v2 WHERE implementation_agent=? "
                        "GROUP BY experiment_id,implementer_member_id",
                        (agent,),
                    ).fetchall()
                }
                legacy_scores = {
                    experiment_id: score / QUALITY_MAX
                    for experiment_id, score in c.execute(
                        "SELECT experiment_id,AVG(score) FROM evaluations "
                        "WHERE implementer=? GROUP BY experiment_id",
                        (agent,),
                    ).fetchall()
                }
                eval_q_by_run = {}
                for run_id, experiment_id, raw_metadata, run_model in c.execute(
                    f"SELECT r.run_id,r.experiment_id,r.routing_metadata,{model_expr} "
                    "FROM runs r WHERE r.task_type=? AND r.agent=? AND r.ts>=? "
                    f"AND {_learning_assignment_sql()} "
                    "AND r.experiment_id IS NOT NULL",
                    (task_type, agent, model_epoch_floor(agent, since)),
                ).fetchall():
                    try:
                        metadata = json.loads(raw_metadata) if raw_metadata else {}
                    except (TypeError, json.JSONDecodeError):
                        metadata = {}
                    member_id = metadata.get("experiment_member_id")
                    score = (
                        exact_scores.get((experiment_id, str(member_id)))
                        if member_id
                        else legacy_scores.get(experiment_id)
                    )
                    if score is not None:
                        eval_q_by_run[run_id] = (score, run_model)
                weighted_qs: list[tuple[float, float]] = []
                outcome_n = 0
                raw_n = 0
                fleet_n = 0
                local_loop_n = 0
                local_loop_eff_n = 0.0
                pre_detection_n = 0
                subject_n_eff = 0.0
                superseded_n = 0
                evidence_run_ids: list[str] = []
                scored_rows: list[tuple[str, float, str | None, int | None, bool]] = []
                local_target_rows: list[tuple[str, str]] = []
                for (
                    run_id,
                    durability,
                    adjudicated,
                    verifier,
                    run_model,
                    run_ts,
                    failure_class,
                    checked_ts,
                    assignment,
                    run_target,
                    run_mode,
                    run_experiment_id,
                ) in c.execute(
                    f"SELECT r.run_id, o.durability, o.adjudicated_verdict, o.verifier_verdict, {model_expr}, r.ts, o.failure_class, "
                    "o.durability_checked_ts, COALESCE(r.assignment,'experimental'), r.target, r.mode, r.experiment_id "
                    "FROM runs r LEFT JOIN outcomes o ON r.run_id=o.run_id "
                    "WHERE r.task_type=? AND r.agent=? AND r.ts>=? "
                    f"AND {_learning_assignment_sql()}",
                    (task_type, agent, model_epoch_floor(agent, since)),
                ).fetchall():
                    is_local_target = False
                    if run_id in eval_q_by_run:
                        # eval scores stay usable even on infra-classified runs (judges scored
                        # the arm's real diff); only the OUTCOME label below is infra noise.
                        q, run_model = eval_q_by_run[run_id]
                        raw_n += 1
                    elif run_id in stage_rewards:
                        # Closer response quality is learned under its own task
                        # category. It does not mark the implementation merged,
                        # source criteria complete, or a native action accepted.
                        q = stage_rewards[run_id]
                        raw_n += 1
                    elif _has_outcome_evidence(
                        durability, adjudicated, verifier, failure_class=failure_class
                    ):
                        # An excluded class (item 9's infra death, an unattributed closing PR) is
                        # not capability evidence, so it falls through to `continue` below.
                        if int(checked_ts or run_ts or 0) < DURABILITY_DETECTION_SINCE:
                            # Judged before broke-later detection existed: an optimistic label, the
                            # same row the receiver rail refuses (#293). Counted, never scored.
                            pre_detection_n += 1
                            continue
                        q = 1.0 if _is_success(durability, adjudicated, verifier) else 0.0
                        outcome_n += 1
                        raw_n += 1
                        if str(assignment) != "experimental":
                            fleet_n += 1
                        if run_id not in subject_weights and _is_local_loop_target_row(
                            run_mode, run_target, run_experiment_id
                        ):
                            is_local_target = True
                            local_loop_n += 1
                            local_target_rows.append((str(run_id), str(run_target)))
                    else:
                        continue
                    scored_rows.append((str(run_id), float(q), run_model, run_ts, is_local_target))
                local_target_weights = _local_target_evidence_weights(local_target_rows)
                for run_id, q, run_model, run_ts, is_local_target in scored_rows:
                    subject_weight = float(
                        subject_weights.get(run_id, local_target_weights.get(run_id, 1.0))
                    )
                    subject_n_eff += subject_weight
                    weight = subject_weight
                    if current_model and run_model and run_model != current_model:
                        weight *= SUPERSEDED_MODEL_WEIGHT
                        superseded_n += 1
                    if half_life > 0 and run_ts:
                        # Recency decay: evidence half-lives so fresh outcomes dominate stale ones
                        # (item 16a). Applies ON TOP of the supersession discount. DAY granularity:
                        # sub-day age is noise against a 30d half-life, and integer days keep two
                        # same-day relearn calls byte-identical (second-granularity decay made
                        # strict-equality selftests flaky across a second boundary).
                        age_days = max(0, (now - int(run_ts)) // 86400)
                        weight *= 0.5 ** (age_days / half_life)
                    if is_local_target:
                        local_loop_eff_n += weight
                    weighted_qs.append((q, weight))
                    evidence_run_ids.append(run_id)
                n_eff = sum(w for _, w in weighted_qs)
                sq = sum(q * w for q, w in weighted_qs)
                post = (PRIOR_STRENGTH * prior + sq) / (PRIOR_STRENGTH + n_eff)
                if evidence_run_ids:
                    placeholders = ",".join("?" for _ in evidence_run_ids)
                    # NULLIF: average only MEASURED metrics — $0/0-token/0-latency rows are the
                    # killed-completion class (audit F2), not evidence of free effort.
                    # ONE cost scale: cost and tokens average only complete-source rows
                    # (COMPLETE_COST_SOURCES); latency is the ledger's own wall clock and stays.
                    source_marks = ",".join("?" for _ in COMPLETE_COST_SOURCES)
                    token_marks = ",".join("?" for _ in TOKEN_SOURCES)
                    costrow = c.execute(
                        f"SELECT AVG(CASE WHEN source IN ({source_marks}) THEN NULLIF(cost_usd,0) END), "
                        f"AVG(CASE WHEN source IN ({token_marks}) THEN NULLIF(tokens_in + tokens_out,0) END), "
                        "AVG(NULLIF(latency_s,0)) "
                        f"FROM costs WHERE run_id IN ({placeholders})",
                        (*sorted(COMPLETE_COST_SOURCES), *sorted(TOKEN_SOURCES), *evidence_run_ids),
                    ).fetchone()
                else:
                    costrow = None
                telemetry_ok = telemetry[agent]["valid"]
                cells[(task_type, agent)] = {
                    "prior": prior,
                    "post": post,
                    "raw_n": raw_n,
                    "subject_n_eff": subject_n_eff,
                    "n_eff": n_eff,
                    "sq": sq,
                    "eval_runs": len(eval_q_by_run),
                    "outcome_n": outcome_n,
                    "local_loop_n": local_loop_n,
                    "local_loop_eff_n": local_loop_eff_n,
                    "fleet_n": fleet_n,
                    "pre_detection_n": pre_detection_n,
                    "superseded_n": superseded_n,
                    # Near-empty telemetry is UNMEASURED effort, not cheap effort: cost and tokens
                    # fall to the imputation below; latency is not a token quantity and stays.
                    "cost": (costrow[0] if costrow else None) if telemetry_ok else None,
                    "tokens": (
                        (costrow[1] if costrow else None)
                        if telemetry[agent]["tokens_valid"]
                        else None
                    ),
                    "latency": costrow[2] if costrow else None,
                    "telemetry": "ok" if telemetry_ok else telemetry[agent]["reason"],
                    "cost_cov": _cost_coverage_note(telemetry.get(agent)),
                }
        # Imputation pools per metric (2026-07-03 audit F1): an agent with NO measured effort must
        # not earn the best multiplier by silence. Effective effort = measured, else the agent's own
        # measured mean across task types, else the global median cell value. A metric measured
        # NOWHERE contributes a row-constant zero (cannot change ranking) — cold start unchanged.
        metrics = ("cost", "tokens", "latency")
        agent_pool: dict[str, dict[str, list[float]]] = {m: {} for m in metrics}
        global_pool: dict[str, list[float]] = {m: [] for m in metrics}
        for (_task_type, pool_agent), s in cells.items():
            for m in metrics:
                if s[m]:
                    agent_pool[m].setdefault(pool_agent, []).append(float(s[m]))
                    global_pool[m].append(float(s[m]))
        agent_mean = {m: {a: sum(v) / len(v) for a, v in agent_pool[m].items()} for m in metrics}
        global_median = {
            m: (sorted(global_pool[m])[len(global_pool[m]) // 2] if global_pool[m] else None)
            for m in metrics
        }
        row_pool: dict[str, dict[str, list[float]]] = {m: {} for m in metrics}
        for (pool_task, _pool_agent), s in cells.items():
            for m in metrics:
                if s[m]:
                    row_pool[m].setdefault(pool_task, []).append(float(s[m]))
        row_mean = {m: {tt: sum(v) / len(v) for tt, v in row_pool[m].items()} for m in metrics}

        def _effective(cell_agent: str, s: dict, m: str) -> tuple[float, str]:
            """Every branch returns a real number — the `0.0` fallback is the point of the last one.

            The return type was widened to `float | None` in an earlier pass to quiet the checker,
            which then pushed three arithmetic errors onto the CALLER. It was never optional: the
            `global_median[m] is not None` guard already proves the value. Binding it makes that
            narrowing visible instead of hiding it behind an indexed access mypy cannot follow, so
            the signature is honest again and the caller needs no coercion.
            """
            if s[m]:
                return float(s[m]), "m"
            if cell_agent in agent_mean[m]:
                return float(agent_mean[m][cell_agent]), "a"
            # Row mean: the measured cells of THIS task type. An agent measured nowhere must sit
            # among its peers on this row, not inherit another row's price -- with one measured
            # agent the global median was that agent's implement cost applied to every review cell.
            if row_mean[m].get(task_type) is not None:
                return float(row_mean[m][task_type]), "r"
            median = global_median[m]
            if median is not None:
                return float(median), "g"
            return 0.0, "0"

        # Pass 2: score with effective effort and write the version.
        for (task_type, agent), s in cells.items():
            cost, cost_src = _effective(agent, s, "cost")
            mean_tokens, tokens_src = _effective(agent, s, "tokens")
            mean_latency_s, latency_src = _effective(agent, s, "latency")
            # A priced cost already charges every token at the vendor's rate (cache reads cheaper
            # than fresh input), so the flat token term would count the same tokens twice, and at
            # one rate. It stays only as the PROXY when no cost exists anywhere to impute from.
            tokens_term = "proxy" if cost_src == "0" else "subsumed"
            # The cost term is charged in ROW UNITS -- dollars divided by the row's mean MEASURED
            # cost -- so LAMBDA_COST keeps the meaning it was tuned with when the scale's currency
            # changes. It was tuned on $0.04-$0.30 cells; the first honest list-price preview
            # (2026-09-22) read codex implement at $18.64 a run, and exp(-0.15 * 18.64) = 0.06
            # would have let a unit change, not evidence, take codex from first to last. Ranking
            # within a row is unchanged by the unit; only the penalty's magnitude is anchored.
            cost_unit = row_mean["cost"].get(task_type) or global_median["cost"]
            cost_units = (cost / cost_unit) if cost_unit else cost
            effort_penalty = (
                LAMBDA_COST * cost_units
                + (
                    LAMBDA_TOKEN_MTOK * (mean_tokens / 1_000_000.0)
                    if tokens_term == "proxy"
                    else 0.0
                )
                + LAMBDA_LATENCY_MIN * (mean_latency_s / 60.0)
            )
            score = s["post"] * math.exp(-effort_penalty)
            c.execute(
                "INSERT OR REPLACE INTO route_weights VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ver,
                    now,
                    task_type,
                    agent,
                    s["prior"],
                    s["post"],
                    int(round(s["subject_n_eff"])),
                    (s["sq"] / s["n_eff"]) if s["n_eff"] else None,
                    s["cost"] if s["cost"] else 0.0,  # column stays MEASURED (never fabricated)
                    score,
                    (
                        f"quality+outcome k={PRIOR_STRENGTH} n={int(round(s['subject_n_eff']))} "
                        f"raw_run_n={s['raw_n']} independent_subject_n={s['subject_n_eff']:.1f} "
                        f"eff_n={s['n_eff']:.1f} "
                        f"eval_runs={s['eval_runs']} outcome_runs={s['outcome_n']} "
                        f"local_loop_rows={s['local_loop_n']} local_loop_eff_n={s['local_loop_eff_n']:.1f} "
                        f"superseded_model_runs={s['superseded_n']} meanq={(s['sq'] / s['n_eff']) if s['n_eff'] else 0:.2f} "
                        f"mean_cost={cost:.4f} mean_tokens={mean_tokens:.0f} "
                        f"mean_latency_s={mean_latency_s:.1f} effort_penalty={effort_penalty:.4f} "
                        f"effort_src={cost_src}{tokens_src}{latency_src} half_life_d={half_life:g} "
                        f"population={_learning_population()} fleet_rows={s['fleet_n']} "
                        f"pre_detection_skipped={s['pre_detection_n']} telemetry={s['telemetry']} "
                        f"cost_scale={COST_SCALE} {s['cost_cov']} tokens_term={tokens_term} "
                        f"cost_units={cost_units:.2f} cost_unit_usd={cost_unit if cost_unit else 0:.4f}"
                    ),
                    since,
                    now,
                ),
            )
        return ver


def _selftest_agent_switches_utc() -> None:
    """The one-time re-key in US Central, from both key shapes a Brain can arrive with (the narrow
    one is widened first): September rows move an hour later, a January row stays, two switches an
    hour apart on one PR move without a key collision, and the marker stops a second open from
    shifting anything again."""
    true_september, january = 1_790_071_200, 1_768_471_200
    columns = (
        "pr_ref TEXT NOT NULL, from_agent TEXT NOT NULL, to_agent TEXT NOT NULL, "
        "switched_ts INTEGER NOT NULL, auto_label INTEGER NOT NULL DEFAULT 0, "
        "commits_before INTEGER, commits_after INTEGER, merged INTEGER, durability TEXT, "
        "recorded_ts INTEGER NOT NULL"
    )
    widened = ", source TEXT NOT NULL DEFAULT 'label', delegation_source TEXT"
    read = "SELECT pr_ref, switched_ts FROM agent_switches ORDER BY pr_ref, switched_ts"
    with utc_epoch.zone(utc_epoch.US_CENTRAL, standard_offset=utc_epoch.US_CENTRAL_STANDARD_OFFSET):
        early = utc_epoch.legacy_value
        stored = [
            ("o/r#1", "cursor", "codex", early(true_september)),
            ("o/r#1", "codex", "claude", early(true_september + 3600)),
            ("o/r#2", "claude", "codex", early(january)),
        ]
        # The fixture must really hold the collision: the first row's true key is the second
        # row's stored one, so moving rows one at a time in place would violate the key.
        assert stored[1][3] == true_september and stored[2][3] == january, stored
        for extra, key in (("", "pr_ref, switched_ts"), (widened, "pr_ref, switched_ts, source")):
            conn = sqlite3.connect(":memory:")
            try:
                conn.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, ts INTEGER, source TEXT)")
                conn.execute(f"CREATE TABLE agent_switches ({columns}{extra}, PRIMARY KEY ({key}))")
                conn.executemany(
                    "INSERT INTO agent_switches (pr_ref, from_agent, to_agent, switched_ts, "
                    "recorded_ts) VALUES (?,?,?,?,1)",
                    stored,
                )
                _migrate_schema(conn)
                got = conn.execute(read).fetchall()
                assert got == [
                    ("o/r#1", true_september),
                    ("o/r#1", true_september + 3600),
                    ("o/r#2", january),
                ], (key, got)
                (raw,) = conn.execute(
                    "SELECT detail FROM data_migrations WHERE name=?",
                    (AGENT_SWITCHES_UTC_MIGRATION,),
                ).fetchone()
                detail = json.loads(raw)
                counts = tuple(
                    detail[k] for k in ("examined", "rebased", "unconvertible", "deduplicated")
                )
                assert counts == (3, 2, 0, 0), (key, detail)
                _migrate_schema(conn)
                assert conn.execute(read).fetchall() == got, "a second open shifted rows again"
            finally:
                conn.close()


def _selftest_rejected_role_capability_edges() -> None:
    """The one-time deletion of the capability edges derived from a role edge that was not accepted:
    an edge whose pair has an accepted role edge stays, and so do a role run's own edge and an edge
    whose source is not a role run; an edge derived from a rejected role edge or from no role edge
    goes; a second open deletes nothing; the restore puts every row back and removes the
    counterfactual edge the bridge derived in its place."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA)

        def record(run_id: str, role_name: str | None = None) -> None:
            conn.execute(
                "INSERT INTO runs (run_id, ts, target, task_type, agent, mode, role_name) "
                "VALUES (?,?,?,?,?,?,?)",
                (run_id, 1, "o/r#1", "implement", "gemini", "remote", role_name),
            )
            _record_completion_event_in_conn(
                conn,
                run_id,
                event_type="decision",
                phase="decision",
                producer="selftest",
                status="recorded",
                payload={},
            )

        def edge(target: str, source: str, *, role=False, accepted=True, cap="offload") -> str:
            made = _record_influence_edge_in_conn(
                conn,
                target_run_id=target,
                influence_type="role" if role else "capability",
                influence_id=source if role else "cv:1",
                source_run_id=source,
                accepted=accepted,
                capability_id=None if role else cap,
                capability_version_id=None if role else "cv:1",
            )
            return str(made["edge_id"])

        took, overruled, untied = (
            "remote:o/r#1:gemini",
            "remote:o/r#2:gemini",
            "remote:o/r#3:gemini",
        )
        for run_id in (took, overruled, untied):
            record(run_id)
        record("role:triage:a", "triage")
        record("role:triage:b", "triage")
        own = edge("role:triage:a", "role:triage:a")
        edge(took, "role:triage:a", role=True)
        credited = edge(took, "role:triage:a")
        edge(overruled, "role:triage:b", role=True, accepted=False)
        derived_from_rejected = edge(overruled, "role:triage:b")
        derived_from_nothing = edge(untied, "role:triage:b")
        not_a_role_source = edge(untied, took, cap="role-triage")
        everything = "SELECT * FROM influence_edges ORDER BY edge_id"
        before = {row[0]: row for row in conn.execute(everything).fetchall()}
        _migrate_schema(conn)
        after = {row[0]: row for row in conn.execute(everything).fetchall()}
        gone = set(before) - set(after)
        assert gone == {derived_from_rejected, derived_from_nothing}, gone
        for kept in (own, credited, not_a_role_source):
            assert after[kept] == before[kept], kept
        (raw,) = conn.execute(
            "SELECT detail FROM data_migrations WHERE name=?",
            (REJECTED_ROLE_CAPABILITY_EDGES_MIGRATION,),
        ).fetchone()
        assert json.loads(raw)["deleted_by_source"] == {
            "refusal_pair": 0,
            "rejected_role_edge": 1,
            "no_role_edge": 1,
        }, raw
        _migrate_schema(conn)
        assert {row[0] for row in conn.execute(everything).fetchall()} == set(after)
        edge(overruled, "role:triage:b", accepted=False)  # what the bridge now derives there
        assert restore_rejected_role_capability_edges(conn=conn) == {
            "restored": 2,
            "of": 2,
            "removed_counterfactual": 1,
        }
        _migrate_schema(conn)
        assert {row[0]: row for row in conn.execute(everything).fetchall()} == before
    finally:
        conn.close()


def _selftest_offload_subjects() -> None:
    """The one-time keying of earlier offload runs: a role backend takes its role run's work item,
    a triage backend (a batch) and a cwd-only run stay unkeyed, a run with a subject keeps it, and
    the restore puts every keyed row back."""
    assert work_item_subject(" o/r#7 ") == "o/r#7"
    assert [work_item_subject(t) for t in ("triage:9-items", "o/r#new", "o/r", None)] == [None] * 4
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA)
        rows = [
            ("offload:codex:1", "offload:/", None, None),
            ("offload:gemini:2", "offload:/", None, None),
            ("offload:cursor:3", "offload:/tmp", None, None),
            ("offload:cursor:4", "offload:/x", None, '{"subject_id": "o/r#9"}'),
            ("role:redirect:a", "o/r#5", '{"backend_run_id": "offload:codex:1"}', None),
            ("role:triage:a", "triage:2-items", '{"backend_run_id": "offload:gemini:2"}', None),
        ]
        for run_id, target, decomposition, metadata in rows:
            conn.execute(
                "INSERT INTO runs (run_id,target,decomposition,routing_metadata,role_name) "
                "VALUES (?,?,?,?,?)",
                (run_id, target, decomposition, metadata, "x" if decomposition else None),
            )
        _apply_data_migration_once(conn, OFFLOAD_SUBJECTS_MIGRATION, _key_offload_subjects)
        keyed = dict(
            conn.execute("SELECT run_id,routing_metadata FROM runs WHERE run_id LIKE 'offload:%'")
        )
        assert json.loads(keyed["offload:codex:1"]) == {
            "subject_id": "o/r#5",
            "subject_source": "role_target",
        }, keyed
        assert keyed["offload:gemini:2"] is None and keyed["offload:cursor:3"] is None, keyed
        assert json.loads(keyed["offload:cursor:4"]) == {"subject_id": "o/r#9"}, keyed
        assert restore_offload_subjects(conn=conn) == {"restored": 1, "of": 1}
        (restored,) = conn.execute(
            "SELECT routing_metadata FROM runs WHERE run_id='offload:codex:1'"
        ).fetchone()
        assert restored is None, restored
    finally:
        conn.close()


def _selftest_refusal_role_edges() -> None:
    """The one-time deletion of the tick's refusal edges: an edge written in the tick that recorded
    its run stays, including one from the FIRST recording of a run recorded again later (whose
    `runs.ts` moved on); edges from refusing ticks go, whether their target was never recorded,
    recorded only later, or recorded earlier; other metadata and accepted edges stay; a second open
    deletes nothing; the restore puts every deleted row back unchanged and is not undone again."""
    t0 = 1_786_516_882
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(SCHEMA)

        def record(run_id: str, ts: int) -> None:  # what record_run writes for a delegation
            conn.execute(
                "INSERT OR REPLACE INTO runs (run_id, ts, target, task_type, agent, mode, source) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    run_id,
                    ts,
                    run_id.split(":")[1],
                    "implement",
                    "gemini",
                    "remote",
                    "orchestrator_remote",
                ),
            )
            for phase in ("trigger", "decision"):
                _record_completion_event_in_conn(
                    conn,
                    run_id,
                    event_type="decision",
                    phase=phase,
                    producer="orchestrator_remote",
                    status="recorded",
                    payload={},
                    timestamp=ts,
                )

        def edge(target: str, source: str, ts: int, *, meta=None, accepted=False) -> str:
            made = _record_influence_edge_in_conn(
                conn,
                target_run_id=target,
                influence_type="role",
                influence_id=source,
                source_run_id=source,
                accepted=accepted,
                metadata=REFUSAL_ROLE_EDGE_METADATA if meta is None else meta,
                allow_unlinked=True,
            )
            conn.execute(
                "UPDATE influence_edges SET created_ts=? WHERE edge_id=?", (ts, made["edge_id"])
            )
            return str(made["edge_id"])

        twice, never, later = "remote:o/r#1:gemini", "remote:o/r#2:gemini", "remote:o/r#3:gemini"
        record(twice, t0)
        first_tick = edge(twice, "role:triage:gemini:1", t0)
        between = edge(twice, "role:triage:gemini:2", t0 + 86_400)
        record(twice, t0 + 4 * 86_400)
        second_tick = edge(twice, "role:triage:gemini:3", t0 + 4 * 86_400 + 1)
        orphan = edge(never, "role:triage:gemini:4", t0)
        early = edge(later, "role:triage:gemini:5", t0 - 3600)
        record(later, t0)  # its back-fill links the earlier refusal's edge to this run
        other_meta = edge(never, "role:triage:gemini:6", t0, meta={"status": "rejected"})
        accepted = edge(twice, "role:triage:gemini:7", t0, accepted=True)
        everything = "SELECT * FROM influence_edges ORDER BY edge_id"
        before = {row[0]: row for row in conn.execute(everything).fetchall()}
        assert before[early][4] is not None, "the later recording links the earlier edge"
        _migrate_schema(conn)
        after = {row[0]: row for row in conn.execute(everything).fetchall()}
        gone = set(before) - set(after)
        assert gone == {between, orphan, early}, gone
        for kept in (first_tick, second_tick, other_meta, accepted):
            assert after[kept] == before[kept], kept
        (raw,) = conn.execute(
            "SELECT detail FROM data_migrations WHERE name=?", (REFUSAL_ROLE_EDGES_MIGRATION,)
        ).fetchone()
        detail = json.loads(raw)
        assert (detail["examined"], detail["kept_same_tick"], detail["deleted"]) == (5, 2, 3)
        assert detail["deleted_by_reason"] == {
            "never_recorded": 1,
            "before_first_recording": 1,
            "after_a_recording": 1,
        }, detail
        assert detail["deleted_linked"] == 2, detail
        _migrate_schema(conn)
        assert {row[0] for row in conn.execute(everything).fetchall()} == set(after)
        assert restore_refusal_role_edges(conn=conn) == {"restored": 3, "of": 3}
        _migrate_schema(conn)
        assert {row[0]: row for row in conn.execute(everything).fetchall()} == before
    finally:
        conn.close()


def _selftest_resolve_db_path() -> None:
    """Explicit path, ORCH_FEEDBACK_DB, ORCH_LOCAL_RUNTIME, state_dir, then DB_PATH — in that order.

    Deliberate-break→revert (2026-10-17): temporarily forcing the ORCH_FEEDBACK_DB arm ahead of an
    explicit path fails this case with AssertionError naming the winner; restoring the real
    precedence order makes the case pass again.
    """
    import tempfile

    global DB_PATH
    saved = {
        key: os.environ.get(key)
        for key in (DB_PATH_ENV, "ORCH_LOCAL_RUNTIME", "ORCH_STATE_DIR", "HOME")
    }
    previous_default = DB_PATH
    try:
        root = Path(tempfile.mkdtemp(prefix="feedback-resolve-db-"))
        explicit = root / "explicit.db"
        env_db = root / "env.db"
        runtime = root / "runtime"
        state = root / "state"
        default = root / "default.db"
        DB_PATH = default
        for key in (DB_PATH_ENV, "ORCH_LOCAL_RUNTIME", "ORCH_STATE_DIR"):
            os.environ.pop(key, None)

        assert resolve_db_path() == default.resolve()
        assert (
            resolve_db_path(state_dir=state) == (state / "feedback" / "orchestrator.db").resolve()
        )
        os.environ["ORCH_STATE_DIR"] = str(state)
        assert resolve_db_path() == (state / "feedback" / "orchestrator.db").resolve()
        os.environ["ORCH_LOCAL_RUNTIME"] = str(runtime)
        assert (
            resolve_db_path(state_dir=state) == (runtime / "feedback" / "orchestrator.db").resolve()
        )
        os.environ[DB_PATH_ENV] = str(env_db)
        assert resolve_db_path(state_dir=state) == env_db.resolve()
        assert resolve_db_path(explicit, state) == explicit.resolve()
        os.environ.pop(DB_PATH_ENV)
        os.environ.pop("ORCH_LOCAL_RUNTIME")
        import runpy

        isolated = runpy.run_path(__file__)
        writer = isolated["_conn"]()
        try:
            writer.execute("INSERT INTO route_weights (version) VALUES (73)")
            writer.commit()
            assert Path(writer.execute("PRAGMA database_list").fetchone()[2]) == resolve_db_path()
        finally:
            writer.close()
        assert isolated["DB_PATH"] == resolve_db_path(), "state-only learner/reader split"
        os.environ["HOME"] = str(root)
        os.environ[DB_PATH_ENV] = "~/private/orchestrator.db"
        isolated = runpy.run_path(__file__)
        assert isolated["DB_PATH"] == root / "private" / "orchestrator.db", "literal tilde DB"
        # Reader canonicalization may spell the same /tmp store as /private/tmp.
        assert isolated["DB_PATH"].resolve() == resolve_db_path(), "tilde learner/reader split"
    finally:
        DB_PATH = previous_default
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def _selftest_closure_timestamp() -> None:
    with _conn() as conn:
        conn.execute("SAVEPOINT closure_timestamp_fixture")
        try:
            for run_id in ("supervisor-close:selftest-time", "ordinary-selftest-time"):
                _record_outcome_in_conn(conn, run_id, durability="durable", propagate_lineage=False)
                conn.execute(
                    "UPDATE outcomes SET durability_checked_ts=1 WHERE run_id=?", (run_id,)
                )
                _record_outcome_in_conn(conn, run_id, durability="durable", propagate_lineage=False)
                stamp = conn.execute(
                    "SELECT durability_checked_ts FROM outcomes WHERE run_id=?", (run_id,)
                ).fetchone()[0]
                assert (stamp == 1) if run_id.startswith("supervisor-close:") else (stamp > 1)
        finally:
            conn.execute("ROLLBACK TO closure_timestamp_fixture")
            conn.execute("RELEASE closure_timestamp_fixture")


def _selftest():
    import tempfile

    import env_prereq  # imported here: this module is env_prereq's own dep

    tmp = tempfile.mkdtemp(prefix="feedback-selftest-")
    gaps: list[str] = []
    global DB_PATH
    DB_PATH = Path(tmp) / "t.db"
    try:
        legacy = sqlite3.connect(":memory:")
        try:
            legacy.execute("CREATE TABLE runs (run_id TEXT PRIMARY KEY, ts INTEGER, source TEXT)")
            legacy.execute("CREATE TABLE outcomes (run_id TEXT PRIMARY KEY)")
            legacy.execute(
                "INSERT INTO runs (run_id, ts, source) VALUES ('old-keepalive', 1, 'keepalive')"
            )
            legacy.execute(
                "INSERT INTO runs (run_id, ts, source) VALUES ('old-router', 2, 'orchestrator_remote')"
            )
            _migrate_schema(legacy)
            migrated = dict(
                legacy.execute("SELECT run_id, assignment FROM runs ORDER BY run_id").fetchall()
            )
            assert migrated == {
                "old-keepalive": "assigned",
                "old-router": "experimental",
            }, migrated
            before = [row[1] for row in legacy.execute("PRAGMA table_info(runs)").fetchall()].count(
                "assignment"
            )
            before_work_type = [
                row[1] for row in legacy.execute("PRAGMA table_info(runs)").fetchall()
            ].count("work_type")
            before_role_name = [
                row[1] for row in legacy.execute("PRAGMA table_info(runs)").fetchall()
            ].count("role_name")
            before_routing_metadata = [
                row[1] for row in legacy.execute("PRAGMA table_info(runs)").fetchall()
            ].count("routing_metadata")
            before_influenced = [
                row[1] for row in legacy.execute("PRAGMA table_info(outcomes)").fetchall()
            ].count("influenced_by_run_id")
            _migrate_schema(legacy)
            after = [row[1] for row in legacy.execute("PRAGMA table_info(runs)").fetchall()].count(
                "assignment"
            )
            after_work_type = [
                row[1] for row in legacy.execute("PRAGMA table_info(runs)").fetchall()
            ].count("work_type")
            after_role_name = [
                row[1] for row in legacy.execute("PRAGMA table_info(runs)").fetchall()
            ].count("role_name")
            after_routing_metadata = [
                row[1] for row in legacy.execute("PRAGMA table_info(runs)").fetchall()
            ].count("routing_metadata")
            after_influenced = [
                row[1] for row in legacy.execute("PRAGMA table_info(outcomes)").fetchall()
            ].count("influenced_by_run_id")
            assert before == 1 and after == 1, (before, after)
            assert before_work_type == 1 and after_work_type == 1, (
                before_work_type,
                after_work_type,
            )
            assert before_role_name == 1 and after_role_name == 1, (
                before_role_name,
                after_role_name,
            )
            assert before_routing_metadata == 1 and after_routing_metadata == 1, (
                before_routing_metadata,
                after_routing_metadata,
            )
            assert before_influenced == 1 and after_influenced == 1, (
                before_influenced,
                after_influenced,
            )
        finally:
            legacy.close()
        _selftest_closure_timestamp()
        _selftest_resolve_db_path()
        _selftest_agent_switches_utc()
        _selftest_refusal_role_edges()
        _selftest_rejected_role_capability_edges()
        _selftest_offload_subjects()

        priors = {"implement": {"claude": 0.7, "cursor": 0.5}}
        # No data yet -> relearn yields the PRIOR (posterior == prior).
        v0 = relearn(priors)
        w0 = {x["agent"]: x for x in current_weights("implement", v0)}
        assert abs(w0["claude"]["posterior"] - 0.7) < 1e-9 and w0["claude"]["n_obs"] == 0, w0

        # Feed evidence that contradicts the prior: cursor succeeds durably + cheap; claude reverts.
        for i in range(12):
            rid = f"r{i}"
            record_run(rid, f"o/r#{i}", "implement", "cursor" if i % 2 else "claude")
            if i % 2:  # cursor: durable success, cheap
                record_outcome(rid, adjudicated_verdict="PASS", merged=True, durability="durable")
                record_cost(rid, cost_usd=1.0, source="ccusage")
            else:  # claude: merged but reverted later (durability catches the verdict-miss)
                record_outcome(rid, adjudicated_verdict="PASS", merged=True, durability="reverted")
                record_cost(rid, cost_usd=5.0, source="ccusage")
        v1 = relearn(priors)
        w1 = {x["agent"]: x for x in current_weights("implement", v1)}
        # cursor's posterior should rise toward its durable-success; claude's should fall (reverts).
        assert w1["cursor"]["posterior"] > w1["claude"]["posterior"], w1
        # and the learned order now puts cursor first DESPITE the prior favoring claude — evidence won.
        assert current_weights("implement", v1)[0]["agent"] == "cursor", current_weights(
            "implement", v1
        )

        # F1 regression (2026-07-03 audit): a MISSING cost must not beat a MEASURED one. Two agents
        # with IDENTICAL outcomes; only one has cost rows. The old formula scored the unmeasured
        # agent at its raw posterior (missing == free) and divided the measured one — here they must
        # come out identical (the unmeasured cell is imputed from the global median, which equals the
        # measured cell's cps in this two-agent setup), with provenance recorded in the rationale.
        for i in range(6):
            for imp_agent in ("paid", "dark"):
                rid = f"imp-{imp_agent}-{i}"
                record_run(rid, f"o/imp#{imp_agent}{i}", "imputetest", imp_agent)
                record_outcome(rid, adjudicated_verdict="PASS", merged=True, durability="durable")
                if imp_agent == "paid":
                    record_cost(rid, cost_usd=2.0, source="ccusage")
        vi = relearn({"imputetest": {"paid": 0.5, "dark": 0.5}})
        wi = {x["agent"]: x for x in current_weights("imputetest", vi)}
        assert abs(wi["paid"]["score"] - wi["dark"]["score"]) < 1e-9, wi
        with _conn() as c:
            srcs = dict(
                c.execute(
                    "SELECT agent, rationale FROM route_weights WHERE version=? AND task_type='imputetest'",
                    (vi,),
                ).fetchall()
            )
        assert "cps_src=measured" in srcs["paid"], srcs
        assert "cps_src=global_median" in srcs["dark"], srcs

        # Verifier failures override plausible merge/durability labels so hollow tests do not train as success.
        record_run("hollow", "o/r#hollow", "verifytest", "cursor")
        record_outcome(
            "hollow",
            verifier_verdict="FAIL_HOLLOW",
            adjudicated_verdict="PASS",
            merged=True,
            durability="durable",
        )
        vh = relearn({"verifytest": {"cursor": 0.5}})
        hollow_weight = current_weights("verifytest", vh)[0]
        assert hollow_weight["n_obs"] == 1 and hollow_weight["posterior"] < 0.5, hollow_weight

        record_run("runtime-ac-fail", "o/r#runtime-ac", "verifytest", "cursor")
        record_outcome(
            "runtime-ac-fail",
            verifier_verdict="FAIL_RUNTIME_AC",
            adjudicated_verdict="PASS",
            merged=True,
            durability="durable",
        )
        vr = relearn({"verifytest": {"cursor": 0.5}})
        runtime_weight = current_weights("verifytest", vr)[0]
        assert runtime_weight["n_obs"] == 2 and runtime_weight["posterior"] < 0.5, runtime_weight
        record_run("older-target", "o/r#target", "implement", "cursor", mode="remote", ts=100)
        record_run("newer-target", "o/r#target", "implement", "codex", mode="remote", ts=200)
        record_run("local-target", "o/r#target", "implement", "vibe", mode="local", ts=300)
        assert latest_run_id_for_target("o/r#target") == "local-target"
        assert latest_run_id_for_target("o/r#target", mode="remote") == "newer-target"
        assert [
            (run["run_id"], run["source"], run["has_outcome"])
            for run in runs_for_target("o/r#target", mode="remote")
        ] == [
            ("newer-target", "orchestrator_remote", False),
            ("older-target", "orchestrator_remote", False),
        ]
        with _conn() as c:
            sources = {
                rid: (source, assignment)
                for rid, source, assignment in c.execute(
                    "SELECT run_id, source, assignment FROM runs WHERE run_id IN "
                    "('older-target','newer-target','local-target')"
                ).fetchall()
            }
        assert sources == {
            "older-target": ("orchestrator_remote", "experimental"),
            "newer-target": ("orchestrator_remote", "experimental"),
            "local-target": ("orchestrator_local", "experimental"),
        }, sources
        record_run("work-type-run", "o/r#work-type", "implement", "codex", work_type="sync")
        record_run("work-type-run", "o/r#work-type", "implement", "codex", mode="remote")
        with _conn() as c:
            work_type_row = c.execute(
                "SELECT work_type, mode FROM runs WHERE run_id='work-type-run'"
            ).fetchone()
        assert work_type_row == ("sync", "remote"), work_type_row
        record_run(
            "routing-meta-run",
            "o/r#routing-meta",
            "implement",
            "codex",
            routing_metadata={
                "source": "router_assignment",
                "exploration": True,
                "exploration_mode": "thompson-hybrid",
            },
        )
        record_run("routing-meta-run", "o/r#routing-meta", "implement", "codex", mode="local")
        with _conn() as c:
            assignment, routing_metadata = c.execute(
                "SELECT assignment, routing_metadata FROM runs WHERE run_id='routing-meta-run'"
            ).fetchone()
        assert assignment == "experimental", assignment
        decoded_routing = json.loads(routing_metadata)
        assert decoded_routing["exploration"] is True, decoded_routing
        assert decoded_routing["exploration_mode"] == "thompson-hybrid", decoded_routing

        # late-arriving durability update patches an existing outcome (days-later sweep)
        record_run("late", "o/r#99", "implement", "vibe")
        record_outcome("late", adjudicated_verdict="PASS")
        record_outcome("late", durability="reverted")  # patch, not clobber
        with _conn() as c:
            d, a = c.execute(
                "SELECT durability, adjudicated_verdict FROM outcomes WHERE run_id='late'"
            ).fetchone()
        assert d == "reverted" and a == "PASS", (d, a)

        # A/B/C/D cross-eval matrix + human calibration round-trip
        record_evaluation("exp1", "codex", "claude", 0.9, rank=1)
        record_human_calibration("exp1", "codex-best", "matches my goal")
        record_execution_trace(
            "trace-run",
            trace_id="tr-1",
            trace_url="https://smith.langchain.com/r/tr-1",
            provider="openai",
            model="gpt-test",
            operation="verify",
            status="success",
            latency_s=1.2,
            cost_usd=0.04,
            raw_ref="fixture.ndjson:1",
        )
        with _conn() as c:
            trace = c.execute(
                "SELECT trace_id, latency_s, cost_usd FROM execution_traces "
                "WHERE run_id='trace-run'"
            ).fetchone()
        assert trace == ("tr-1", 1.2, 0.04), trace
        record_execution_trace("trace-before-run", model="trace-model", operation="dispatch")
        record_run("trace-before-run", "o/r#trace", "implement", "codex")
        record_run("trace-before-run", "o/r#trace", "implement", "codex", mode="remote")
        record_run("direct-model", "o/r#direct", "implement", "claude", model="claude-test")
        with _conn() as c:
            reconciled = c.execute(
                "SELECT model, mode FROM runs WHERE run_id='trace-before-run'"
            ).fetchone()
            direct_model = c.execute(
                "SELECT model FROM runs WHERE run_id='direct-model'"
            ).fetchone()[0]
        assert reconciled == (None, "remote") and direct_model == "claude-test", (
            reconciled,
            direct_model,
        )

        # test_evaluator_trace_cannot_resolve_worker_model: exact worker identity is causal,
        # not "the latest model seen near this run". Both judge models remain retained.
        record_run("evaluator-contamination", "o/r#judge", "implement", "codex")
        record_execution_trace(
            "evaluator-contamination",
            trace_id="judge-claude",
            provider="anthropic",
            model="claude-sonnet-4-6",
            operation="evaluate_pr_compare",
            status="success",
        )
        record_execution_trace(
            "evaluator-contamination",
            trace_id="judge-gpt",
            provider="openai",
            model="gpt-5.6",
            operation="evaluate_pr_compare",
            status="success",
        )
        assert (
            resolved_worker_model_for_run("evaluator-contamination") is None
        ), "evaluator trace resolved worker model"
        with _conn() as c:
            roles = c.execute(
                "SELECT DISTINCT operation_role FROM execution_attempts "
                "WHERE run_id='evaluator-contamination'"
            ).fetchall()
            legacy_model = c.execute(
                "SELECT model FROM runs WHERE run_id='evaluator-contamination'"
            ).fetchone()[0]
        assert roles == [("evaluator",)] and legacy_model is None, (roles, legacy_model)

        # Conservative migration smoke: preserve runs/traces, classify known evaluator
        # operation, and report the legacy model collision without destructive relabeling.
        record_run(
            "legacy-contaminated",
            "o/r#legacy",
            "implement",
            "codex",
            model="claude-sonnet-4-6",
        )
        with _conn() as c:
            c.execute(
                "INSERT INTO execution_traces VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "legacy:judge",
                    "legacy-contaminated",
                    "legacy-judge",
                    None,
                    "anthropic",
                    "claude-sonnet-4-6",
                    "evaluate_pr_compare",
                    "success",
                    1.0,
                    0.1,
                    "legacy",
                    "legacy.ndjson:1",
                    int(time.time()),
                ),
            )
        migration_preview = migrate_legacy_execution_attempts(apply=False)
        assert migration_preview["legacy_trace_rows_examined"] == 1, migration_preview
        migration = migrate_legacy_execution_attempts(apply=True)
        assert migration["classified_non_worker"] == 1, migration
        assert migration["legacy_worker_nonworker_model_collision_runs"] == 1, migration
        assert migration["legacy_rows_preserved"] is True, migration
        assert resolved_worker_model_for_run("legacy-contaminated") is None

        # GROWTH: evidence-gap -> proposal -> register -> influence -> prune
        for _ in range(3):
            record_evidence_gap("expX", "claude", "need test-execution output to judge correctness")
        props = propose_evidence_changes(min_recurrence=3)
        assert any("test-execution" in p["gap"] for p in props), props  # recurring gap proposed
        record_evidence_type("test_run_output", "evaluators repeatedly lacked it")
        bump_evidence_influence("test_run_output")  # it got cited -> survives
        assert active_evidence_types()[0]["name"] == "test_run_output", active_evidence_types()
        normalized = normalize_evidence_type_citations(
            [
                " test_run_output ",
                {"name": "test_run_output"},
                {"type": "unknown_field"},
            ]
        )
        assert normalized == ["test_run_output", "unknown_field"], normalized
        cited = record_evidence_type_citations(
            ["test_run_output", "unknown_field", "test_run_output"]
        )
        assert cited == ["test_run_output"], cited
        record_evidence_type("unused_field", "speculative")
        retired = prune_dead_evidence(min_influence=1)
        assert "unused_field" in retired and "test_run_output" not in retired, retired

        # Schema-migration approval: preview first, recurrence-gated apply, gap status update.
        gap_text = "need stderr capture to judge failures"
        for _ in range(3):
            record_evidence_gap("expY", "judge-b", gap_text)
        preview = approve_evidence_type(
            "stderr_capture", gap_text, min_recurrence=3, window_days=120, apply=False
        )
        assert (
            preview["eligible"] and not preview["applied"] and preview["gaps_marked"] == 0
        ), preview
        assert preview["evidence_type_status"] == "new", preview
        applied = approve_evidence_type(
            "stderr_capture",
            gap_text,
            rationale="fixture approval",
            min_recurrence=3,
            apply=True,
        )
        assert applied["applied"] and applied["gaps_marked"] == 3, applied
        assert applied["evidence_type_status"] == "active", applied
        with _conn() as c:
            open_left = c.execute(
                "SELECT COUNT(*) FROM evidence_gaps WHERE gap=? AND status='open'",
                (gap_text,),
            ).fetchone()[0]
            approved = c.execute(
                "SELECT COUNT(*) FROM evidence_gaps WHERE gap=? AND status='approved'",
                (gap_text,),
            ).fetchone()[0]
            et_status = c.execute(
                "SELECT status FROM evidence_types WHERE name='stderr_capture'"
            ).fetchone()[0]
        assert open_left == 0 and approved == 3 and et_status == "active", (
            open_left,
            approved,
            et_status,
        )
        with _conn() as c:
            c.execute("UPDATE evidence_types SET status='retired' WHERE name='stderr_capture'")
        record_evidence_gap("expZ", "judge-c", gap_text)
        reactivated = approve_evidence_type(
            "stderr_capture",
            gap_text,
            rationale="bring back",
            min_recurrence=1,
            apply=True,
        )
        assert reactivated["evidence_type_status"] == "reactivated", reactivated
        assert reactivated["gaps_marked"] == 1, reactivated
        blocked = approve_evidence_type(
            "blocked_type", "nonexistent gap", min_recurrence=3, apply=True
        )
        assert not blocked["applied"] and not blocked["eligible"], blocked

        # QUALITY-MAGNITUDE learner: continuous scores, free-agent effort reward.
        for i in range(3):
            record_run(f"q_cur_{i}", "o/r", "implement", "cursor", experiment_id=f"E{i}")
            record_run(f"q_cod_{i}", "o/r", "implement", "codex", experiment_id=f"E{i}")
            record_evaluation(f"E{i}", "cursor", f"j{i}", 8.5)  # cursor consistently rated higher
            record_evaluation(f"E{i}", "codex", f"j{i}", 7.0)
        record_cost("q_cur_0", cost_usd=0.0)  # cursor free
        record_cost("q_cod_0", cost_usd=2.0)  # codex metered
        qv = relearn_quality({"implement": {"cursor": 0.5, "codex": 0.5}})
        qw = {x["agent"]: x for x in current_weights("implement", qv)}
        assert (
            qw["cursor"]["posterior"] > qw["codex"]["posterior"]
        ), qw  # magnitude preserved (8.5>7.0)
        assert (
            current_weights("implement", qv)[0]["agent"] == "cursor"
        ), "free+best ranks first, no div0"
        for agent, tokens, latency in (
            ("lean", 10_000, 10.0),
            ("heavy", 20_000_000, 600.0),
        ):
            rid = f"effort_{agent}"
            record_run(rid, "o/r#effort", "effortlearn", agent, experiment_id=f"EFF-{agent}")
            record_evaluation(f"EFF-{agent}", agent, "judge", 8.0)
            record_cost(rid, tokens_in=tokens, latency_s=latency)
        effort_v = relearn_quality({"effortlearn": {"lean": 0.5, "heavy": 0.5}})
        effort_w = {x["agent"]: x for x in current_weights("effortlearn", effort_v)}
        assert effort_w["lean"]["posterior"] == effort_w["heavy"]["posterior"], effort_w
        assert effort_w["lean"]["score"] > effort_w["heavy"]["score"], effort_w
        with _conn() as c:
            heavy_reason = c.execute(
                "SELECT rationale FROM route_weights WHERE version=? AND task_type='effortlearn' "
                "AND agent='heavy'",
                (effort_v,),
            ).fetchone()[0]
        assert (
            "mean_tokens=20000000" in heavy_reason and "mean_latency_s=600.0" in heavy_reason
        ), heavy_reason
        record_run("telemetry_only", "o/r#telemetry", "coldtelemetry", "agent_t")
        record_cost(
            "telemetry_only",
            tokens_in=50_000_000,
            latency_s=3600.0,
            cost_usd=10.0,
            source="ccusage",
        )
        cold_v = relearn_quality({"coldtelemetry": {"agent_t": 0.5}})
        cold_w = current_weights("coldtelemetry", cold_v)[0]
        assert (
            cold_w["n_obs"] == 0 and cold_w["posterior"] == 0.5 and cold_w["score"] == 0.5
        ), cold_w

        # F1 regression for the LIVE learner (2026-07-03 audit): silence must not earn the best
        # effort multiplier. Identical evaluations; only 'qpaid' has effort telemetry — 'qdark'
        # must be imputed to the same penalty, not scored penalty-free.
        for qa in ("qpaid", "qdark"):
            record_run(f"qi_{qa}", "o/r#qi", "qimpute", qa, experiment_id=f"QI-{qa}")
            record_evaluation(f"QI-{qa}", qa, "judge", 8.0)
        record_cost(
            "qi_qpaid", cost_usd=3.0, tokens_in=1_000_000, latency_s=120.0, source="ccusage"
        )
        qi_v = relearn_quality({"qimpute": {"qpaid": 0.5, "qdark": 0.5}})
        qi_w = {x["agent"]: x for x in current_weights("qimpute", qi_v)}
        assert abs(qi_w["qpaid"]["score"] - qi_w["qdark"]["score"]) < 1e-9, qi_w
        with _conn() as c:
            qi_srcs = dict(
                c.execute(
                    "SELECT agent, rationale FROM route_weights WHERE version=? AND task_type='qimpute'",
                    (qi_v,),
                ).fetchall()
            )
        assert "effort_src=mmm" in qi_srcs["qpaid"], qi_srcs
        # imputed from the measured cells of its OWN row (r), the nearest pool (2026-09-22)
        assert "effort_src=rrr" in qi_srcs["qdark"], qi_srcs

        # 16a recency-decay regression: identical outcome COUNTS, opposite ORDER — the agent whose
        # success is FRESH must out-rank the one whose success is STALE; with decay disabled
        # (ORCH_RELEARN_HALF_LIFE_DAYS=0) they must tie (the pre-16a behavior).
        dk_now = int(time.time())
        dk_old = dk_now - 60 * 86400
        for dk_agent, succ_ts, fail_ts in (
            ("fresh_win", dk_now, dk_old),
            ("stale_win", dk_old, dk_now),
        ):
            record_run(f"dk_{dk_agent}_s", "o/r#dk", "decaytest", dk_agent, ts=succ_ts)
            record_outcome(
                f"dk_{dk_agent}_s", adjudicated_verdict="PASS", merged=True, durability="durable"
            )
            record_run(f"dk_{dk_agent}_f", "o/r#dk", "decaytest", dk_agent, ts=fail_ts)
            record_outcome(
                f"dk_{dk_agent}_f", adjudicated_verdict="FAIL", merged=False, durability="abandoned"
            )
        dk_priors = {"decaytest": {"fresh_win": 0.5, "stale_win": 0.5}}
        dk_v = relearn_quality(dk_priors)
        dk_w = {x["agent"]: x for x in current_weights("decaytest", dk_v)}
        assert dk_w["fresh_win"]["posterior"] > dk_w["stale_win"]["posterior"], dk_w
        os.environ["ORCH_RELEARN_HALF_LIFE_DAYS"] = "0"
        try:
            dk_v0 = relearn_quality(dk_priors)
        finally:
            del os.environ["ORCH_RELEARN_HALF_LIFE_DAYS"]
        dk_w0 = {x["agent"]: x for x in current_weights("decaytest", dk_v0)}
        assert abs(dk_w0["fresh_win"]["posterior"] - dk_w0["stale_win"]["posterior"]) < 1e-9, dk_w0

        # item 9 two-tier enum: an abandoned outcome classified transient_infra must NOT lower
        # the posterior (the agent was killed by the environment, not out-coded); an identical
        # unclassified abandonment must. Merged rows refuse classification.
        for ti_agent in ("sturdy", "unlucky"):
            for i in range(2):
                rid = f"ti_{ti_agent}_ok{i}"
                record_run(rid, f"o/ti#{ti_agent}{i}", "infratest", ti_agent)
                record_outcome(rid, adjudicated_verdict="PASS", merged=True, durability="durable")
            rid_f = f"ti_{ti_agent}_fail"
            record_run(rid_f, f"o/ti#{ti_agent}f", "infratest", ti_agent)
            record_outcome(rid_f, adjudicated_verdict="FAIL", merged=False, durability="abandoned")
        assert mark_transient_infra("ti_unlucky_fail", reason="marker rc=137") is True
        assert mark_transient_infra("ti_unlucky_fail") is False  # idempotent
        assert mark_transient_infra("ti_sturdy_ok0") is False  # merged rows refuse

        # AN EDGE WITH NO TARGET ENVELOPE MUST RAISE UNLESS THE CALLER DECLARES IT. 296 orphan edges
        # accumulated silently because this writer inserted them while its sibling
        # `record_capability_consumption` raised on the identical condition -- and 202 arrived in ONE
        # backfill that reported plain success. Both directions asserted: a leaking guard would stop
        # every role proposal recording, which is the more expensive failure.
        with _conn() as _c:
            # A run written WITHOUT a completion event -- `record_run` emits one, so it cannot be
            # used here; the whole point is a target that has no envelope to point at.
            _c.execute(
                "INSERT OR IGNORE INTO runs (run_id,ts,target,task_type,agent) "
                "VALUES ('orphan-probe',0,'o/r#1','implement','codex')"
            )
            try:
                _record_influence_edge_in_conn(
                    _c,
                    target_run_id="orphan-probe",
                    influence_type="role",
                    influence_id="role:probe",
                    accepted=True,
                )
                raise AssertionError("an unlinked edge must not be insertable by default")
            except ValueError as exc:
                assert "no completion event" in str(exc), exc
            _ok = _record_influence_edge_in_conn(
                _c,
                target_run_id="orphan-probe",
                influence_type="role",
                influence_id="role:probe",
                accepted=True,
                allow_unlinked=True,
            )
            assert _ok["edge_id"].startswith("edge:"), _ok
            # Clean up: a later assertion in this selftest checks the fixture holds ZERO orphan
            # edges, and that check is worth more than this one's leftovers.
            _c.execute("DELETE FROM influence_edges WHERE edge_id=?", (_ok["edge_id"],))
            _c.execute("DELETE FROM runs WHERE run_id='orphan-probe'")
        ti_v = relearn_quality({"infratest": {"sturdy": 0.5, "unlucky": 0.5}})
        ti_w = {x["agent"]: x for x in current_weights("infratest", ti_v)}
        assert ti_w["unlucky"]["posterior"] > ti_w["sturdy"]["posterior"], ti_w
        assert ti_w["unlucky"]["n_obs"] == 2 and ti_w["sturdy"]["n_obs"] == 3, ti_w
        ti_legacy = relearn({"infratest": {"sturdy": 0.5, "unlucky": 0.5}})
        ti_lw = {x["agent"]: x for x in current_weights("infratest", ti_legacy)}
        assert ti_lw["unlucky"]["posterior"] > ti_lw["sturdy"]["posterior"], ti_lw

        # 16g Bradley-Terry: consistent duel outcomes rank A>B>C; sparse data refuses (ready=False)
        # and the task_type filter scopes correctly.
        for i in range(3):
            for impl in ("bt_a", "bt_b", "bt_c"):
                record_run(f"bt_{impl}_{i}", "o/bt", "btduel", impl, experiment_id=f"BT{i}")
            for judge in ("j1", "j2"):
                record_evaluation(f"BT{i}", "bt_a", judge, 9.0)
                record_evaluation(f"BT{i}", "bt_b", judge, 6.0)
                record_evaluation(f"BT{i}", "bt_c", judge, 3.0)
        bt = bt_strengths(task_type="btduel")
        assert bt["ready"] and bt["comparisons"] == 18, bt
        s = bt["strengths"]
        assert s["bt_a"] > s["bt_b"] > s["bt_c"], s
        assert bt_strengths(task_type="btduel", min_comparisons=99)["ready"] is False
        assert bt_strengths(task_type="no-such-type")["ready"] is False

        # 16f resume tokens: roundtrip + paste-ready command; unknown kinds keep the raw token.
        record_resume_token("rt-1", "claude", "claude_session", "abc-123", cwd="/tmp/w")
        rh = resume_hint("rt-1")
        assert rh and rh["command"] == "claude --resume abc-123" and rh["cwd"] == "/tmp/w", rh
        record_resume_token("rt-2", "vibe", "vibe_unknown", "tok")
        assert resume_hint("rt-2")["command"] is None
        assert resume_hint("rt-none") is None

        # 16h owner questions: record→dedupe-while-open→answer→decision; expiry ratifies default.
        q1 = record_owner_question(
            "Keep CSV export default ON?", "yes, keep ON", repo="o/r", expires_days=7
        )
        assert q1["status"] == "open" and not q1["deduped"], q1
        q1b = record_owner_question("Keep CSV export default ON?", "different default", repo="o/r")
        assert q1b["deduped"] and q1b["question_id"] == q1["question_id"], q1b
        assert len(open_owner_questions()) == 1
        assert answer_owner_question(q1["question_id"], "no, make it opt-in") is True
        assert answer_owner_question(q1["question_id"], "again") is False  # idempotent
        dec = owner_decisions_for(repo="o/r")
        assert (
            dec and dec[0]["decision"] == "no, make it opt-in" and dec[0]["source"] == "owner"
        ), dec
        record_owner_question(
            "Drop legacy endpoint?", "keep it for now", repo="o/r", expires_days=-1
        )
        assert expire_owner_questions() == 1
        dec2 = owner_decisions_for(repo="o/r", limit=5)
        assert any(
            d["decision"] == "keep it for now" and d["source"] == "default_ratified" for d in dec2
        ), dec2
        assert not open_owner_questions(), "expiry must leave no open backlog"
        # Cross-repo isolation: an answered question in o/r must not auto-answer a later open
        # question with identical normalised text in o/r2.
        q_other_repo = record_owner_question(
            "  keep   csv export default on? ", "yes, keep ON", repo="o/r2", expires_days=7
        )
        assert q_other_repo["status"] == "open" and not q_other_repo["deduped"], q_other_repo
        sess_other = owner_questions_for_session()
        assert [r["question_id"] for r in sess_other["selected"]] == [
            q_other_repo["question_id"]
        ], sess_other
        assert not owner_decisions_for(repo="o/r2"), "must not inherit o/r answer into o/r2"
        assert owner_question_reachable(repo="o/r", target="o/r#1")
        assert not owner_question_reachable(repo=None, target="offload:/tmp")
        unreachable = record_owner_question(
            "Keep offload-only question?", "default", target="offload:/x", deliverable=False
        )
        assert unreachable["status"] == "informational", unreachable
        try:
            record_owner_question("test_value", "default", repo="o/r")
        except ValueError:
            pass
        else:
            raise AssertionError("single-token question without spaces must raise ValueError")

        shown_at = int(time.time())
        record_owner_question_events([q1["question_id"]], "surfaced", "trial-first", ts=shown_at)
        record_owner_question_events([q1["question_id"]], "surfaced", "trial-repeat", ts=shown_at)
        shown_pass = owner_question_shown_pass(shown_at)
        assert shown_pass["shown"] == 2 and shown_pass["repeats_shown"] == 1, shown_pass

        # Quality learner folds in production-only outcomes without requiring cross-evaluations.
        for i in range(3):
            record_run(
                f"eval_a_{i}",
                "o/r#eval",
                "prodlearn",
                "agent_a",
                experiment_id=f"EA{i}",
            )
            record_run(
                f"eval_b_{i}",
                "o/r#eval",
                "prodlearn",
                "agent_b",
                experiment_id=f"EB{i}",
            )
            record_evaluation(f"EA{i}", "agent_a", f"judge-a-{i}", 9.0)
            record_evaluation(f"EB{i}", "agent_b", f"judge-b-{i}", 5.0)
        eval_only = relearn_quality({"prodlearn": {"agent_a": 0.6, "agent_b": 0.5}})
        assert current_weights("prodlearn", eval_only)[0]["agent"] == "agent_a"
        for i in range(10):
            rid_a = f"prod_a_{i}"
            rid_b = f"prod_b_{i}"
            record_run(rid_a, "o/r#prod", "prodlearn", "agent_a")
            record_run(rid_b, "o/r#prod", "prodlearn", "agent_b")
            record_outcome(rid_a, adjudicated_verdict="PASS", merged=True, durability="reverted")
            record_outcome(rid_b, adjudicated_verdict="PASS", merged=True, durability="durable")
        blended = relearn_quality({"prodlearn": {"agent_a": 0.6, "agent_b": 0.5}})
        blended_weights = {x["agent"]: x for x in current_weights("prodlearn", blended)}
        assert blended_weights["agent_b"]["n_obs"] == 13, blended_weights
        assert (
            blended_weights["agent_b"]["posterior"] > blended_weights["agent_a"]["posterior"]
        ), blended_weights
        assert current_weights("prodlearn", blended)[0]["agent"] == "agent_b", blended_weights

        # Fleet (assigned) keepalive observations COUNT since 2026-09-21, under the detection floor;
        # ORCH_RELEARN_FLEET_ROWS=0 restores the experimental-only population.
        assign_priors = {"assignlearn": {"agentX": 0.4, "agentY": 0.4}}
        for i in range(4):
            rid = f"assign_exp_x_{i}"
            record_run(rid, "o/r#assign", "assignlearn", "agentX", mode="remote")
            record_outcome(rid, adjudicated_verdict="PASS", merged=True, durability="durable")
        assign_v0 = relearn_quality(assign_priors)
        assign_w0 = {x["agent"]: x for x in current_weights("assignlearn", assign_v0)}
        assert (
            assign_w0["agentX"]["posterior"] > 0.4 and assign_w0["agentX"]["n_obs"] == 4
        ), assign_w0
        assert (
            assign_w0["agentY"]["posterior"] == 0.4 and assign_w0["agentY"]["n_obs"] == 0
        ), assign_w0
        for i in range(12):
            rid = f"keepalive:o/r#assign-{i}:agentY"
            record_run(
                rid,
                "o/r#assign",
                "assignlearn",
                "agentY",
                mode="remote",
                source="keepalive",
                assignment="assigned",
            )
            record_outcome(rid, adjudicated_verdict="PASS", merged=True, durability="durable")
            record_cost(rid, cost_usd=99.0, source="ccusage")
        assign_v1 = relearn_quality(assign_priors)
        assign_w1 = {x["agent"]: x for x in current_weights("assignlearn", assign_v1)}
        assert assign_w1["agentX"]["posterior"] == assign_w0["agentX"]["posterior"], assign_w1
        assert (
            assign_w1["agentY"]["posterior"] > 0.4 and assign_w1["agentY"]["n_obs"] == 12
        ), assign_w1
        os.environ["ORCH_RELEARN_FLEET_ROWS"] = "0"
        try:
            assign_off = {
                x["agent"]: x
                for x in current_weights("assignlearn", relearn_quality(assign_priors))
            }
        finally:
            os.environ.pop("ORCH_RELEARN_FLEET_ROWS", None)
        assert (
            assign_off["agentY"]["posterior"] == 0.4 and assign_off["agentY"]["n_obs"] == 0
        ), assign_off
        with _conn() as c:
            assigned_count = c.execute(
                "SELECT COUNT(*) FROM runs WHERE task_type='assignlearn' AND assignment='assigned'"
            ).fetchone()[0]
        assert assigned_count == 12, assigned_count

        for i in range(5):
            rid = f"keepalive:o/r#none-{i}:none"
            record_run(
                rid,
                "o/r#none",
                "assignlearn",
                "none",
                mode="remote",
                source="keepalive",
                assignment="none",
                work_type="renovate",
            )
            record_outcome(rid, adjudicated_verdict="PASS", merged=True, durability="durable")
            record_cost(rid, cost_usd=77.0, source="ccusage")
        assign_v2 = relearn_quality(assign_priors)
        assign_w2 = {x["agent"]: x for x in current_weights("assignlearn", assign_v2)}
        assert assign_w2["agentX"]["posterior"] == assign_w0["agentX"]["posterior"], assign_w2
        assert assign_w2["agentY"]["n_obs"] == 12, assign_w2  # agent 'none' rows are not agentY's
        assert "none" not in assign_w2, assign_w2

        # Role invocations get their own task_type surface, linked to the downstream run outcome.
        record_role_run(
            "role-good",
            "redirect",
            "o/r#role",
            "cursor",
            backend_run_id="offload:cursor:1",
            action="redirect",
            decision_source="redirect_agent",
            proposal={"action": "redirect"},
            cost_tokens_in=3000,
            cost_tokens_out=200,
        )
        record_run("downstream-good", "o/r#role", "implement", "codex")
        record_outcome(
            "downstream-good",
            adjudicated_verdict="PASS",
            merged=True,
            durability="durable",
        )
        linked = join_role_to_outcome("role-good", "downstream-good", notes="accepted redirect")
        assert (
            linked["linked"] and linked["synced"] and linked["task_type"] == "role:redirect"
        ), linked
        record_role_run("role-bad", "redirect", "o/r#role", "codex", action="redirect")
        record_run("downstream-bad", "o/r#role", "implement", "codex")
        record_outcome(
            "downstream-bad",
            adjudicated_verdict="PASS",
            merged=True,
            durability="reverted",
        )
        join_role_to_outcome("role-bad", "downstream-bad")
        with _conn() as c:
            role_row = c.execute(
                "SELECT task_type, role_name, decomposition FROM runs WHERE run_id='role-good'"
            ).fetchone()
            influenced = c.execute(
                "SELECT influenced_by_run_id FROM outcomes WHERE run_id='downstream-good'"
            ).fetchone()[0]
            role_outcome = c.execute(
                "SELECT durability, notes FROM outcomes WHERE run_id='role-good'"
            ).fetchone()
        assert role_row[0] == "role:redirect" and role_row[1] == "redirect", role_row
        assert json.loads(role_row[2])["cost_tokens_in"] == 3000
        assert json.loads(role_row[2])["imputed"] is False
        assert "offload:cursor:1" in (role_row[2] or ""), role_row
        assert influenced == "role-good", influenced
        assert role_outcome[0] == "durable" and "accepted redirect" in role_outcome[1], role_outcome
        role_v = relearn_quality({"role:redirect": {"cursor": 0.5, "codex": 0.5}})
        role_weights = {x["agent"]: x for x in current_weights("role:redirect", role_v)}
        assert (
            role_weights["cursor"]["posterior"] > role_weights["codex"]["posterior"]
        ), role_weights

        record_role_run("role-pending", "triage", "o/r#pending", "cursor")
        for acting_run in ("acting:1", "acting:2"):
            record_run(
                acting_run,
                "o/r#pending",
                "implement",
                "codex",
                influenced_by_role_run_ids=["role-pending"],
            )
        record_outcome("acting:1", adjudicated_verdict="PASS", merged=True, durability="pending")
        record_outcome("acting:2", merged=True, durability="pending")
        with _conn() as c:
            role_pending = c.execute(
                "SELECT adjudicated_verdict,durability FROM outcomes WHERE run_id='role-pending'"
            ).fetchone()
        assert role_pending == ("PASS", "pending"), role_pending

        record_role_run("role-rejected", "redirect", "o/r#role", "vibe", action="redirect")
        record_run("downstream-rejected", "o/r#role", "implement", "vibe")
        record_outcome(
            "downstream-rejected",
            adjudicated_verdict="PASS",
            merged=True,
            durability="durable",
        )
        rejected = join_role_to_outcome("role-rejected", "downstream-rejected", accepted=False)
        assert rejected["linked"] and not rejected["synced"], rejected
        with _conn() as c:
            no_role_outcome = c.execute(
                "SELECT 1 FROM outcomes WHERE run_id='role-rejected'"
            ).fetchone()
        assert no_role_outcome is None, no_role_outcome

        # Multi-reviewer evaluated runs count once, and their outcome fallback is not double-counted.
        record_run("panel-run", "o/r#panel", "panellearn", "panel_agent", experiment_id="PANEL")
        record_evaluation("PANEL", "panel_agent", "judge-1", 7.0)
        record_evaluation("PANEL", "panel_agent", "judge-2", 8.0)
        record_evaluation("PANEL", "panel_agent", "judge-3", 9.0)
        record_outcome("panel-run", adjudicated_verdict="PASS", merged=True, durability="reverted")
        panel_version = relearn_quality({"panellearn": {"panel_agent": 0.5}})
        panel_weight = current_weights("panellearn", panel_version)[0]
        assert panel_weight["n_obs"] == 1 and panel_weight["posterior"] > 0.5, panel_weight

        # Superseded-model evidence is still used, but carries lower effective weight.
        base_ts = int(time.time()) - 100
        for i in range(4):
            old_rid = f"drift_old_{i}"
            new_rid = f"drift_new_{i}"
            null_rid = f"drift_null_{i}"
            record_run(
                old_rid,
                "o/r#drift",
                "driftlearn",
                "old_agent",
                ts=base_ts + i,
                model="old-model",
            )
            record_execution_attempt(
                old_rid,
                attempt_id=f"worker:{old_rid}",
                operation_role="worker",
                profile_id="codex-old-profile",
                resolved_provider="openai",
                resolved_model="old-model",
                status="success",
            )
            record_run(
                new_rid,
                "o/r#drift",
                "driftlearn",
                "new_agent",
                ts=base_ts + i,
                model="new-model",
            )
            record_execution_attempt(
                new_rid,
                attempt_id=f"worker:{new_rid}",
                operation_role="worker",
                profile_id="codex-new-profile",
                resolved_provider="openai",
                resolved_model="new-model",
                status="success",
            )
            record_run(null_rid, "o/r#drift", "driftlearn", "null_agent", ts=base_ts + i)
            record_outcome(old_rid, adjudicated_verdict="PASS", merged=True, durability="durable")
            record_outcome(new_rid, adjudicated_verdict="PASS", merged=True, durability="durable")
            record_outcome(null_rid, adjudicated_verdict="PASS", merged=True, durability="durable")
        record_run(
            "drift_old_current",
            "o/r#drift",
            "driftlearn",
            "old_agent",
            ts=base_ts + 10,
            model="new-model",
        )
        record_execution_attempt(
            "drift_old_current",
            attempt_id="worker:drift-old-current",
            operation_role="worker",
            profile_id="codex-new-profile",
            resolved_provider="openai",
            resolved_model="new-model",
            status="success",
        )
        record_run(
            "drift_null_current",
            "o/r#drift",
            "driftlearn",
            "null_agent",
            ts=base_ts + 10,
            model="new-model",
        )
        drift_v = relearn_quality(
            {"driftlearn": {"old_agent": 0.5, "new_agent": 0.5, "null_agent": 0.5}}
        )
        drift_w = {x["agent"]: x for x in current_weights("driftlearn", drift_v)}
        assert drift_w["old_agent"]["n_obs"] == 4, drift_w
        assert drift_w["new_agent"]["posterior"] > drift_w["old_agent"]["posterior"], drift_w
        assert (
            abs(drift_w["new_agent"]["posterior"] - drift_w["null_agent"]["posterior"]) < 1e-9
        ), drift_w
        with _conn() as c:
            rationale = c.execute(
                "SELECT rationale FROM route_weights WHERE version=? AND task_type='driftlearn' "
                "AND agent='old_agent'",
                (drift_v,),
            ).fetchone()[0]
        assert "eff_n=2.0" in rationale and "superseded_model_runs=4" in rationale, rationale

        # Issue 7: normal local, remote Keepalive, experiment, role, and skill
        # flows all traverse decision -> attempt -> completion -> outcome -> durability.
        lineage_runs = (
            ("lineage-local", "local", None, "orchestrator_local", "experimental"),
            ("lineage-remote", "remote", None, "keepalive", "assigned"),
            ("lineage-experiment", "full", "lineage-exp", "orchestrator_local", "experimental"),
        )
        for lineage_index, (
            lineage_run,
            lineage_mode,
            lineage_exp,
            lineage_source,
            lineage_assignment,
        ) in enumerate(lineage_runs, start=1):
            record_run(
                lineage_run,
                "owner/repo#lineage",
                "implement",
                "codex",
                mode=lineage_mode,
                experiment_id=lineage_exp,
                source=lineage_source,
                assignment=lineage_assignment,
                pr_number=700 + lineage_index,
            )
            record_execution_attempt(
                lineage_run,
                attempt_id=f"attempt:{lineage_run}",
                operation_role="worker",
                profile_id="codex-sol",
                resolved_provider="openai",
                resolved_model="gpt-5.6-codex",
                status="success",
            )
            record_outcome(
                lineage_run,
                verifier_verdict="PASS",
                adjudicated_verdict="PASS",
                merged=True,
                durability="durable",
            )
        record_role_run(
            "lineage-role", "redirect", "owner/repo#lineage", "cursor", action="redirect"
        )
        skill_events = [
            record_skill_invocation(skill_id, "fixture-version", result="succeeded")
            for skill_id in ("repo-audit", "workflow-steward", "git-remote-sync")
        ]
        record_run(
            "lineage-influenced",
            "owner/repo#lineage",
            "implement",
            "codex",
            mode="local",
            influenced_by_role_run_ids=["lineage-role"],
            influenced_by_skill_event_ids=[skill_events[0]["event_id"]],
            influenced_by_workflow_ids=["keepalive-workloop"],
            capability_ids=["feedback-store"],
            acceptance_gate_ids=["issue-7-ac"],
        )
        record_execution_attempt(
            "lineage-influenced",
            attempt_id="attempt:lineage-influenced",
            operation_role="worker",
            profile_id="codex-sol",
            resolved_provider="openai",
            resolved_model="gpt-5.6-codex",
            status="success",
        )
        record_outcome(
            "lineage-influenced",
            verifier_verdict="PASS",
            adjudicated_verdict="PASS",
            merged=True,
            durability="durable",
        )
        redaction = record_completion_event(
            "lineage-redaction",
            event_type="completion",
            phase="execution",
            producer="selftest",
            payload={"raw_prompt": "never retain", "token": "ghp_secretfixture123456"},
        )
        assert redaction["validation_status"] == "redacted", redaction
        with _conn() as c:
            required_phases = {
                "trigger",
                "decision",
                "execution",
                "artifact",
                "verification",
                "outcome",
                "durability",
            }
            for lineage_run, *_ in lineage_runs:
                phases = {
                    row[0]
                    for row in c.execute(
                        "SELECT phase FROM completion_events WHERE run_id=?", (lineage_run,)
                    ).fetchall()
                }
                assert required_phases.issubset(phases), (lineage_run, phases)
            role_outcome = c.execute(
                "SELECT adjudicated_verdict,durability FROM outcomes WHERE run_id='lineage-role'"
            ).fetchone()
            skill_edge = c.execute(
                "SELECT outcome_verdict,durability FROM influence_edges "
                "WHERE target_run_id='lineage-influenced' AND influence_type='skill'"
            ).fetchone()
        assert role_outcome == ("PASS", "durable"), role_outcome
        assert skill_edge == ("PASS", "durable"), skill_edge

        # ---- an offload-backed role run carries the transport capability, and one without
        # ---- a backend run does not: the tag follows the recorded link, never the role name.
        # The DB here is a fresh tmp file, but the tags come out of the LEDGER: this writer
        # refuses a capability edge with no version lineage, on purpose, so a capability is never
        # credited with a version it never had. `offload`'s row exists only on an instance that
        # has run it, so the SECTION is gated and named — everything else here still runs.
        if env_prereq.runnable(
            gaps,
            env_prereq.ledger_rows_absent("role-redirect", "offload"),
            env_prereq.ledger_version_lineage_absent("role-redirect", "offload"),
        ):
            record_role_run(
                "role:redirect:offloaded",
                "redirect",
                "owner/repo#tr",
                "cursor",
                backend_run_id="offload:abc123",
            )
            record_role_run("role:redirect:replayed", "redirect", "owner/repo#tr", "cursor")
            with _conn() as c:
                offloaded = {
                    r[0]
                    for r in c.execute(
                        "SELECT capability_id FROM influence_edges WHERE target_run_id=? "
                        "AND influence_type='capability'",
                        ("role:redirect:offloaded",),
                    ).fetchall()
                }
                replayed = {
                    r[0]
                    for r in c.execute(
                        "SELECT capability_id FROM influence_edges WHERE target_run_id=? "
                        "AND influence_type='capability'",
                        ("role:redirect:replayed",),
                    ).fetchall()
                }
            assert offloaded == {"role-redirect", "offload"}, offloaded
            assert replayed == {"role-redirect"}, replayed

        # ---- a REJECTED edge must never inherit the acting run's success ---------------
        # `_propagate_outcome_lineage_in_conn` filters on accepted=1. That filter is the whole
        # un-gameable-label guard on this path: without it, a role whose proposal was thrown out
        # for being invalid would be credited with the delivery someone else produced, and route
        # weights would learn from advice that was never followed. Recording the disagreement is
        # correct; copying the PASS is not. (2026-08-21)
        record_role_run(
            "lineage-role-rejected",
            "prompt",
            "owner/repo#rejected",
            "cursor",
            action="implement",
        )
        record_run(
            "lineage-rejected-work", "owner/repo#rejected", "implement", "codex", mode="local"
        )
        record_influence_edge(
            target_run_id="lineage-rejected-work",
            influence_type="role",
            influence_id="lineage-role-rejected",
            source_run_id="lineage-role-rejected",
            accepted=False,
            metadata={"status": "rejected", "disagreement": True},
        )
        record_outcome(
            "lineage-rejected-work",
            verifier_verdict="PASS",
            adjudicated_verdict="PASS",
            merged=True,
            durability="durable",
        )
        with _conn() as c:
            rejected_edge = c.execute(
                "SELECT accepted,counterfactual,outcome_verdict,durability FROM influence_edges "
                "WHERE target_run_id='lineage-rejected-work'"
            ).fetchone()
            copied = c.execute(
                "SELECT 1 FROM outcomes WHERE run_id='lineage-role-rejected'"
            ).fetchone()
        assert rejected_edge == (0, 1, None, None), rejected_edge
        assert copied is None, "a rejected role must not inherit the acting run's PASS"
        lineage_health = completion_event_health()
        assert lineage_health["accepted_influence_linked"] >= 3, lineage_health
        assert lineage_health["orphan_edges"] == 0, lineage_health

        # Same LEDGER prerequisite as above, and the same reason it is a SECTION rather than the
        # whole selftest: every edge here is a `role-triage` capability edge, and the writer needs
        # that row's version lineage to create one at all.
        if env_prereq.runnable(
            gaps,
            env_prereq.ledger_rows_absent("role-triage"),
            env_prereq.ledger_version_lineage_absent("role-triage"),
        ):
            # ---- capability attribution must reach a run that CAN resolve -------------------
            # A role run is advisory and never gets an `outcomes` row, so its own capability edge is
            # permanently unresolvable. The run that ACTS on the proposal inherits the attribution,
            # and outcome propagation then resolves it on the already-existing path.
            record_role_run("role:triage:x:1", "triage", "o/r#7", "gemini")
            capq = (
                "SELECT capability_id,target_run_id,durability FROM influence_edges "
                "WHERE influence_type='capability'"
            )
            with _conn() as cc:
                pre = cc.execute(capq + " AND target_run_id='role:triage:x:1'").fetchall()
            assert pre and pre[0][2] is None, f"advisory role run should have no outcome: {pre}"

            record_run(
                "cap-inherit-work",
                target="o/r#7",
                task_type="implement",
                agent="codex",
                influenced_by_role_run_ids=["role:triage:x:1"],
            )
            with _conn() as cc:
                mid = cc.execute(capq + " AND target_run_id='cap-inherit-work'").fetchall()
            assert mid and mid[0][0] == "role-triage", f"attribution not inherited: {mid}"

            record_outcome(
                "cap-inherit-work", verifier_verdict="PASS", merged=1, durability="durable"
            )
            with _conn() as cc:
                post = cc.execute(capq + " AND target_run_id='cap-inherit-work'").fetchall()
            assert post and post[0][2] == "durable", f"outcome did not reach the edge: {post}"

            # A run declaring the capability ITSELF must not also get an inherited duplicate.
            record_role_run("role:triage:x:2", "triage", "o/r#8", "gemini")
            record_run(
                "cap-nodupe",
                target="o/r#8",
                task_type="implement",
                agent="codex",
                capability_ids=["role-triage"],
                influenced_by_role_run_ids=["role:triage:x:2"],
            )
            with _conn() as cc:
                dupes = cc.execute(capq + " AND target_run_id='cap-nodupe'").fetchall()
            assert len(dupes) == 1, f"double-counted the same capability: {dupes}"

            # DELIBERATE BREAK -> REVERT: stub the lookup and nothing is inherited, so the edge stays
            # unresolvable — proving the inheritance is what makes measurement possible.
            saved_lookup = globals()["_capability_attribution_of"]
            try:
                globals()["_capability_attribution_of"] = lambda *a, **k: []
                record_role_run("role:triage:x:3", "triage", "o/r#9", "gemini")
                record_run(
                    "cap-broken",
                    target="o/r#9",
                    task_type="implement",
                    agent="codex",
                    influenced_by_role_run_ids=["role:triage:x:3"],
                )
                with _conn() as cc:
                    broken = cc.execute(capq + " AND target_run_id='cap-broken'").fetchall()
                assert not broken, "break did not change behaviour — test is vacuous"
            finally:
                globals()["_capability_attribution_of"] = saved_lookup
            record_role_run("role:triage:x:4", "triage", "o/r#10", "gemini")
            record_run(
                "cap-reverted",
                target="o/r#10",
                task_type="implement",
                agent="codex",
                influenced_by_role_run_ids=["role:triage:x:4"],
            )
            with _conn() as cc:
                rev = cc.execute(capq + " AND target_run_id='cap-reverted'").fetchall()
            assert rev, "revert did not restore inheritance"

        # JSON snapshot (the reviewable project copy of the dataset)
        snap = snapshot_json(Path(tmp) / "snap.json")
        assert (
            Path(snap["path"]).exists()
            and snap["rows"]["runs"] > 0
            and snap["rows"]["execution_traces"] == 5
            and snap["rows"]["execution_attempts"] >= 5
            and "evidence_types" in snap["rows"]
        ), snap
        # --- the verification event must NAME the gate, and only when one ran ---
        # An episode whose verification does not say WHAT passed is refused as
        # `unnamed_verification`, which is why no otherwise-complete episode was ever eligible.
        record_run("gate-named", "o/r#1", "implement", "codex", pr_number=41)
        record_outcome(
            "gate-named",
            verifier_verdict="PASS",
            adjudicated_verdict="PASS",
            merged=1,
            ci_status="success",
            durability="durable",
        )
        named = (
            _conn()
            .execute(
                "SELECT payload_json FROM completion_events WHERE run_id='gate-named' "
                "AND phase='verification'"
            )
            .fetchone()
        )
        assert named, "verification event missing"
        assert json.loads(named[0]).get("acceptance_gate_ids") == ["ci"], named[0]
        # And it must stay UNNAMED when no gate ran -- naming it unconditionally would restore
        # exactly the ungameable-label failure this check exists to prevent.
        record_run("gate-unnamed", "o/r#2", "implement", "codex", pr_number=42)
        record_outcome(
            "gate-unnamed",
            verifier_verdict="PASS",
            adjudicated_verdict="PASS",
            merged=1,
            durability="durable",
        )
        unnamed = (
            _conn()
            .execute(
                "SELECT payload_json FROM completion_events WHERE run_id='gate-unnamed' "
                "AND phase='verification'"
            )
            .fetchone()
        )
        assert unnamed and "acceptance_gate_ids" not in json.loads(unnamed[0]), unnamed[0]
        # Both events must survive payload validation -- a nested key would have been rejected.
        assert all(
            row[0] == "accepted"
            for row in _conn().execute(
                "SELECT validation_status FROM completion_events WHERE run_id IN "
                "('gate-named','gate-unnamed') AND phase='verification'"
            )
        ), "verification rejected"

        # Use a dedicated capability in the temporary selftest Brain.
        run_id = "overturned-verifier"
        capability_id = "capability:selftest-overturned-verifier"
        version_id = "capability-version:selftest-overturned-verifier"
        record_run(run_id, "o/r#overturned-verifier", "implement", "codex")
        record_completion_event(run_id, status="succeeded")
        record_capability_consumption(
            capability_id=capability_id,
            capability_version_id=version_id,
            source_run_id="overturned-verifier-artifact",
            target_run_id=run_id,
            accepted=True,
            receipt_ref="selftest:overturned-verifier-receipt",
        )
        record_outcome(run_id, verifier_verdict="NON_PASS", adjudicated_verdict="PASS")
        for merged, durability, expected in (
            (False, "durable", "failure"),
            (True, "pending", "failure"),
            (True, "durable", "churn_unattributed"),
            (True, "reworked", "failure"),
        ):
            record_outcome(run_id, merged=merged, durability=durability)
            rows = capability_causal_evidence(capability_id, version_id)
            assert [row["tally_class"] for row in rows] == [expected], (merged, durability, rows)

        env_prereq.report_gaps("feedback.py", gaps)
        print(
            "feedback.py selftest: OK (prior→posterior learning, durability/verifier-as-success, late updates, "
            "versioned weights, eval matrix, human calibration, evidence-gap growth+prune+approval, "
            "trace retention, test_evaluator_trace_cannot_resolve_worker_model, conservative legacy migration, "
            "one-time agent_switches UTC re-key, one-time refusal role-edge deletion + restore, "
            "one-time rejected-role capability-edge deletion + restore, "
            "quality-magnitude/outcome learner + effort reward, safe completion lineage + "
            "rejected-edge non-inheritance, named verification gate, json snapshot, "
            "overturned verifier failure tally and durability regression)"
            + (f" — {len(set(gaps))} section(s) skipped, see above" if gaps else "")
        )
    finally:
        import shutil

        shutil.rmtree(tmp, ignore_errors=True)


_USAGE = (
    "usage: feedback.py [-h | --help] | --selftest |\n"
    "       journal-replay <journal>... | journal-coverage <journal> |\n"
    "       migrate-execution-attempts [--apply] |\n"
    "       restore-offload-subjects | restore-refusal-role-edges |\n"
    "       restore-rejected-role-capability-edges |\n"
    "       completion-events [--limit N] [--durable-only] [--json] |\n"
    "       questions [--session-start | --funnel [--since DATE|EPOCH] [--raised] [--json] | defer <id>...] |\n"
    "       answer <question_id> <answer...> | resume-hint <target>"
)


def main(argv):
    for arg in argv:
        if arg == "--":
            break
        if arg in ("-h", "--help"):
            print(_USAGE)
            return 0
    if "--selftest" in argv:
        _selftest()
        return 0
    if argv and argv[0] in ("journal-replay", "journal-coverage") and len(argv) >= 2:
        if argv[0] == "journal-replay":
            for name in argv[1:]:
                print(json.dumps(replay_journal(Path(name)), sort_keys=True))
            return 0
        import tempfile

        with tempfile.TemporaryDirectory() as scratch:
            print(json.dumps(journal_coverage(Path(argv[1]), Path(scratch)), sort_keys=True))
        return 0
    if argv and argv[0] == "migrate-execution-attempts":
        report = migrate_legacy_execution_attempts(apply="--apply" in argv[1:])
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    if argv and argv[0] == "restore-offload-subjects":
        print(json.dumps(restore_offload_subjects(), indent=2, sort_keys=True))
        return 0
    if argv and argv[0] == "restore-refusal-role-edges":
        print(json.dumps(restore_refusal_role_edges(), indent=2, sort_keys=True))
        return 0
    if argv and argv[0] == "restore-rejected-role-capability-edges":
        print(json.dumps(restore_rejected_role_capability_edges(), indent=2, sort_keys=True))
        return 0
    if argv and argv[0] == "completion-events":
        limit = 1000
        durable_only = "--durable-only" in argv[1:]
        if "--limit" in argv[1:]:
            try:
                limit = max(1, min(10000, int(argv[argv.index("--limit") + 1])))
            except (ValueError, IndexError):
                print("invalid --limit", file=sys.stderr)
                return 2
        rows = completion_event_episodes(limit=limit, accepted_only=True, durable_only=durable_only)
        if "--json" in argv[1:]:
            print(json.dumps(rows, sort_keys=True))
        else:
            for row in rows:
                print(json.dumps(row, sort_keys=True))
        return 0
    # item 16h/16f operator surface: list/answer owner questions, look up resume hints.
    if argv[:2] == ["questions", "--session-start"]:
        # The Claude SessionStart hook. Always exits 0: a hook must never fail a session start.
        sys.stdout.write(owner_question_session_start())
        return 0
    if argv[:2] == ["questions", "defer"]:
        if len(argv) < 3:
            print("usage: feedback.py questions defer <question_id> ...", file=sys.stderr)
            return 2
        added = record_owner_question_events(argv[2:], "deferred")
        print(f"deferred {added} of {len(argv) - 2} (default stands; not listed again)")
        return 0 if added == len(argv) - 2 else 1
    if argv[:2] == ["questions", "--funnel"]:
        # The surface's pass number. `--since` takes YYYY-MM-DD (UTC) or epoch seconds; without it
        # the population starts at the surface's first `surfaced` event. The population is the
        # questions listed to a session since then; `--raised` counts questions raised since then
        # instead, and `--since 0 --raised` is the baseline over every question ever raised.
        since = None
        if "--since" in argv:
            try:
                raw = argv[argv.index("--since") + 1]
            except IndexError:
                print("--since needs a value", file=sys.stderr)
                return 2
            since = (
                int(raw)
                if raw.isdigit()
                else int(
                    datetime.strptime(raw, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp()
                )
            )
        funnel = owner_question_funnel(
            since, population="raised" if "--raised" in argv else "listed"
        )
        if "--json" in argv:
            print(json.dumps(funnel, sort_keys=True))
        else:
            print(format_owner_question_funnel(funnel))
        return 0
    if argv and argv[0] == "questions":
        expire_owner_questions()
        rows = open_owner_questions()
        if not rows:
            print("no open owner questions (defaults applying; nothing waiting on you)")
        for row in rows:
            days_left = max(0, (row["expires_ts"] - int(time.time())) // 86400)
            print(
                f"  [{row['question_id']}] ({row['repo'] or row['target'] or 'fleet'}) "
                f"{row['question']}"
            )
            print(f"      default (applies in {days_left}d if unanswered): {row['default_action']}")
            print(f'      answer: python3 {__file__} answer {row["question_id"]} "<your answer>"')
        return 0
    if argv and argv[0] == "answer" and len(argv) >= 3:
        ok = answer_owner_question(argv[1], " ".join(argv[2:]))
        print("answered" if ok else "not answered (unknown id or not open)")
        return 0 if ok else 1
    if argv and argv[0] == "resume-hint" and len(argv) >= 2:
        hint = resume_hint(argv[1])
        print(json.dumps(hint, indent=2) if hint else f"no resume token for {argv[1]}")
        return 0 if hint else 1
    init = _conn()
    init.close()
    print(f"feedback store: {DB_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
