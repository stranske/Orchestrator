#!/usr/bin/env python3
"""Read-only production observation for hosted route-weights exploration recovery (#1451).

Runs the retained sqlite3 counts against the feedback database, ties results to the
verified challenger-deployment receipt (including GitHub push audit), and applies the
one-sided binomial decision rule from the narrowed acceptance criterion.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sqlite3
import sys
from pathlib import Path
from typing import Any

import feedback
import route_weights_export as export

ROUTE_WEIGHTS_FAMILY_SOURCES = (
    "route_weights_exploration",
    "route_weights_comparative",
    "route_weights",
)
EXPLORATION_COUNT_SQL = (
    "SELECT count(*) FROM agent_switches "
    "WHERE delegation_source='route_weights_exploration' AND switched_ts > ?"
)
FAMILY_DENOMINATOR_SQL = (
    "SELECT count(*) FROM agent_switches WHERE delegation_source IN "
    f"({', '.join(repr(s) for s in ROUTE_WEIGHTS_FAMILY_SOURCES)}) AND switched_ts > ?"
)
EXPLORATION_PRE_DEPLOY_SQL = (
    "SELECT count(*) FROM agent_switches "
    "WHERE delegation_source='route_weights_exploration' AND switched_ts <= ?"
)
FAMILY_PRE_DEPLOY_SQL = (
    "SELECT count(*) FROM agent_switches WHERE delegation_source IN "
    f"({', '.join(repr(s) for s in ROUTE_WEIGHTS_FAMILY_SOURCES)}) AND switched_ts <= ?"
)
CHALLENGER_OBSERVATION_FILE = "route-weights-challenger-exploration-observation.json"
MIN_POST_FAMILY = 9
MIN_QUALIFYING_EXPLORATION_SWITCHES = 4
ALPHA = 0.05
SCHEMA = "orchestrator.hosted-exploration-observation/v1"
RECHECK_SCHEMA = "orchestrator.hosted-exploration-recheck/v1"
# Issue #1451 verified deployment (push audit 49732287736).
ISSUE_1451_PUSH_AUDIT = "49732287736"
ISSUE_1451_DEPLOYED_EPOCH = 1794325381


def exploration_verification_sql_literal(
    deployed_epoch: int = ISSUE_1451_DEPLOYED_EPOCH,
) -> str:
    """Exact post-deploy count query retained for production verification (#1451)."""
    return (
        "SELECT count(*) FROM agent_switches "
        f"WHERE delegation_source='route_weights_exploration' AND switched_ts > {deployed_epoch}"
    )


def exploration_verification_sqlite_command(
    db_path: Path,
    deployed_epoch: int = ISSUE_1451_DEPLOYED_EPOCH,
) -> str:
    sql = exploration_verification_sql_literal(deployed_epoch)
    return f'sqlite3 -readonly {db_path} "{sql}"'


def _now_iso() -> str:
    return (
        dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )


def recheck_exploration_count(
    db_path: Path,
    deployed_epoch: int = ISSUE_1451_DEPLOYED_EPOCH,
) -> int:
    """Run the retained literal verification query read-only."""
    return _readonly_count(db_path, exploration_verification_sql_literal(deployed_epoch), ())


def collect_recheck_retention(
    db_path: Path,
    state_dir: Path,
    *,
    executed_at: str | None = None,
    push_audit: str = ISSUE_1451_PUSH_AUDIT,
) -> dict[str, Any]:
    """Retain the literal verification query, timestamp, and result with deployment provenance."""
    receipt = load_deployment_receipt(state_dir)
    deployed_epoch = assert_provenance(receipt, push_audit=push_audit)
    count = recheck_exploration_count(db_path, deployed_epoch)
    verification_sql = exploration_verification_sql_literal(deployed_epoch)
    return {
        "schema": RECHECK_SCHEMA,
        "executed_at": executed_at or _now_iso(),
        "deployment_provenance": {
            "receipt_path": str(state_dir / export.CHALLENGER_DEPLOY_FILE),
            "push_audit": push_audit,
            "deployed_epoch": deployed_epoch,
            "deployment_evidence": receipt["deployment_evidence"],
            "published_commit": receipt.get("published_commit"),
            "deployed_at": receipt.get("deployed_at"),
        },
        "verification": {
            "sqlite_command": exploration_verification_sqlite_command(db_path, deployed_epoch),
            "sql": verification_sql,
            "result": count,
            "min_qualifying_switches": MIN_QUALIFYING_EXPLORATION_SWITCHES,
        },
    }


def _readonly_count(db_path: Path, sql: str, epoch: int | tuple[()]) -> int:
    connection = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        if epoch == ():
            row = connection.execute(sql).fetchone()
        else:
            row = connection.execute(sql, (epoch,)).fetchone()
    finally:
        connection.close()
    if row is None:
        raise ValueError(f"count query returned no row: {sql}")
    return int(row[0])


def one_sided_binomial_upper_tail(*, successes: int, trials: int, null_rate: float) -> float:
    """P(X >= successes | trials, null_rate) using exact binomial probabilities."""
    if trials < 0 or successes < 0 or successes > trials:
        raise ValueError("invalid binomial arguments")
    if null_rate < 0 or null_rate > 1:
        raise ValueError("null_rate must be within [0, 1]")
    if successes == 0:
        return 1.0
    tail = 0.0
    for k in range(successes, trials + 1):
        tail += math.comb(trials, k) * (null_rate**k) * ((1 - null_rate) ** (trials - k))
    return tail


def load_deployment_receipt(state_dir: Path) -> dict[str, Any]:
    path = state_dir / export.CHALLENGER_DEPLOY_FILE
    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ValueError(f"missing or malformed {export.CHALLENGER_DEPLOY_FILE}: {exc}") from exc
    if not isinstance(receipt, dict):
        raise ValueError(f"{export.CHALLENGER_DEPLOY_FILE} must be an object")
    return receipt


def assert_provenance(receipt: dict[str, Any], *, push_audit: str = ISSUE_1451_PUSH_AUDIT) -> int:
    """Require the verified deployment receipt and return its deployed epoch."""
    deployed_epoch = receipt.get("deployed_epoch")
    if not isinstance(deployed_epoch, int) or deployed_epoch <= 0:
        raise ValueError("deployment receipt lacks a positive deployed_epoch")
    evidence = receipt.get("deployment_evidence")
    if not isinstance(evidence, str) or push_audit not in evidence:
        raise ValueError(f"deployment_evidence must reference GitHub push audit {push_audit!r}")
    if deployed_epoch != ISSUE_1451_DEPLOYED_EPOCH:
        raise ValueError(
            f"deployed_epoch {deployed_epoch} does not match verified epoch "
            f"{ISSUE_1451_DEPLOYED_EPOCH}"
        )
    return deployed_epoch


def collect_observation(
    db_path: Path,
    state_dir: Path,
    *,
    executed_at: str | None = None,
    push_audit: str = ISSUE_1451_PUSH_AUDIT,
) -> dict[str, Any]:
    """Run retained queries, evaluate the binomial rule, and attach deployment provenance."""
    receipt = load_deployment_receipt(state_dir)
    deployed_epoch = assert_provenance(receipt, push_audit=push_audit)

    post_exploration = _readonly_count(db_path, EXPLORATION_COUNT_SQL, deployed_epoch)
    post_family = _readonly_count(db_path, FAMILY_DENOMINATOR_SQL, deployed_epoch)
    pre_exploration = _readonly_count(db_path, EXPLORATION_PRE_DEPLOY_SQL, deployed_epoch)
    pre_family = _readonly_count(db_path, FAMILY_PRE_DEPLOY_SQL, deployed_epoch)

    if pre_family <= 0:
        raise ValueError("pre-deploy route_weights-family denominator is zero")
    null_rate = pre_exploration / pre_family
    p_value = one_sided_binomial_upper_tail(
        successes=post_exploration, trials=post_family, null_rate=null_rate
    )
    passes = (
        post_exploration >= MIN_QUALIFYING_EXPLORATION_SWITCHES
        and post_family >= MIN_POST_FAMILY
        and p_value < ALPHA
    )

    verification_sql = exploration_verification_sql_literal(deployed_epoch)
    return {
        "schema": SCHEMA,
        "executed_at": executed_at or _now_iso(),
        "deployment_provenance": {
            "receipt_path": str(state_dir / export.CHALLENGER_DEPLOY_FILE),
            "push_audit": push_audit,
            "deployed_epoch": deployed_epoch,
            "deployment_evidence": receipt["deployment_evidence"],
            "published_commit": receipt.get("published_commit"),
            "deployed_at": receipt.get("deployed_at"),
        },
        "verification": {
            "sqlite_command": exploration_verification_sqlite_command(db_path, deployed_epoch),
            "sql": verification_sql,
            "result": post_exploration,
            "min_qualifying_switches": MIN_QUALIFYING_EXPLORATION_SWITCHES,
        },
        "queries": {
            "exploration_post_deploy": {
                "sql": EXPLORATION_COUNT_SQL,
                "parameter": deployed_epoch,
                "literal_sql": verification_sql,
                "result": post_exploration,
            },
            "family_denominator_post_deploy": {
                "sql": FAMILY_DENOMINATOR_SQL,
                "parameter": deployed_epoch,
                "result": post_family,
            },
            "exploration_pre_deploy": {
                "sql": EXPLORATION_PRE_DEPLOY_SQL,
                "parameter": deployed_epoch,
                "result": pre_exploration,
            },
            "family_denominator_pre_deploy": {
                "sql": FAMILY_PRE_DEPLOY_SQL,
                "parameter": deployed_epoch,
                "result": pre_family,
            },
        },
        "baseline": {
            "exploration_count": pre_exploration,
            "family_count": pre_family,
            "rate": null_rate,
        },
        "post_deploy": {
            "exploration_count": post_exploration,
            "family_count": post_family,
            "rate": (post_exploration / post_family if post_family else None),
        },
        "decision": {
            "rule": (
                "post-deploy exploration count >= 4 and one-sided binomial "
                "P(X >= k | n, baseline_rate) < 0.05 with n >= 9"
            ),
            "alpha": ALPHA,
            "min_post_family": MIN_POST_FAMILY,
            "min_qualifying_exploration_switches": MIN_QUALIFYING_EXPLORATION_SWITCHES,
            "p_value": p_value,
            "pass": passes,
        },
    }


def write_observation(state_dir: Path, observation: dict[str, Any]) -> Path:
    target = state_dir / CHALLENGER_OBSERVATION_FILE
    export.write_document(target, observation)
    return target


def _selftest() -> None:
    import tempfile

    receipt = {
        "branch": export.EXPORT_BRANCH,
        "challenger_filter": export.CHALLENGER_FILTER,
        "published_commit": "a" * 40,
        "generated_at": "2026-11-05T10:00:00Z",
        "deployed_at": "2026-11-05T11:00:00Z",
        "deployed_epoch": ISSUE_1451_DEPLOYED_EPOCH,
        "deployment_evidence": f"publication-audit/{ISSUE_1451_PUSH_AUDIT}/successful-push",
    }

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        state = root / "state"
        state.mkdir()
        db_path = root / "orchestrator.db"
        export.write_document(state / export.CHALLENGER_DEPLOY_FILE, receipt)

        with sqlite3.connect(db_path) as connection:
            connection.execute(
                "CREATE TABLE agent_switches (source TEXT, delegation_source TEXT, "
                "switched_ts INTEGER)"
            )
            epoch = ISSUE_1451_DEPLOYED_EPOCH
            for _ in range(2):
                connection.execute(
                    "INSERT INTO agent_switches VALUES ('policy', 'route_weights_exploration', ?)",
                    (epoch - 3600,),
                )
            for _ in range(52):
                connection.execute(
                    "INSERT INTO agent_switches VALUES ('policy', 'route_weights', ?)",
                    (epoch - 7200,),
                )
            for _ in range(4):
                connection.execute(
                    "INSERT INTO agent_switches VALUES ('policy', 'route_weights_exploration', ?)",
                    (epoch + 60,),
                )
            for _ in range(5):
                connection.execute(
                    "INSERT INTO agent_switches VALUES ('policy', 'route_weights', ?)",
                    (epoch + 120,),
                )

        observation = collect_observation(db_path, state, executed_at="2026-12-11T00:00:00Z")
        assert observation["queries"]["exploration_post_deploy"]["result"] == 4
        assert observation["queries"]["family_denominator_post_deploy"]["result"] == 9
        assert observation["verification"]["result"] == 4
        assert observation["verification"]["sql"] == exploration_verification_sql_literal(epoch)
        assert observation["baseline"]["exploration_count"] == 2
        assert observation["baseline"]["family_count"] == 54
        p_value = observation["decision"]["p_value"]
        assert abs(p_value - 0.00020406706622840492) < 1e-12, p_value
        assert observation["decision"]["pass"] is True
        assert recheck_exploration_count(db_path, epoch) == 4

        recheck_retention = collect_recheck_retention(
            db_path, state, executed_at="2026-12-11T00:00:01Z"
        )
        assert recheck_retention["verification"]["result"] == 4
        assert recheck_retention["deployment_provenance"]["push_audit"] == ISSUE_1451_PUSH_AUDIT
        recheck_path = write_observation(state, recheck_retention)
        assert json.loads(recheck_path.read_text(encoding="utf-8")) == recheck_retention

        path = write_observation(state, observation)
        assert path.exists()
        again = json.loads(path.read_text(encoding="utf-8"))
        assert again == observation

    with tempfile.TemporaryDirectory() as audit_refusal:
        refusal_state = Path(audit_refusal) / "state"
        refusal_state.mkdir()
        bad_receipt = {
            **receipt,
            "deployment_evidence": "missing-audit",
        }
        export.write_document(refusal_state / export.CHALLENGER_DEPLOY_FILE, bad_receipt)
        try:
            collect_observation(db_path, refusal_state)
        except ValueError as exc:
            assert "push audit" in str(exc)
        else:
            raise AssertionError("expected push-audit refusal")

    print("hosted_exploration_evidence.py selftest: OK")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--feedback-db", type=Path)
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=Path.home() / ".codex" / "orchestrator",
        help="directory holding route-weights-challenger-deployment.json",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help=f"retain the observation under {CHALLENGER_OBSERVATION_FILE}",
    )
    parser.add_argument(
        "--recheck",
        action="store_true",
        help="run the retained literal exploration count query only",
    )
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args()
    if args.selftest:
        _selftest()
        return 0

    db_path = args.feedback_db or feedback.resolve_db_path()
    if args.recheck:
        if args.write:
            try:
                retention = collect_recheck_retention(db_path, args.state_dir)
            except (OSError, ValueError, sqlite3.Error) as exc:
                print(f"hosted exploration recheck refused: {exc}", file=sys.stderr)
                return 1
            count = int(retention["verification"]["result"])
            print(json.dumps(retention, sort_keys=True))
            if count < MIN_QUALIFYING_EXPLORATION_SWITCHES:
                return 2
            write_observation(args.state_dir, retention)
            return 0
        try:
            count = recheck_exploration_count(db_path)
        except (OSError, ValueError, sqlite3.Error) as exc:
            print(f"hosted exploration recheck refused: {exc}", file=sys.stderr)
            return 1
        command = exploration_verification_sqlite_command(db_path, ISSUE_1451_DEPLOYED_EPOCH)
        payload = {
            "executed_at": _now_iso(),
            "sqlite_command": command,
            "result": count,
            "min_qualifying_switches": MIN_QUALIFYING_EXPLORATION_SWITCHES,
        }
        print(json.dumps(payload, sort_keys=True))
        return 0 if count >= MIN_QUALIFYING_EXPLORATION_SWITCHES else 2

    try:
        observation = collect_observation(db_path, args.state_dir)
    except (OSError, ValueError, sqlite3.Error) as exc:
        print(f"hosted exploration evidence refused: {exc}", file=sys.stderr)
        return 1
    if args.write:
        write_observation(args.state_dir, observation)
    print(json.dumps(observation, sort_keys=True))
    return 0 if observation["decision"]["pass"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
