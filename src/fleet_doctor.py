#!/usr/bin/env python3
"""fleet_doctor.py — read-only fleet health for operators and MCP clients.

Fast answers to questions the heavy dashboards answer slowly or misleadingly: which local
claims look hung, which owner questions are real (not test placeholders or cross-scope
duplicates), and whether route_weights predates excluded outcomes the learner already recorded.

Every Brain read uses SQLite ``?mode=ro``; this module never opens a write connection, never
runs schema migration, and never shells out to ``gh`` or ``npx``.

Nearest: mcp_server.py — its fleet summary reports tick and backlog health; the doctor reads
local claims, owner questions, and learning freshness from the handoff and Brain.

    python3 fleet_doctor.py [--json] [--target OWNER/REPO#N]
    python3 fleet_doctor.py --selftest
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from typing import Any

import claims
import feedback

HUNG_AGE_S = 2 * 3600
SILENT_LOG_MAX_BYTES = 512
FILTERED_DEFAULT_ACTION = "test_value"
# Matches local_loop.py — idle checklist rounds with green CI but no push.
_UNCHECKED_BOXES_CAUSE = "task/criterion box(es) are unchecked"
_NON_LOCAL_TRANSPORTS = frozenset({"remote", "offload"})


def _db_path(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.resolve()
    return feedback.resolve_db_path().resolve()


def _handoff_dir(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.resolve()
    return Path(os.environ.get("HANDOFF_DIR", Path.home() / ".codex" / "handoff")).resolve()


def _ro_connect(db_path: Path, *, timeout: float = 5.0) -> sqlite3.Connection:
    return sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=timeout)


def _resolve_log_path(handoff: Path, target: str, agent: str, raw: str) -> Path:
    stamped = Path(raw)
    if agent:
        safe = target.replace("/", "__").replace("#", "_")
        expected = handoff / "dispatch-logs" / f"{safe}.{agent}.log"
        # Dispatcher stamps an absolute path that can still point at the live log in a snapshot.
        if stamped.parts[-2:] == expected.parts[-2:]:
            return expected
    return stamped


def _log_paths(handoff: Path, target: str, agent: str, meta: dict) -> list[Path]:
    raw_entries: list[str] = []
    single = meta.get("log")
    if isinstance(single, (str, Path)):
        text = str(single).strip()
        if text:
            raw_entries.append(text)
    many = meta.get("logs")
    if isinstance(many, (str, Path)):
        text = str(many).strip()
        if text:
            raw_entries.append(text)
    elif isinstance(many, (list, tuple)):
        for item in many:
            if isinstance(item, (str, Path)):
                text = str(item).strip()
                if text:
                    raw_entries.append(text)

    resolved: list[Path] = []
    seen: set[Path] = set()
    for raw in raw_entries:
        path = _resolve_log_path(handoff, target, agent, raw)
        if path not in seen:
            seen.add(path)
            resolved.append(path)
    if resolved:
        return resolved
    if not agent:
        return []
    safe = target.replace("/", "__").replace("#", "_")
    return [handoff / "dispatch-logs" / f"{safe}.{agent}.log"]


def _log_path(handoff: Path, target: str, agent: str, meta: dict) -> Path | None:
    paths = _log_paths(handoff, target, agent, meta)
    return paths[0] if paths else None


def _claim_is_local(meta: dict) -> bool:
    # A campaign-trial lease reserves an issue without running an agent (router.local_capacity).
    if str(meta.get("agent") or "").strip().lower() == claims.CAMPAIGN_TRIAL_AGENT:
        return False
    transport = str(meta.get("feedback_mode") or "").strip().lower()
    if transport:
        return transport == "local"
    # The dispatcher stamps its model tier (e.g. mid or full) in mode. Older
    # claim records can also use mode for the transport itself.
    mode = str(meta.get("mode") or "").strip().lower()
    if mode in _NON_LOCAL_TRANSPORTS:
        return False
    if mode == "local":
        return True
    lane = str(meta.get("lane") or "").strip().lower()
    # claims.py tracks local dispatch/research/experiment claims (router.local_capacity counts
    # every active claim except campaign-trial leases); exclude explicit non-local transports
    # rather than maintaining a closed lane allowlist.
    return lane not in _NON_LOCAL_TRANSPORTS


def _matches_target(value: str | None, target_filter: str | None) -> bool:
    """Match an exact target or a repository and its issue/PR targets."""
    if target_filter is None or value == target_filter:
        return True
    return value is not None and "#" not in target_filter and value.startswith(f"{target_filter}#")


def _inspect_claim(handoff: Path, target: str, meta: dict, *, now: float) -> dict[str, Any]:
    ts = float(meta.get("ts") or meta.get("updated_ts") or now)
    age_s = int(now - ts)
    agent = str(meta.get("agent") or "")
    log_paths = _log_paths(handoff, target, agent, meta)
    observed: list[tuple[Path, int, float]] = []
    log_error: str | None = None
    for path in log_paths:
        try:
            st = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            # An unreadable log is an unavailable observation, not confirmed silence.
            if log_error is None:
                log_error = f"{type(exc).__name__}: {exc}"
        else:
            observed.append((path, int(st.st_size), now - st.st_mtime))

    log_path: Path | None = log_paths[0] if log_paths else None
    log_bytes: int | None = None
    log_age_s: int | None = None
    silent_log = False
    if observed:
        # Pick the most recently written log (smallest age, breaking ties by largest size).
        freshest_path, freshest_bytes, freshest_age = min(
            observed, key=lambda item: (item[2], -item[1])
        )
        log_path = freshest_path
        log_bytes = freshest_bytes
        log_age_s = int(freshest_age)
        silent_log = (
            log_error is None
            and freshest_age >= HUNG_AGE_S
            and all(size <= SILENT_LOG_MAX_BYTES for _, size, _ in observed)
        )
    hung = (
        log_error is None
        and age_s >= HUNG_AGE_S
        and (silent_log or log_age_s is None or log_age_s >= HUNG_AGE_S)
    )
    return {
        "target": target,
        "agent": agent,
        "lane": meta.get("lane"),
        "mode": meta.get("mode") or meta.get("feedback_mode"),
        "age_s": age_s,
        "log": str(log_path) if log_path else None,
        "logs": [str(p) for p in log_paths],
        "log_bytes": log_bytes,
        "log_age_s": log_age_s,
        "log_error": log_error,
        "silent_log": silent_log,
        "hung": hung,
    }


def _read_local_slots(handoff: Path, *, now: float) -> list[dict[str, Any]]:
    active = claims.active_claims(include_meta=True, handoff_dir=handoff, now=now)

    rows: list[dict[str, Any]] = []
    for tgt, meta in sorted(active.items()):
        if not isinstance(meta, dict) or not _claim_is_local(meta):
            continue
        rows.append(_inspect_claim(handoff, tgt, meta, now=now))
    return rows


def _dedupe_questions(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row["question"]).strip(), str(row["default_action"]).strip())
        entry = merged.get(key)
        if entry is None:
            entry = dict(row)
            entry["scopes"] = sorted({str(row.get("repo") or row.get("target") or "fleet")})
            entry["duplicate_ids"] = [row["question_id"]]
            merged[key] = entry
            continue
        scope = str(row.get("repo") or row.get("target") or "fleet")
        if scope not in entry["scopes"]:
            entry["scopes"].append(scope)
            entry["scopes"].sort()
        entry["duplicate_ids"].append(row["question_id"])
        if int(row.get("ts") or 0) > int(entry.get("ts") or 0):
            entry["ts"] = row["ts"]
            entry["question_id"] = row["question_id"]
    return [merged[k] for k in sorted(merged)]


def _read_owner_questions(conn: sqlite3.Connection, *, now: int) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT question_id, ts, target, repo, question, default_action, expires_ts, status "
        "FROM owner_questions WHERE status IN ('open','informational') "
        "ORDER BY ts DESC"
    ).fetchall()
    raw_count = len(rows)
    open_rows: list[dict[str, Any]] = []
    filtered_test = 0
    for qid, ts, tgt, repo, question, default_action, expires_ts, status in rows:
        if int(expires_ts or 0) < now:
            continue
        if str(default_action or "").strip() == FILTERED_DEFAULT_ACTION:
            filtered_test += 1
            continue
        open_rows.append(
            {
                "question_id": qid,
                "ts": ts,
                "target": tgt,
                "repo": repo,
                "question": question,
                "default_action": default_action,
                "expires_ts": expires_ts,
                "status": status,
            }
        )
    unique = _dedupe_questions(open_rows)
    return {
        "raw_open_rows": raw_count,
        "filtered_test_value": filtered_test,
        "unique_questions": unique,
        "truncated": False,
    }


def _broke_later_outcomes(conn: sqlite3.Connection) -> int:
    """Cumulative outcomes the durability sweep labelled ``broke_later`` (0 without the column)."""
    has_durability = conn.execute(
        "SELECT 1 FROM pragma_table_info('outcomes') WHERE name = 'durability'"
    ).fetchone()
    if not has_durability:
        return 0
    row = conn.execute("SELECT COUNT(*) FROM outcomes WHERE durability = 'broke_later'").fetchone()
    return int(row[0] or 0) if row else 0


def _learning_state(conn: sqlite3.Connection) -> dict[str, Any]:
    broke_later = _broke_later_outcomes(conn)
    version_row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM route_weights").fetchone()
    version = int(version_row[0] if version_row else 0)
    if version <= 0:
        return {
            "route_weights_version": 0,
            "route_weights_ts": None,
            "newer_excluded_outcomes": 0,
            "stale_vs_excluded_outcomes": False,
            "broke_later_outcomes": broke_later,
        }
    ts_row = conn.execute(
        "SELECT MAX(ts) FROM route_weights WHERE version=?", (version,)
    ).fetchone()
    weights_ts = int(ts_row[0] if ts_row and ts_row[0] is not None else 0)
    excluded = tuple(sorted(feedback.LEARNING_EXCLUDED_FAILURE_CLASSES))
    placeholders = ",".join("?" for _ in excluded)
    # A durability sweep can record an exclusion long after the run started. Older
    # snapshots and outcomes without a durability check only have the run timestamp.
    has_durability_ts = conn.execute(
        "SELECT 1 FROM pragma_table_info('outcomes') WHERE name = 'durability_checked_ts'"
    ).fetchone()
    outcome_ts = "COALESCE(o.durability_checked_ts, r.ts)" if has_durability_ts else "r.ts"
    newer = conn.execute(
        f"SELECT COUNT(*) FROM outcomes o JOIN runs r ON r.run_id = o.run_id "
        f"WHERE o.failure_class IN ({placeholders}) AND {outcome_ts} > ?",
        (*excluded, weights_ts),
    ).fetchone()[0]
    newer_n = int(newer or 0)
    return {
        "route_weights_version": version,
        "route_weights_ts": weights_ts,
        "newer_excluded_outcomes": newer_n,
        "stale_vs_excluded_outcomes": newer_n > 0,
        "broke_later_outcomes": broke_later,
    }


def _local_loop_dir(explicit: Path | None) -> Path:
    if explicit is not None:
        return explicit.resolve()
    if os.environ.get("ORCH_LOCAL_LOOP_STATE"):
        return Path(os.environ["ORCH_LOCAL_LOOP_STATE"]).resolve()
    local_runtime = Path(
        os.environ.get("ORCH_LOCAL_RUNTIME", Path.home() / ".codex" / "orchestrator")
    )
    return (local_runtime / "local-loop").resolve()


def _read_target_runs(
    conn: sqlite3.Connection, *, target: str, limit: int = 20
) -> list[dict[str, Any]]:
    has_durability = conn.execute(
        "SELECT 1 FROM pragma_table_info('outcomes') WHERE name = 'durability'"
    ).fetchone()
    durability_sql = ", o.durability" if has_durability else ", NULL AS durability"
    rows = conn.execute(
        "SELECT r.run_id, r.ts, r.target, r.task_type, r.agent, r.mode, "
        f"o.failure_class{durability_sql} "
        "FROM runs r LEFT JOIN outcomes o ON o.run_id = r.run_id "
        "ORDER BY r.ts DESC"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for run_id, ts, tgt, task_type, agent, mode, failure_class, *rest in rows:
        tgt_s = tgt if isinstance(tgt, str) else None
        if not _matches_target(tgt_s, target):
            continue
        durability = rest[0] if rest else None
        out.append(
            {
                "run_id": run_id,
                "ts": ts,
                "target": tgt,
                "task_type": task_type,
                "agent": agent,
                "mode": mode,
                "failure_class": failure_class,
                "durability": durability,
            }
        )
        if len(out) >= limit:
            break
    return out


def _first_round_credited(rounds: list[Any]) -> bool:
    if not rounds or not isinstance(rounds[0], dict):
        return False
    return bool(rounds[0].get("ticked"))


def _unchecked_no_push_rounds(rounds: list[Any]) -> int:
    count = 0
    for rnd in rounds:
        if not isinstance(rnd, dict):
            continue
        if _UNCHECKED_BOXES_CAUSE not in str(rnd.get("cause") or ""):
            continue
        if not rnd.get("closed") or rnd.get("never_ran") or rnd.get("pushed") is not False:
            continue
        count += 1
    return count


def _read_local_loop(state_dir: Path) -> dict[str, Any]:
    """Read local_loop.py's per-PR state files; never dispatches, reaps, or writes."""
    by_status: dict[str, int] = {}
    handed_off: list[dict[str, Any]] = []
    errors: list[str] = []
    first_round_credited = 0
    unchecked_no_push_rounds = 0
    files = sorted(state_dir.glob("*.json")) if state_dir.is_dir() else []
    for path in files:
        try:
            st = json.loads(path.read_text())
        except (OSError, ValueError) as exc:
            errors.append(f"{path.name}: {type(exc).__name__}: {exc}")
            continue
        if not isinstance(st, dict):
            continue
        tgt = st.get("target")
        rounds = st.get("rounds") or []
        if isinstance(rounds, list):
            if _first_round_credited(rounds):
                first_round_credited += 1
            unchecked_no_push_rounds += _unchecked_no_push_rounds(rounds)
        status = str(st.get("status") or "unknown")
        by_status[status] = by_status.get(status, 0) + 1
        if status == "handed-off":
            handed_off.append(
                {
                    "target": tgt,
                    "handoff_reason": st.get("handoff_reason"),
                    "updated": st.get("updated"),
                }
            )
    return {
        "state_dir": str(state_dir),
        "by_status": dict(sorted(by_status.items())),
        "handed_off": handed_off,
        "first_round_credited": first_round_credited,
        "unchecked_no_push_rounds": unchecked_no_push_rounds,
        "errors": errors,
    }


