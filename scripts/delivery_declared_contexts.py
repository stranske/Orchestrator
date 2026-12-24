#!/usr/bin/env python3
"""Maint 71's consumer-declared context rule (stranske/Workflows#3847), as testable Python.

GitHub branch protection does not enforce `.github/config/required-contexts.json`; Maint 71 reads
that file from the consumer's default branch and applies its own rule before merging a generated
delivery. This module mirrors `.github/scripts/consumer_sync/sync_pr_merge_contract.js`
(`classifyDeclaredContexts` / `classifySyncPrChecks`) so consumer repos can replay historical check
results without calling Workflows.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

ALLOWED_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})
CONSUMER_REQUIRED_CONTEXTS_PATH = ".github/config/required-contexts.json"


def _check_run_timestamp(check: Mapping[str, Any]) -> float:
    for key in ("completed_at", "started_at"):
        raw = check.get(key)
        if not raw:
            continue
        try:
            return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
    return 0.0


def latest_check_runs_by_name(check_runs: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(check_runs, key=_check_run_timestamp, reverse=True)
    seen: dict[str, dict[str, Any]] = {}
    for check in ordered:
        name = str(check.get("name") or "").strip()
        if name and name not in seen:
            seen[name] = dict(check)
    return list(seen.values())


def _is_github_actions_check_run(check: Mapping[str, Any]) -> bool:
    app = check.get("app")
    if isinstance(app, Mapping):
        return str(app.get("slug") or "").strip() == "github-actions"
    return False


def _normalize_names(names: Sequence[str]) -> list[str]:
    out = {str(name).strip() for name in names if str(name).strip()}
    return sorted(out)


def classify_declared_contexts(
    *,
    check_runs: Sequence[Mapping[str, Any]],
    declared_contexts: Sequence[str],
) -> dict[str, Any]:
    """Classify each declared name against the latest check-run of that name on the head."""
    latest_checks = latest_check_runs_by_name(check_runs)
    latest_by_name = {str(check.get("name") or "").strip(): check for check in latest_checks}
    actions_still_running = any(
        _is_github_actions_check_run(check) and check.get("status") != "completed"
        for check in latest_checks
    )

    failed: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    never_started: list[str] = []
    passed: list[str] = []

    for name in _normalize_names(declared_contexts):
        check = latest_by_name.get(name)
        if check is None:
            if actions_still_running:
                pending.append({"name": name, "status": "not_started"})
            else:
                never_started.append(name)
            continue
        if check.get("status") != "completed":
            pending.append(dict(check))
            continue
        conclusion = str(check.get("conclusion") or "").lower()
        if conclusion not in ALLOWED_CONCLUSIONS:
            failed.append(dict(check))
        else:
            passed.append(name)

    return {
        "passed": passed,
        "failed": failed,
        "pending": pending,
        "never_started": never_started,
    }


def declared_contexts_block_merge(classification: Mapping[str, Any]) -> bool:
    """True when Maint 71 must not merge on declared-context evidence alone."""
    return bool(
        classification.get("failed")
        or classification.get("pending")
        or classification.get("never_started")
    )


def parse_consumer_required_contexts(text: str) -> dict[str, Any]:
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as error:
        return {"state": "unparseable", "contexts": [], "error": f"invalid JSON: {error.msg}"}

    names = payload
    if isinstance(payload, Mapping) and not isinstance(payload, list):
        raw = payload.get("required_contexts", payload.get("contexts"))
        names = raw
    if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
        return {
            "state": "unparseable",
            "contexts": [],
            "error": "expected a list of check names, or an object with a required_contexts list",
        }
    return {"state": "declared", "contexts": _normalize_names(names), "error": ""}


def load_consumer_required_contexts(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"state": "none", "contexts": [], "error": ""}
    return parse_consumer_required_contexts(path.read_text(encoding="utf-8"))


def _selftest() -> None:
    skipped_run = [
        {
            "name": "orchestrator node tests",
            "status": "completed",
            "conclusion": "skipped",
            "app": {"slug": "github-actions"},
        }
    ]
    ok = classify_declared_contexts(
        check_runs=skipped_run, declared_contexts=["orchestrator node tests"]
    )
    assert ok["passed"] == ["orchestrator node tests"] and not ok["failed"], ok

    failed_run = [
        {
            "name": "python ci shard 1/6 / typecheck-mypy",
            "status": "completed",
            "conclusion": "failure",
            "app": {"slug": "github-actions"},
        }
    ]
    bad = classify_declared_contexts(
        check_runs=failed_run,
        declared_contexts=["python ci shard 1/6 / typecheck-mypy"],
    )
    assert len(bad["failed"]) == 1 and declared_contexts_block_merge(bad), bad

    # DELIBERATE BREAK -> REVERT: drop skipped from ALLOWED_CONCLUSIONS and the case above fails.
    missing = classify_declared_contexts(check_runs=[], declared_contexts=["missing-check"])
    assert missing["never_started"] == ["missing-check"] and declared_contexts_block_merge(missing)


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    _selftest()
    print("OK")