def diagnose(
    *,
    db_path: Path | None = None,
    handoff_dir: Path | None = None,
    state_dir: Path | None = None,
    target: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Return a structured, read-only fleet diagnosis."""
    db = _db_path(db_path)
    handoff = _handoff_dir(handoff_dir)
    clock = int(now if now is not None else time.time())
    target_norm = (target or "").strip() or None

    target_runs: list[dict[str, Any]] = []
    with closing(_ro_connect(db)) as conn:
        conn.row_factory = sqlite3.Row
        questions = _read_owner_questions(conn, now=clock)
        learning = _learning_state(conn)
        if target_norm:
            target_runs = _read_target_runs(conn, target=target_norm)

    local_slots = _read_local_slots(handoff, now=float(clock))
    hung_count = sum(1 for slot in local_slots if slot.get("hung"))
    local_loop = _read_local_loop(_local_loop_dir(state_dir))

    result: dict[str, Any] = {
        "ts": clock,
        "target_filter": target_norm,
        "local_slots": local_slots,
        "local_slots_summary": {
            "active_local": len(local_slots),
            "hung": hung_count,
        },
        "owner_questions": questions["unique_questions"],
        "owner_questions_meta": {
            "raw_open_rows": questions["raw_open_rows"],
            "filtered_test_value": questions["filtered_test_value"],
            "unique_after_dedupe": len(questions["unique_questions"]),
            "truncated": questions["truncated"],
        },
        "learning_state": learning,
        "local_loop": local_loop,
    }
    if target_norm:
        result["target_runs"] = target_runs
    return result


def _format_human(report: dict[str, Any]) -> str:
    summary = report.get("local_slots_summary") or {}
    meta = report.get("owner_questions_meta") or {}
    learn = report.get("learning_state") or {}
    lines = [
        f"fleet_doctor ts={report.get('ts')}"
        + (f" target={report.get('target_filter')}" if report.get("target_filter") else ""),
        (
            f"local_slots: {summary.get('active_local', 0)} active, "
            f"{summary.get('hung', 0)} hung (>{HUNG_AGE_S // 3600}h silent)"
        ),
        (
            f"owner_questions: {len(report.get('owner_questions') or [])} unique "
            f"({meta.get('raw_open_rows', '?')} raw open rows, "
            f"{meta.get('filtered_test_value', 0)} test_value filtered, "
            f"truncated={'yes' if meta.get('truncated') else 'no'})"
        ),
    ]
    for q in report.get("owner_questions") or []:
        scopes = q.get("scopes")
        if not scopes:
            scopes = [str(q.get("repo") or q.get("target") or "fleet")]
        scope_s = ",".join(scopes)
        lines.append(
            f"  Q {q.get('question')} [default={q.get('default_action')}] scopes={scope_s}"
        )
    lines.extend(
        [
            (
                f"learning: route_weights v{learn.get('route_weights_version')} "
                f"ts={learn.get('route_weights_ts')} "
                f"newer_excluded_outcomes={learn.get('newer_excluded_outcomes')} "
                f"stale={learn.get('stale_vs_excluded_outcomes')} "
                f"broke_later_outcomes={learn.get('broke_later_outcomes')}"
            ),
        ]
    )
    if report.get("target_filter") is not None:
        target_runs = report.get("target_runs") or []
        if not target_runs:
            lines.append("target_runs: none")
        else:
            for run in target_runs:
                fc = run.get("failure_class") or ""
                dur = run.get("durability") or ""
                durability_str = f"/{dur}" if dur else ""
                lines.append(f"  {run.get('run_id')} {run.get('ts')} {fc}{durability_str}")
    loop = report.get("local_loop") or {}
    counts = ", ".join(f"{k}={v}" for k, v in (loop.get("by_status") or {}).items())
    lines.append(
        f"local_loop: {counts or 'no state files'} "
        f"first_round_credited={loop.get('first_round_credited', 0)} "
        f"unchecked_no_push_rounds={loop.get('unchecked_no_push_rounds', 0)} "
        f"({loop.get('state_dir')})"
    )
    for item in loop.get("handed_off") or []:
        lines.append(f"  HANDED-OFF {item.get('target')} reason={item.get('handoff_reason')}")
    for err in loop.get("errors") or []:
        lines.append(f"  local_loop unreadable: {err}")
    for slot in report.get("local_slots") or []:
        if slot.get("hung"):
            lines.append(
                f"  HUNG {slot.get('target')} agent={slot.get('agent')} "
                f"age={slot.get('age_s')}s log_bytes={slot.get('log_bytes')}"
            )
        elif slot.get("log_error"):
            lines.append(f"  LOG-UNREADABLE {slot.get('target')} {slot.get('log_error')}")
    return "\n".join(lines)


def _selftest() -> None:
    import hashlib
    import shutil
    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="fleet-doctor-selftest-"))
    db = tmp / "brain.db"
    handoff = tmp / "handoff"
    handoff.mkdir()
    (handoff / "dispatch-logs").mkdir()
    now = 1_700_000_000
    hung_ts = now - 3 * 3600
    target = "stranske/Orchestrator#42"
    agent = "codex"

    with closing(sqlite3.connect(db)) as w:
        w.executescript("""
            CREATE TABLE owner_questions (
              question_id TEXT PRIMARY KEY, ts INTEGER, run_id TEXT, target TEXT, repo TEXT,
              question TEXT, default_action TEXT, options TEXT,
              expires_ts INTEGER, status TEXT, answer TEXT, answered_ts INTEGER
            );
            CREATE TABLE route_weights (
              version INTEGER, ts INTEGER, task_type TEXT, agent TEXT,
              prior REAL, posterior REAL, n_obs INTEGER, success_rate REAL,
              cost_per_success REAL, score REAL, rationale TEXT, win_start INTEGER, win_end INTEGER,
              PRIMARY KEY (version, task_type, agent)
            );
            CREATE TABLE runs (
              run_id TEXT PRIMARY KEY, ts INTEGER, target TEXT, task_type TEXT,
              agent TEXT, mode TEXT
            );
            CREATE TABLE outcomes (
              run_id TEXT PRIMARY KEY, failure_class TEXT, durability_checked_ts INTEGER
            );
            """)
        qtext = "Same question?"
        default = "proceed"
        for repo in ("offload:/tmp/x", "stranske/Workflows"):
            qid = "q-" + hashlib.sha1(f"{repo}::{qtext}".encode()).hexdigest()[:16]
            w.execute(
                "INSERT INTO owner_questions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    qid,
                    now - 100,
                    None,
                    None,
                    repo,
                    qtext,
                    default,
                    "[]",
                    now + 86400,
                    "open",
                    None,
                    None,
                ),
            )
        w.execute(
            "INSERT INTO owner_questions VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "q-test",
                now,
                None,
                None,
                "fleet",
                "fixture?",
                FILTERED_DEFAULT_ACTION,
                "[]",
                now + 86400,
                "open",
                None,
                None,
            ),
        )
        w.execute(
            "INSERT INTO route_weights VALUES (1, ?, 'implement', 'codex', "
            "1, 0.5, 1, 0.5, 0, 0.5, '', 0, 0)",
            (now - 10_000,),
        )
        w.execute(
            "INSERT INTO runs VALUES (?,?,?,?,?,?)",
            ("r-excl", now - 20_000, target, "implement", "codex", "local"),
        )
        w.execute(
            "INSERT INTO outcomes VALUES (?,?,?)",
            ("r-excl", "transient_infra", now - 100),
        )
        w.commit()

    slug_dir = handoff / "claims" / claims._slug(target)  # noqa: SLF001 — selftest fixture
    slug_dir.mkdir(parents=True)
    log = handoff / "dispatch-logs" / f"{target.replace('/', '__').replace('#', '_')}.{agent}.log"
    log.write_text("short\n")
    os.utime(log, (hung_ts, hung_ts))
    meta = {
        "target": target,
        "agent": agent,
        "lane": "opener",
        "mode": "full",
        "ts": hung_ts,
        "pid": os.getpid(),
        "log": str(log),
    }
    (slug_dir / "meta").write_text(json.dumps(meta))

    before_stat = db.stat()
    report = diagnose(db_path=db, handoff_dir=handoff, state_dir=tmp / "local-loop", now=now)
    after_stat = db.stat()
    assert before_stat.st_mtime_ns == after_stat.st_mtime_ns
    assert before_stat.st_size == after_stat.st_size

    assert any(s.get("hung") for s in report["local_slots"]), report
    assert report["owner_questions_meta"]["filtered_test_value"] == 1
    assert len(report["owner_questions"]) == 1, report
    assert report["learning_state"]["stale_vs_excluded_outcomes"] is True

    targeted = diagnose(db_path=db, handoff_dir=handoff, target=target, now=now)
    assert targeted["target_filter"] == target
    assert len(targeted["local_slots"]) == 1
    assert len(targeted["owner_questions"]) == 1
    assert [run["run_id"] for run in targeted["target_runs"]] == ["r-excl"]
    repo = target.split("#", 1)[0]
    repo_report = diagnose(db_path=db, handoff_dir=handoff, target=repo, now=now)
    assert [slot["target"] for slot in repo_report["local_slots"]] == [target]
    assert len(repo_report["owner_questions"]) == 1
    assert [run["run_id"] for run in repo_report["target_runs"]] == ["r-excl"]

    # With no stamped PID, the lease's age at the report time determines whether it is held.
    meta.pop("pid")
    meta["ts"] = now - 10
    (slug_dir / "meta").write_text(json.dumps(meta))
    fresh = diagnose(db_path=db, handoff_dir=handoff, target=target, now=now)
    assert fresh["local_slots"][0]["age_s"] == 10
    assert not fresh["local_slots"][0]["hung"]

    # Non-allowlisted local lanes (e.g. closer-repair-1, research with meta['logs']) appear,
    # while campaign-trial reservation leases are excluded.
    exp_log = tmp / "arm.log"
    exp_log.write_bytes(b"r" * 200)
    os.utime(exp_log, (hung_ts, hung_ts))
    research_target = "stranske/Orchestrator#99"
    research_dir = handoff / "claims" / claims._slug(research_target)  # noqa: SLF001
    research_dir.mkdir(parents=True)
    (research_dir / "meta").write_text(
        json.dumps(
            {
                "target": research_target,
                "agent": "research",
                "lane": "research",
                "pids": [os.getpid()],
                "logs": [str(exp_log)],
                "ts": hung_ts,
            }
        )
    )
    lease_dir = handoff / "claims" / claims._slug("stranske/Orchestrator#100")  # noqa: SLF001
    lease_dir.mkdir(parents=True)
    (lease_dir / "meta").write_text(
        json.dumps(
            {
                "target": "stranske/Orchestrator#100",
                "agent": claims.CAMPAIGN_TRIAL_AGENT,
                "pid": 0,
                "ts": now - 10,
            }
        )
    )
    multi = diagnose(db_path=db, handoff_dir=handoff, now=now)
    by_tgt = {slot["target"]: slot for slot in multi["local_slots"]}
    assert set(by_tgt) == {target, research_target}, by_tgt
    assert by_tgt[research_target]["hung"] is True
    assert by_tgt[research_target]["silent_log"] is True
    assert by_tgt[research_target]["log_bytes"] == 200

    shutil.rmtree(tmp, ignore_errors=True)
    print("fleet_doctor.py selftest: OK (read-only SQLite, hung claim, dedupe, learning stale)")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fleet_doctor.py")
    parser.add_argument("--json", action="store_true", help="emit JSON")
    parser.add_argument(
        "--target",
        help=(
            "add target_runs for owner/repo#N or owner/repo without hiding "
            "fleet-wide claims, loop status, or owner questions"
        ),
    )
    parser.add_argument("--db", type=Path, help="Brain SQLite path (default: feedback.DB_PATH)")
    parser.add_argument("--handoff-dir", type=Path, help="handoff dir for claims/logs")
    parser.add_argument("--state-dir", type=Path, help="local-loop state dir (*.json)")
    args = parser.parse_args(argv)
    report = diagnose(
        db_path=args.db,
        handoff_dir=args.handoff_dir,
        state_dir=args.state_dir,
        target=args.target,
    )
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(_format_human(report))
    return 0


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
        raise SystemExit(0)
    raise SystemExit(main())
