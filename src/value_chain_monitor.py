#!/usr/bin/env python3
"""Read demand independently of invocations and name the first broken value-chain step.

This is the data section of switch_review, not a second auditor or event store.
Collectors return None on absent/incomplete evidence; a measured zero requires a
complete population. Reads use existing ledger events, Brain rows and fleet issues.

The `outcome` step reads what became of an acted-on run from `outcomes` when the
report is made, never from the influence edge's cached copy (see `_brain`), and
classifies it as `capability_effectiveness` does, with `feedback`'s predicates. An
edge onto a role run is not acted on; it is counted beside `acted_on`. Only a terminal
outcome is the `outcome` step, and a learning-excluded one, one awaiting the sweep, one that never
merges and an open one are counted beside it. A run that never merges is scored by verdict in
`capability_effectiveness` (owner decision 2026-10-12), never at this merges-only step. `works` needs a durable
success (`outcome_success`). windowed-capacity-policy reads opener-core's agent choices; the lane
relay it used to read retired on 2026-11-09, and its Brain edges are history, not counted there.
The tick writes the readable section to
`switch-review.md`, the file a capability verdict cites (CLAUDE.md §6).
"""

from __future__ import annotations

import argparse
import functools
import json
import math
import os
import re
import sqlite3
import sys
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, NamedTuple

import capabilities
import capability_effectiveness
import feedback
import review_outcomes
import runtime_ac
from research_scheduler import ROUTED_STARVED_CELLS_SQL

# Recurrence fixtures write isolated ledgers; tests monkeypatch capabilities.register/heartbeat.
_register_capability = capabilities.register
_capability_heartbeat = capabilities.heartbeat

CAPABILITY_ID = "value-chain-monitor"
PROPENSITY_CAPABILITY = "capability-propensity"
WINDOW_DAYS = 90
# What an accepted edge's target can say, as `capability_effectiveness._classify` names it, and the
# row field each class is counted in. An association is set aside at the `acted_on` step (2026-10-12,
# owner decision): an edge onto a role run is not a run acting on the capability's output, because
# the run that took the role's advice carries the capability's own edge. Every other class is an
# acted-on run, and `terminal` is the `outcome` step itself. An edge onto an abcd experiment MEMBER
# run is set aside at the same step (2026-10-12): the member is the experiment's own arm, not a run
# acting on its result. A winner is acted on through its synthesis run, or, for a producer winner
# (no synthesis), through its delivery PR's keepalive run (synthesis_promotion._mirror_producer_delivery).
CLASS_FIELDS = {
    "association": "acted_on_associations",
    "no_outcome_path": "acted_on_member_runs",
    "terminal": "outcome",
    "excluded": "outcome_excluded",
    "awaiting_sweep": "outcome_awaiting_sweep",
    "no_merge": "outcome_no_merge",
    "open": "outcome_open",
}
# The acted-on runs, partitioned by what became of them.
ACTED_ON_SET_ASIDE = ("association", "no_outcome_path")
OUTCOME_SPLIT = tuple(f for c, f in CLASS_FIELDS.items() if c not in ACTED_ON_SET_ASIDE)
# Printed beside a step: (step, row field, label, legend). Labels as `capability_effectiveness` prints.
SET_ASIDE = (
    (
        "acted_on",
        "acted_on_associations",
        "assoc",
        "edges onto role runs, whose outcome is a copy of the acting run's; never counted as "
        "acted on.",
    ),
    (
        "acted_on",
        "acted_on_member_runs",
        "member",
        "edges onto experiment member runs, which never push; a winner is acted on through its "
        "synthesis run or its delivery PR's run. Never counted as acted on.",
    ),
    (
        "outcome",
        "outcome_excluded",
        "excl",
        "acted-on runs whose outcome is in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES; "
        "counted, never scored.",
    ),
    (
        "outcome",
        "outcome_awaiting_sweep",
        "sweep",
        "merges the durability sweep has not judged yet; they resolve, so they wait.",
    ),
    (
        "outcome",
        "outcome_no_merge",
        "nomerge",
        "runs that never merge; scored by capability_effectiveness's no-merge verdict rate, "
        "never at this step.",
    ),
    ("outcome", "outcome_open", "open", "acted-on runs with no outcome recorded yet."),
    (
        "outcome",
        "outcome_ungraded",
        "ungraded",
        "review-outcomes: acted-on judge runs no rule grades (no decision recorded, or repair, "
        "evidence or park); counted, never scored.",
    ),
)
STRATEGY_CAPABILITY = "strategy-experiments"
# Explicit dependence, not a guess from a capability name or lack of heartbeats.
INPUT_FLAGS = {
    "role-triage": ("ORCH_DISPATCH_LANE", "ORCH_TRIAGE_CONSUME"),
    "issue-readiness": ("ORCH_DISPATCH_LANE",),
    # The other judgment roles' declared consumers (dispatcher.plan_dispatch, epic_lane's
    # dispatch prompts, the redirect rails) run only inside the tick's dispatch lane, shadowed
    # since 2026-09-03. Until 2026-10-17 nothing printed that, so their rows read not_acted_on or
    # unmeasured instead of input_off, and the 2026-09-03 switch flip surfaced nowhere.
    # `tests/test_lane_moment_bindings.py` pins the rule: every role except the adjudicator,
    # whose consumer is the closer lane, names its switch here.
    # `role-decomposer`, `role-redirect` and `role-prompt` left this table and SITUATION_QUERIES on
    # 2026-11-28, when all three were retired (capabilities.DECLARED_RETIREMENTS): `report` skips a
    # retired row, so their entries could never be read. Stall demand stays in the watch sweep's own
    # redirect-sweep.json.
    "redirect-plan": ("ORCH_DISPATCH_LANE",),
    "redirect-policy": ("ORCH_DISPATCH_LANE",),
    "comparative-tilt": ("ORCH_LOCAL_COMPARATIVE",),
    # 2026-12-06: the producer fields the pair arm, so the producer's switch is an input as well.
    STRATEGY_CAPABILITY: ("ORCH_STRATEGY_EXPERIMENT", "ORCH_EXPERIMENT_PRODUCER"),
}


def _flag_is_off(flag: str, raw: Any) -> bool:
    """Return True when an observed environment value disables `flag`; missing stays unknown."""
    if raw is None:
        return False
    if flag == "ORCH_LOCAL_COMPARATIVE":
        return str(raw).strip().lower() in {"0", "false", "no", "off"}
    return str(raw).lower() in {"0", "false"}


def _state_dir() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR", str(Path.home() / ".codex" / "orchestrator")))


def _open_issues(inputs: dict[str, Any]) -> int | None:
    issues = inputs.get("fleet_issues")
    return None if issues is None else sum(i["state"] == "OPEN" for i in issues)


def _disputes(inputs: dict[str, Any]) -> int | None:
    # The adjudicator's situation is the persisted verifier disputes in the window, counted from
    # the Brain (`_dispute_count`), never from events its own selector wrote: a selector that does
    # not fire would make the row read "no situation" however many disputes exist. None is unread,
    # 0 is a readable Brain holding none.
    return inputs.get("disputes")


def _closer_core_rounds(now: int, path: Path | None = None) -> dict[str, Any] | None:
    """Existing journal: latest fleet + scope demand, windowed rounds and dispositions."""
    usable_actions = {
        "close-pass",
        "close-met",
        "followup",
        "request-verify",
        "rerequest-verify",
        "await-verdict",
        "complete",
    }
    try:
        rounds = []
        for line in (path or _state_dir() / "closer-core/rounds.jsonl").read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            stamp = int(datetime.fromisoformat(row["ts"].replace("Z", "+00:00")).timestamp())
            if now - WINDOW_DAYS * 86400 <= stamp <= now:
                if not isinstance(row["items"], list) or any(
                    not isinstance(item, dict) for item in row["items"]
                ):
                    return None
                rounds.append((stamp, row))
        demand = None
        if rounds:
            latest = max(rounds, key=lambda entry: entry[0])[1]
            summary = latest["summary"]
            fleet = re.search(r"\bfleet demand (\d+)\b", summary)
            scope = re.search(r"\btargets (\d+)\b", summary)
            errors = re.search(r"\bread errors (\d+)\b", summary)
            if fleet and scope and errors and int(errors[1]) == 0:
                demand = int(fleet[1]) + int(scope[1])
        return {
            "demand": demand,
            "invocation_count": sum(bool(row["items"]) for _, row in rounds),
            "usable": len(
                {
                    item["target"]
                    for _, row in rounds
                    for item in row["items"]
                    if item.get("action") in usable_actions
                }
            ),
        }
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def _closer_core_situations(inputs: dict[str, Any]) -> int | None:
    return (inputs.get("closer_core") or {}).get("demand")


def _closer_core_outcomes(db: Path, since: int, now: int) -> dict[str, int] | None:
    """record_outcomes tags validated decisions; these are closures, not PR-delivery edges."""
    try:
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            con.row_factory = sqlite3.Row
            rows = [
                dict(row)
                for row in con.execute(
                    "SELECT r.run_id, o.adjudicated_verdict, o.verifier_verdict, "
                    "o.durability, o.merged, o.failure_class FROM runs r "
                    "LEFT JOIN outcomes o ON o.run_id=r.run_id "
                    "WHERE r.run_id GLOB 'closer-core:*' AND r.task_type='issue_closure' "
                    "AND r.source='orchestrator_local' AND r.mode='deterministic' "
                    "AND r.ts BETWEEN ? AND ? AND EXISTS (SELECT 1 FROM completion_events ce "
                    "WHERE ce.run_id=r.run_id AND ce.capability_id='closer-core' "
                    "AND ce.capability_version_id IS NOT NULL AND ce.capability_version_id!='' "
                    "AND ce.validation_status='accepted' AND ce.event_type='decision' "
                    "AND ce.phase='decision')",
                    (since, now),
                )
            ]
        return _classified_outcomes(rows)
    except (OSError, sqlite3.Error):
        return None


def _classified_outcomes(rows: list[dict[str, Any]]) -> dict[str, int]:
    """acted_on, its outcome classes and the durable successes of Brain outcome rows, by the one classifier."""
    classified = [(capability_effectiveness._classify(row), row) for row in rows]
    classes = Counter(kind for kind, _ in classified)
    return {
        "acted_on": len(rows),
        **{field: classes[kind] for kind, field in CLASS_FIELDS.items()},
        "outcome_success": sum(
            kind == "terminal"
            and row["adjudicated_verdict"] == "PASS"
            and row["durability"] == "durable"
            and row["verifier_verdict"] not in feedback.VERIFIER_FAILURES
            for kind, row in classified
        ),
    }


def _local_loop_prs(gh_fn: Callable | None, since: int) -> list[str] | None:
    """The local loop's situation population, read from GitHub and not from the loop: every PR labelled
    `agents:local-loop` (a local start, opener-core) created in the window, whatever became of it. A PR the
    loop never ticked still counts here, so a silent loop reads `not_invoked`, never `no_situation`. None on
    any failed, errored or partial page, and without a reader."""
    if gh_fn is None:
        return None
    import local_loop  # noqa: PLC0415

    day = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%d")
    q = f"is:pr label:{local_loop.LABEL} user:{local_loop.OWNER} created:>={day} {local_loop.search_scope()}"
    out: list[str] = []
    cursor = None
    seen: set[str] = set()
    while True:
        after = ",after:" + json.dumps(cursor) if cursor else ""
        query = (
            "query {search(type:ISSUE,first:100,query:"
            + json.dumps(q.strip())
            + after
            + "){pageInfo{hasNextPage endCursor}nodes{... on PullRequest{number repository{nameWithOwner}}}}}"
        )
        ok, raw, _err = gh_fn(["api", "graphql", "-f", "query=" + query])
        if not ok:
            return None
        try:
            data = json.loads(raw)
            if data.get("errors"):
                return None
            connection = data["data"]["search"]
            out += [
                f"{n['repository']['nameWithOwner']}#{n['number']}"
                for n in connection["nodes"]
                if n and local_loop.included_repo(n["repository"]["nameWithOwner"])
            ]
            if not connection["pageInfo"]["hasNextPage"]:
                return out
            cursor = connection["pageInfo"]["endCursor"]
            if not cursor or cursor in seen:
                return None
            seen.add(cursor)
        except (KeyError, TypeError, ValueError):
            return None


def _local_loop_rounds(since: int, state_dir: Path | None = None) -> dict[str, list[str]] | None:
    """The loop's own state (`local_loop.STATE_DIR`, resolved as closer-core's journal is): PRs it ran at least one round on, updated in the window
    (invoked), and those it finished (`status` done: green, its tasks verified on that head: usable).
    """
    import local_loop  # noqa: PLC0415

    try:
        invoked, done = set(), set()
        root = state_dir or Path(
            os.environ.get("ORCH_LOCAL_LOOP_STATE", str(_state_dir() / "local-loop"))
        )
        for path in sorted(root.glob("*.json")):
            st = json.loads(path.read_text())
            target = st.get("target")
            if not isinstance(target, str) or not local_loop.included_target(target):
                continue
            # the window is the PR's arrival (state created), as demand's is the PR's creation
            if not st.get("rounds") or float(st.get("created") or 0) < since:
                continue
            invoked.add(target)
            if st.get("status") == "done":
                done.add(target)
        return {"invoked": sorted(invoked), "done": sorted(done)}
    except (OSError, ValueError, TypeError, AttributeError):
        return None


def _joined_delivery_outcome(
    con: sqlite3.Connection, target: str, *, case_insensitive: bool = False
) -> dict[str, Any] | None:
    target_match = "r.target=? COLLATE NOCASE" if case_insensitive else "r.target=?"
    row = con.execute(
        "SELECT r.run_id, o.adjudicated_verdict, o.verifier_verdict, o.durability, "
        "o.merged, o.failure_class FROM runs r LEFT JOIN outcomes o ON o.run_id=r.run_id "
        f"WHERE {target_match} OR r.run_id GLOB ? "
        "ORDER BY (o.run_id IS NOT NULL) DESC, r.ts DESC LIMIT 1",
        (target, f"keepalive:{target}:*"),
    ).fetchone()
    return None if row is None else dict(row)


def _local_loop_outcomes(db: Path, targets: list[str]) -> dict[str, int] | None:
    """What became of the PRs the loop finished, from the Brain, classified as closer-core's outcomes are.

    A loop round is a LOCAL dispatcher run (`<repo>_<n>-<agent>-<ns>`, mode local, target = the PR), not a
    `keepalive:<repo>#<n>:<agent>` run: that id is hosted keepalive's. Reading only the keepalive id saw a
    PR only when it had ALSO been through hosted keepalive (7 of 15 finished PRs on 2026-11-10, a partly
    different 7 from those with graded local runs). One row per PR: its latest run that carries an
    outcome, else its latest run. A finished PR with no run yet is not acted on.
    """
    try:
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            con.row_factory = sqlite3.Row
            rows = [row for target in targets if (row := _joined_delivery_outcome(con, target))]
        return _classified_outcomes(rows)
    except (OSError, sqlite3.Error):
        return None


def _local_loop_situations(inputs: dict[str, Any]) -> int | None:
    """Labelled PRs from GitHub, plus PRs the loop ran in the same window: a hand-off to hosted keepalive
    removes `agents:local-loop`, and the PR it handed off was still a situation. Invocation is therefore
    never above demand, and a loop whose only PR was handed off never reads no_situation."""
    prs = inputs.get("local_loop_prs")
    if prs is None:
        return None
    return len(set(prs) | set((inputs.get("local_loop") or {}).get("invoked") or ()))


def _core_journal(path: Path, now: int, *, since: int | None = None) -> list[dict[str, Any]] | None:
    """One external core's round journal (`~/.codex/orchestrator/<core>/rounds.jsonl`), the rounds in the
    window. A missing or unreadable file, a malformed line, or a round without a list of item dicts is
    None (unmeasured); a readable file with no rounds in the window is [] (a measured zero). Never one
    sentinel for both."""
    if since is None:
        since = now - WINDOW_DAYS * 86400
    try:
        rounds = []
        for line in path.read_text().splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            stamp = int(datetime.fromisoformat(row["ts"].replace("Z", "+00:00")).timestamp())
            if not since <= stamp <= now:
                continue
            if not isinstance(row["items"], list) or any(
                not isinstance(item, dict) for item in row["items"]
            ):
                return None
            rounds.append(row)
        return rounds
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


# opener-core: a start (or the one retry), and a started issue still waiting for its PR. `starting` keeps
# an issue started just before the window an invocation, so usable is never above invocation.
OPENER_INVOKED_ACTIONS = frozenset({"start", "retry-start", "starting"})
# A PR linked to the started issue: found by the watch, or re-observed from the core's own cache. An
# invite PR (`invite-pr-opened`) is the core's own placeholder for a remote start, not the agent's work.
OPENER_USABLE_ACTIONS = frozenset({"pr-linked", "already-pr_linked"})


def _opener_core_rounds(now: int, path: Path | None = None) -> dict[str, list[str]] | None:
    """opener-core's journal: the issues it considered (each round's candidate items, the ones with no
    `phase`), the issues it started, and the started issues that got a linked PR. Situations are the
    candidates plus the started issues, so invocation is never above demand."""
    rounds = _core_journal(path or _state_dir() / "opener-core/rounds.jsonl", now)
    if rounds is None:
        return None
    candidates, invoked, linked = set(), set(), set()
    for row in rounds:
        for item in row["items"]:
            target = item.get("target")
            if not isinstance(target, str) or not target:
                continue
            action = item.get("action")
            if not item.get("phase"):
                candidates.add(target)
            if action in OPENER_INVOKED_ACTIONS:
                invoked.add(target)
            if action in OPENER_USABLE_ACTIONS:
                linked.add(target)
    return {
        "demand": sorted(candidates | invoked),
        "invoked": sorted(invoked),
        "usable": sorted(linked & invoked),
    }


def _closer_core_targets(now: int, path: Path | None = None) -> list[str] | None:
    """Every source issue closer-core's rounds in the window carried, whatever it did with it: the issues
    the opener lane has handed over. None when the journal is unread."""
    rounds = _core_journal(path or _state_dir() / "closer-core/rounds.jsonl", now)
    if rounds is None:
        return None
    return sorted(
        {
            item["target"]
            for row in rounds
            for item in row["items"]
            if isinstance(item.get("target"), str) and item["target"]
        }
    )


def _issue_closures(
    db: Path, since: int, now: int, targets: list[str]
) -> dict[str, dict[str, Any]] | None:
    """closer-core's latest versioned `issue_closure` Brain row per issue; None when unread."""
    try:
        rows: dict[str, dict[str, Any]] = {}
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            con.row_factory = sqlite3.Row
            for target in targets:
                row = con.execute(
                    "SELECT r.run_id, o.adjudicated_verdict, o.verifier_verdict, "
                    "o.durability, o.merged, o.failure_class FROM runs r "
                    "LEFT JOIN outcomes o ON o.run_id=r.run_id "
                    "WHERE r.target=? AND r.run_id GLOB 'closer-core:*' "
                    "AND r.task_type='issue_closure' "
                    "AND r.source='orchestrator_local' AND r.mode='deterministic' "
                    "AND r.ts BETWEEN ? AND ? AND EXISTS (SELECT 1 FROM completion_events ce "
                    "WHERE ce.run_id=r.run_id AND ce.capability_id='closer-core' "
                    "AND ce.capability_version_id IS NOT NULL AND ce.capability_version_id!='' "
                    "AND ce.validation_status='accepted' AND ce.event_type='decision' "
                    "AND ce.phase='decision') ORDER BY r.ts DESC LIMIT 1",
                    (target, since, now),
                ).fetchone()
                if row is not None:
                    rows[target] = dict(row)
        return rows
    except (OSError, sqlite3.Error):
        return None


def _opener_core_outcomes(
    db: Path, since: int, now: int, targets: list[str]
) -> dict[str, int] | None:
    """What became of the issues opener-core handed to the closer lane: closer-core's versioned
    `issue_closure` Brain rows for those issues (the rows `_closer_core_outcomes` counts), one per issue
    (its latest), by the one classifier. `acted_on` is the handed-over issues, and the ones with no closure
    row yet are `outcome_open`, so the split still partitions acted_on and the break reads waiting.
    """
    rows = _issue_closures(db, since, now, targets)
    if rows is None:
        return None
    counted = _classified_outcomes(list(rows.values()))
    counted["acted_on"] = len(targets)
    counted["outcome_open"] += len(targets) - len(rows)
    return counted


# windowed-capacity-policy (owner decision 2026-12-22). Its row read the lane relay's pacing log, whose
# relay retired on 2026-11-09: the last line is 2026-11-10, so the row printed the same 548 / 497 / 340
# every week and would have decayed to 0 as the window slid. The policy's live situation is opener-core
# choosing an agent for one issue: `router.choose_mode` reads the windowed capacity and answers with an
# agent, or with a refusal that names what is full. One journal item per choice (`start`, its
# `retry-start`, which asks the router again, or `no-capacity`), so every column counts choices and each step is a subset of the one before.
# Usable: an agent, or a refusal with its reason. Acted on: the started ones (a refusal postpones the
# issue; nothing downstream can grade it). Outcome: closer-core's closure of the started issue, credited
# to the issue's LAST start; a start another one replaced ended without a merge (`no_merge`). It is
# the DELIVERY of the issue, never proof that the capacity reading was the best one; the scope says so.
CAPACITY_START_ACTIONS = frozenset({"start", "retry-start"})
CAPACITY_CHOICE_ACTIONS = CAPACITY_START_ACTIONS | {"no-capacity"}


def _capacity_policy_situations(inputs: dict[str, Any]) -> int | None:
    row = (inputs.get("populations") or {}).get(feedback.RELAY_PACING_CAPABILITY) or {}
    return row.get("demand")


def _capacity_policy_population(db: Path, now: int, path: Path | None = None) -> dict[str, Any]:
    unread = {"demand": None, "usable": None, "situation_chain": _chain_fields(None)}
    rounds = _core_journal(path or _state_dir() / "opener-core/rounds.jsonl", now)
    if rounds is None:
        return unread
    choices = [i for r in rounds for i in r["items"] if i.get("action") in CAPACITY_CHOICE_ACTIONS]
    started = [
        str(i.get("target"))
        for i in choices
        if i["action"] in CAPACITY_START_ACTIONS and i.get("agent")
    ]
    issues = sorted(set(started))
    replaced = len(started) - len(issues)
    refused = [i for i in choices if i["action"] == "no-capacity"]
    named = sum(bool(str(i.get("reason") or "").strip()) for i in refused)
    chain: dict[str, Any] = dict(_chain_fields(None))
    by_target = _issue_closures(db, now - WINDOW_DAYS * 86400, now, issues)
    if by_target is not None:
        chain.update(_classified_outcomes(list(by_target.values())))
        chain["outcome_open"] += len(issues) - len(by_target)
        chain["outcome_no_merge"] += replaced
    chain.update(
        invocation_count=len(choices),
        invocation_scope="opener-core agent choices, each read from the windowed capacity",
        acted_on=len(started),
        success_scope=(
            "started issues closed and judged PASS: the delivery of the issue, not proof that the "
            f"capacity reading was the best one; {len(refused)} refusals postponed their issue, "
            f"{replaced} starts were replaced by a later one"
        ),
    )
    return {
        "demand": len(choices),
        "demand_scope": "opener-core start, retry-start or no-capacity choices since its journal began 2026-11-04",
        "usable": len(started) + named,
        "usable_scope": f"an agent chosen ({len(started)}) or a refusal naming its reason ({named})",
        "situation_chain": chain,
    }


# sync-core dispositions (sync_core.py): not a generated sync PR at all, so not its situation.
SYNC_NOT_SITUATION = "not-a-sync-pr"
# A classification nothing can act on: the read failed, or the checks are still running.
SYNC_NOT_USABLE = frozenset(
    {
        "error",
        "checks-unavailable",
        "comparison-unavailable",
        "verification-unavailable",
        "unclassified",
        "waiting",
    }
)
# Merged, with its blobs compared on main: `delivered` (all match) or `delivered-mismatch`.
SYNC_MERGED = frozenset({"delivered", "delivered-mismatch"})


def _sync_core_rounds(now: int, path: Path | None = None) -> dict[str, int] | None:
    """sync-core's journal, by unique sync PR. Demand: every generated sync PR it observed. Invocation:
    those it classified. Usable: a classification something can act on. Acted on: a hand-off filed to
    the finding's owner, a frozen refresh dispatched, or `ready-for-maint71` (Maint 71 merges it).
    Outcome: an acted-on PR merged (`delivered` or `delivered-mismatch`); success: `delivered`, the
    merged blobs verified identical on main. A PR that merged with no sync-core action is counted
    beside the row (`delivered_unacted`), never as its outcome. A closed-unmerged acted-on PR
    (`superseded`) is `outcome_no_merge`; the rest are `outcome_open`."""
    rounds = _core_journal(path or _state_dir() / "sync-core/rounds.jsonl", now)
    if rounds is None:
        return None
    seen: dict[str, set[str]] = {}
    acted: set[str] = set()
    for row in rounds:
        for item in row["items"]:
            target = item.get("target")
            disposition = item.get("disposition")
            if not isinstance(target, str) or not target or disposition == SYNC_NOT_SITUATION:
                continue
            seen.setdefault(target, set())
            if isinstance(disposition, str) and disposition:
                seen[target].add(disposition)
            if (
                item.get("handoffs")
                or disposition == "ready-for-maint71"
                or any("refresh dispatched" in str(r) for r in item.get("reasons") or ())
            ):
                acted.add(target)
    merged = {t for t, d in seen.items() if d & SYNC_MERGED}
    delivered = {t for t, d in seen.items() if "delivered" in d}
    superseded = {t for t, d in seen.items() if "superseded" in d} - merged
    return {
        "demand": len(seen),
        "invocation_count": sum(bool(d) for d in seen.values()),
        "usable": sum(bool(d - SYNC_NOT_USABLE) for d in seen.values()),
        "acted_on": len(acted),
        "outcome": len(acted & merged),
        "outcome_success": len(acted & delivered),
        "outcome_no_merge": len(acted & superseded),
        "outcome_open": len(acted - merged - superseded),
        "delivered_unacted": len(merged - acted),
    }


def _opener_core_situations(inputs: dict[str, Any]) -> int | None:
    rounds = inputs.get("opener_core")
    return None if rounds is None else len(rounds["demand"])


def _sync_core_situations(inputs: dict[str, Any]) -> int | None:
    return (inputs.get("sync_core") or {}).get("demand")


# coverage-testgen-trigger's delivery is the coverage autopilot (owner decision 2026-12-06): the
# launchd timer `~/.codex/bin/coverage-autopilot.py reconcile` opens one coverage round issue per
# repo below target, dispatches a testgen agent on it through `dispatcher.py delegate --task-type
# testgen`, and books what the merged PR covered from that PR's own CI payload. Its log is the round
# journal: every line starts with an ISO timestamp, and these are the lines that carry a step.
COVERAGE_AUTOPILOT_CAPABILITY = "coverage-testgen-trigger"
COVERAGE_AUTOPILOT_LOG = "coverage_autopilot.log"
COVERAGE_AUTOPILOT_STATE = "coverage_autopilot_state.json"
# A repo the autopilot's coverage READING put below target: a fleet-watch episode opening on main's
# reading, or a track confirmed back at target (it was below in the window to be confirmed back).
# Readings of main CI, not rounds, so a repo below target with no round still counts.
_CA_BELOW = re.compile(
    r"fleet watch: \[(?P<a>[^\]#]+)\] episode opened \(below\)"
    r"|^\[(?P<b>[^\]#]+)(?:#\w+)?\] (?:back )?at target:"
)
# A round: the issue it opened (the URL names the repo), the dispatch of an agent onto it, and the
# outcome it booked from the merged PR's own CI payload.
_CA_OPENED = re.compile(
    r"\] opened issue #\d+\b[^:]*: https://github\.com/(?P<repo>[^/\s]+/[^/\s]+)/issues/(?P<n>\d+)"
)
_CA_DISPATCHED = re.compile(r"\] dispatched (?P<target>[^\s#]+/[^\s#]+#\d+):")
# A round's measurement is keyed by its track and round number. The same key recurs for a lane that
# was retired and reopened, so a plain line always books a NEW measurement; a `(re-measured)` line
# replaces the key's current measurement, and an UNMEASURED line clears it (the autopilot re-measures
# a round only after it could not measure it, so that re-measure is the round's first number).
_CA_OUTCOME = re.compile(
    r"^\[(?P<track>[^\]]+)\] round (?P<round>\d+) outcome(?P<again> \(re-measured\))?: "
    r"(?P<merged>\d+) merged PR\(s\) covered (?P<covered>\d+) of"
)
_CA_UNMEASURED = re.compile(r"^\[(?P<track>[^\]]+)\] round (?P<round>\d+) outcome UNMEASURED")


def log_stamp(text: str) -> int | None:
    """The leading ISO timestamp of an autopilot log line (whole or fractional seconds, either
    offset form), or None when the token is not one."""
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%S.%f%z"):
        try:
            return int(datetime.strptime(text, fmt).timestamp())
        except ValueError:
            continue
    return None


def _coverage_autopilot_rounds(
    now: int, log: Path | None = None, state: Path | None = None
) -> dict[str, Any] | None:
    """The autopilot's rounds in the window, from its own log and state file.

    Demand: distinct repos its coverage reading put below target in the window (log lines above),
    plus any repo the fleet watch reads below target right now (`below_since` or an open
    `episode` in the state file), whether or not a round was opened for it. Invocation: round issues
    opened. Usable: those an agent was dispatched onto (the body passed the repo's format guard and
    the dispatcher took it). `units_covered`/`rounds_measured`: what merged round PRs covered,
    printed beside the row as the autopilot's own measure. None when either file is unread: a
    missing log or state is unmeasured, never a zero; a readable log with nothing in the window is a
    measured zero."""
    log = log or _state_dir() / COVERAGE_AUTOPILOT_LOG
    state = state or _state_dir() / COVERAGE_AUTOPILOT_STATE
    try:
        text = log.read_text(encoding="utf-8", errors="replace")
        repos = json.loads(state.read_text())["fleet_watch"]["repos"]
        if not isinstance(repos, dict):
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    since = now - WINDOW_DAYS * 86400
    below: set[str] = {
        name.split("/", 1)[-1]
        for name, rec in repos.items()
        if isinstance(rec, dict)
        and (
            rec.get("below_since")
            or (isinstance(rec.get("episode"), dict) and rec["episode"].get("kind") == "below")
        )
    }
    opened: dict[str, int] = {}
    dispatched: set[str] = set()
    measurements: list[int] = []  # covered units, one per measured round
    current: dict[tuple[str, str], int] = {}  # (track, round) -> its index in `measurements`
    for line in text.splitlines():
        stamp_text, _, rest = line.partition(" ")
        stamp = log_stamp(stamp_text)
        if stamp is None:
            continue  # a traceback or continuation line carries no step
        if not since <= stamp <= now:
            continue
        hit = _CA_BELOW.search(rest)
        if hit:
            below.add((hit.group("a") or hit.group("b")).strip())
        hit = _CA_OPENED.search(rest)
        if hit:
            opened.setdefault(f"{hit.group('repo')}#{hit.group('n')}", stamp)
        hit = _CA_DISPATCHED.search(rest)
        if hit:
            dispatched.add(hit.group("target"))
        hit = _CA_UNMEASURED.search(rest)
        if hit:
            current.pop((hit.group("track"), hit.group("round")), None)
        hit = _CA_OUTCOME.search(rest)
        if hit and int(hit.group("merged")):
            key = (hit.group("track"), hit.group("round"))
            if hit.group("again") and key in current:
                measurements[current[key]] = int(hit.group("covered"))
            else:
                current[key] = len(measurements)
                measurements.append(int(hit.group("covered")))
    return {
        "demand": len(below),
        "opened": opened,
        "usable": sorted(set(opened) & dispatched),
        "units_covered": sum(measurements),
        "rounds_measured": len(measurements),
    }


def _coverage_autopilot_outcomes(
    db: Path, now: int, opened: Mapping[str, int], usable: list[str]
) -> dict[str, int] | None:
    """What became of the dispatched rounds: per round issue, the latest `testgen` Brain run on it
    started no earlier than an hour before the round opened, by the one classifier. A round with no
    such run was not acted on. None when the Brain is unreadable."""
    try:
        rows = []
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            con.row_factory = sqlite3.Row
            for target in usable:
                row = con.execute(
                    "SELECT r.run_id, o.adjudicated_verdict, o.verifier_verdict, o.durability, "
                    "o.merged, o.failure_class FROM runs r LEFT JOIN outcomes o "
                    "ON o.run_id=r.run_id WHERE r.target=? AND r.task_type='testgen' "
                    "AND r.ts BETWEEN ? AND ? ORDER BY r.ts DESC LIMIT 1",
                    (target, int(opened[target]) - 3600, now),
                ).fetchone()
                if row is not None:
                    rows.append(dict(row))
        return _classified_outcomes(rows)
    except (OSError, sqlite3.Error, KeyError):
        return None


def _coverage_autopilot_situations(inputs: dict[str, Any]) -> int | None:
    return (inputs.get("coverage_autopilot") or {}).get("demand")


ROUTE_WEIGHTS_EXPORT_CAPABILITY = "route-weights-export"
ROUTE_WEIGHTS_DELEGATION_SOURCES = frozenset({"route_weights", "route_weights_exploration"})
COMPARATIVE_TILT_CAPABILITY = "comparative-tilt"
REVIEW_OUTCOMES_CAPABILITY = review_outcomes.CAPABILITY_ID


def _route_weights_export_situations(inputs: dict[str, Any]) -> int | None:
    """Distinct PRs with any hosted `source='policy'` switch in the window; None when unread."""
    switches = inputs.get("policy_switches")
    if switches is None:
        return None
    return len({s["pr_ref"] for s in switches if s.get("pr_ref")})


def _route_weights_export_outcomes(
    switches: list[dict[str, Any]] | None,
) -> dict[str, int | None]:
    """Distinct PRs switched by the hosted policy from the export and their judged durability."""
    fields = ("acted_on", *CLASS_FIELDS.values(), "outcome_success")
    counts: dict[str, int | None] = {field: None for field in fields}
    if switches is None:
        return counts
    acted_rows = [
        s
        for s in switches
        if s.get("pr_ref") and s.get("delegation_source") in ROUTE_WEIGHTS_DELEGATION_SOURCES
    ]
    acted_prs = {s["pr_ref"] for s in acted_rows}
    judged_prs = {
        s["pr_ref"]
        for s in acted_rows
        if str(s.get("durability") or "").lower() in {"durable", "broke_later"}
    }
    broke_prs = {
        s["pr_ref"] for s in acted_rows if str(s.get("durability") or "").lower() == "broke_later"
    }
    durable_prs = {
        s["pr_ref"] for s in acted_rows if str(s.get("durability") or "").lower() == "durable"
    } - broke_prs
    counts["acted_on"] = len(acted_prs)
    counts["outcome"] = len(judged_prs)
    counts["outcome_success"] = len(durable_prs)
    return counts


def _parse_route_decision(raw: Any) -> Mapping[str, Any] | None:
    """Extract a non-empty `route_decision` dict from `runs.routing_metadata`."""
    meta: Any = raw
    if isinstance(raw, str):
        if not raw.strip():
            return None
        try:
            meta = json.loads(raw)
        except (ValueError, TypeError):
            return None
    if not isinstance(meta, Mapping):
        return None
    decision = meta.get("route_decision")
    return decision if isinstance(decision, Mapping) and bool(decision) else None


def _tilt_tier_usable(tilt: Mapping[str, Any]) -> bool:
    """True when `comparative_tilt.tier` carries positive finite `base` and `tilted` sums."""
    tier = tilt.get("tier")
    if not isinstance(tier, list) or not tier:
        return False
    base_sum = 0.0
    tilted_sum = 0.0
    for entry in tier:
        if not isinstance(entry, Mapping):
            return False
        base = entry.get("base")
        tilted = entry.get("tilted")
        if (
            isinstance(base, bool)
            or isinstance(tilted, bool)
            or not isinstance(base, (int, float))
            or not isinstance(tilted, (int, float))
            or not math.isfinite(base)
            or not math.isfinite(tilted)
            or base < 0
            or tilted < 0
        ):
            return False
        base_sum += float(base)
        tilted_sum += float(tilted)
    return base_sum > 0.0 and tilted_sum > 0.0


def _comparative_tilt_counts(
    runs: list[dict[str, Any]] | None,
) -> dict[str, int | None]:
    """Count the comparative-tilt value chain from local implement `runs` and `outcomes` rows."""
    fields = (
        "demand",
        "invocation_count",
        "usable",
        "acted_on",
        *CLASS_FIELDS.values(),
        "outcome_success",
    )
    counts: dict[str, int | None] = {field: None for field in fields}
    if runs is None:
        return counts
    demand = 0
    invocation = 0
    usable = 0
    acted_on = 0
    outcome = 0
    success = 0
    for run in runs:
        if run.get("mode", "local") != "local" or run.get("task_type", "implement") != "implement":
            continue
        decision = _parse_route_decision(run.get("routing_metadata"))
        # An exploration pick carries a decision record since 2026-12-07, but exploration skips
        # pacing and the comparative tilt with it: it is not a situation this capability can meet.
        if decision is None or decision.get("exploration") is True:
            continue
        demand += 1
        tilt = decision.get("comparative_tilt")
        if not (isinstance(tilt, Mapping) and bool(tilt)):
            continue
        invocation += 1
        if not _tilt_tier_usable(tilt):
            continue
        usable += 1
        agent = run.get("agent")
        if not (isinstance(agent, str) and agent.strip()):
            continue
        acted_on += 1
        durability = str(run.get("durability") or "").strip().lower()
        if durability in {"durable", "broke_later"}:
            outcome += 1
            if durability == "durable":
                success += 1
    counts["demand"] = demand
    counts["invocation_count"] = invocation
    counts["usable"] = usable
    counts["acted_on"] = acted_on
    counts["outcome"] = outcome
    counts["outcome_success"] = success
    return counts


def _campaign_chain(batches: list[dict] | None) -> dict[str, Any]:
    """acted_on: batches whose recipe side launched. outcome: those with a verdict. success: those that
    met the owner's bar, faster with no more repairs (`campaign_trial.batch_verdicts`)."""
    fields = ("acted_on", *CLASS_FIELDS.values(), "outcome_success")
    if batches is None:
        return dict.fromkeys(fields)
    ran = [b for b in batches if b["verdict"] != "never_launched"]
    judged = [b for b in ran if b["verdict"] in ("met", "not_met")]
    return {
        **dict.fromkeys(fields, 0),
        "acted_on": len(ran),
        "outcome": len(judged),
        "outcome_open": len(ran) - len(judged),
        "outcome_success": sum(b["verdict"] == "met" for b in judged),
        "success_scope": "batches where the recipe side closed faster with no more repairs: "
        + ("; ".join(b["line"] for b in batches) or "none"),
    }


# offload's use past usable (owner decision 2026-12-25). Until that date the row read the 35 delivery
# edges tagged `offload`, while the closer and the opener acted on thousands of its answers. acted_on:
# offload runs whose answer a lane acted on (`review_outcomes.lane_use`). outcome: issues the closer
# closed on such an answer. success: those not reopened since. An issue GitHub did not answer about is
# `outcome_open`, never a success. FYI by agent, with every agent past OFFLOAD_REOPEN_BAR named.
OFFLOAD_REOPEN_BAR = 0.05
OFFLOAD_REOPEN_MIN = 100


def _offload_use(db: Path, now: int, gh_fn: Callable) -> dict[str, Any]:
    chain: dict[str, Any] = {
        "acted_on": None,
        **{field: None for field in CLASS_FIELDS.values()},
        "outcome_success": None,
        "success_scope": "issues closed on a cheaper agent's judgement and not reopened since",
    }

    def gh(query: str) -> dict | None:
        ok, raw, _err = gh_fn(["api", "graphql", "-f", "query=" + query])
        try:
            return json.loads(raw).get("data") if ok else None
        except (ValueError, AttributeError):
            return None

    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            use = review_outcomes.lane_use(con, now - WINDOW_DAYS * 86400, now)
    except (sqlite3.Error, OSError, ValueError):
        return chain
    if use is None:
        return chain
    closures = review_outcomes.reopened_since(use["closures"], gh=gh)
    agents: dict[str, list[int]] = {}
    for closure in closures:
        tally = agents.setdefault(closure["agent"], [0, 0])
        tally[0] += closure["reopened"] is not None
        tally[1] += closure["reopened"] is True
    read = sum(n for n, _ in agents.values())
    reopened = sum(bad for _, bad in agents.values())
    over = sorted(
        agent
        for agent, (n, bad) in agents.items()
        if n >= OFFLOAD_REOPEN_MIN and bad / n > OFFLOAD_REOPEN_BAR
    )
    by_agent = ", ".join(f"{a} {bad} of {n}" for a, (n, bad) in sorted(agents.items()))
    chain.update({field: 0 for field in CLASS_FIELDS.values()})
    chain.update(
        acted_on=use["acted_on"],
        outcome=read,
        outcome_open=len(closures) - read,
        outcome_success=read - reopened,
    )
    chain["success_scope"] += (
        f"; reopened by agent: {by_agent or 'no closure read'}; over {OFFLOAD_REOPEN_BAR:.0%} on "
        f"{OFFLOAD_REOPEN_MIN}+: {', '.join(over) or 'none'}"
    )
    return chain


def _review_outcomes_counts(db: Path, since: int, now: int) -> dict[str, Any] | None:
    """review_outcomes.value_chain over [since, now], read-only; None when the Brain is unreadable."""
    try:
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            return review_outcomes.value_chain(con, since, now)
    except (sqlite3.Error, OSError, ValueError):
        return None


# docs-drift-fix-agent's own situation (2026-12-09). It is a Workflows GitHub Actions job, Maint 87,
# that plans a repo's documentation drift weekly and files a `documentation` issue to repair it: in
# stranske/Workflows since 2026-12-08, in every fleet repo since DOCS_DRIFT_FLEET_SINCE (owner decision
# 2026-12-25: the worst page first, one open repair per repo). Its value chain is read from GitHub,
# never from a lane: a plan run (situation) -> a repair issue filed (usable) -> a PR linked to it
# (acted on) -> that PR merged (outcome) -> the issue closed by it (success). A plan run in another
# repo before that date could file nothing, so it is no situation. The issue marker is the script's own
# (`docs_drift_fix_agent._finding_marker`, and `_legacy_batch_marker` for the first release).
DOCS_DRIFT_CAPABILITY = "docs-drift-fix-agent"
DOCS_DRIFT_REPO = "stranske/Workflows"
DOCS_DRIFT_FLEET_SINCE = 1798243200  # 2026-12-26T00:00Z
DOCS_DRIFT_WORKFLOW = "maint-87-docs-drift-fix-agent.yml"
DOCS_DRIFT_LABEL = "documentation"
DOCS_DRIFT_MARKER = re.compile(r"<!-- docs-drift-(?:finding|fix-agent):[0-9a-f]+ -->")
DOCS_DRIFT_FIELDS = (
    "runs",
    "filed",
    "acted_on",
    "outcome",
    "outcome_no_merge",
    "outcome_open",
    "outcome_success",
)


def _iso_s(value: Any) -> int | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _docs_drift_runs(
    gh_fn: Callable, since: int, now: int, repo: str = DOCS_DRIFT_REPO
) -> int | None:
    """Maint 87 runs created in the window in `repo`, every page; None when unread."""
    day = datetime.fromtimestamp(since, tz=timezone.utc).strftime("%Y-%m-%d")
    count, page, seen = 0, 1, 0
    while True:
        ok, raw, _err = gh_fn(
            [
                "api",
                "-X",
                "GET",
                f"repos/{repo}/actions/workflows/{DOCS_DRIFT_WORKFLOW}/runs",
                "-f",
                "per_page=100",
                "-f",
                f"page={page}",
                "-f",
                f"created=>={day}",
            ]
        )
        if not ok:
            return None
        try:
            data = json.loads(raw)
            runs = data["workflow_runs"]
            total = int(data["total_count"])
        except (KeyError, TypeError, ValueError):
            return None
        for run in runs:
            stamp = _iso_s(run.get("created_at"))
            if stamp is None:
                return None
            count += since <= stamp <= now
        seen += len(runs)
        if not runs or seen >= total:
            return count
        page += 1


# value-chain-monitor's own acted_on (2026-12-13). The monitor's finding is a row and its first
# break; it is acted on when a change that repairs the break QUOTES the row it repairs. Population:
# Orchestrator PRs merged in the window whose body carries at least one row line verbatim
# (`<capability>: demand ...; first_break <break>`, the line `format_lines` writes). A bare mention
# of "first_break" is not a citation (12 of 17 merged PRs naming it on 2026-12-13 quoted no row).
# Outcome: a citing PR whose quoted rows the current report still grades; success: one of those
# rows' break now sits LATER in the chain than the quoted one. A quoted `unmeasured` row has no rank,
# so a PR quoting only those reaches acted_on and never an outcome.
#
# A SUCCESS IS AN IMPROVED CAPABILITY (owner decision 2026-12-25). On 2026-12-21, 6 of the 7 successes
# were PRs that changed only how a row is measured, so a corrected count credited the monitor with an
# improvement. Two things count now:
# - a citing PR whose row's break moved later, when it changed code and NO instrument
#   (INSTRUMENT_FILES): a PR that also edits the count may have moved the count. Files unread, or read
#   in part, are set beside the count and never counted;
# - a capability that PASSED the test its renewal was held to (`condition_settled`, verdict pass),
#   held since IMPROVEMENT_HOLDS_SINCE, when the holds began to be set from this report's breaks. A
#   hold that only waited for a row to be measured (`value_chain_measured`) is not an improvement.
# Capabilities tested as one count once. `improved` names them.
IMPROVEMENT_HOLDS_SINCE = 1797811200  # 2026-12-21T00:00Z
_MEASUREMENT_PROBES = frozenset({"value_chain_measured", "monitor_improvements"})
INSTRUMENT_FILES = frozenset(
    f"src/{name}.py"
    for name in (
        "value_chain_monitor",
        "switch_review",
        "capability_effectiveness",
        "capability_firing_monitor",
        "capability_activation_audit",
        "capability_recurrence_check",
        "instrument_findings",
        "admission_catches",
        "renewal_conditions",
        "capabilities",
        "review_outcomes",
    )
)
MONITOR_CITATION_REPO = "stranske/Orchestrator"
_ROW_QUOTE = re.compile(
    r"^[\s>*`-]*([a-z0-9][\w:.-]*): demand\b[^\n]*?first_break ([a-z_]+)", re.MULTILINE
)
BREAK_RANK = {
    name: rank
    for rank, names in enumerate(
        (
            ("no_situation",),
            ("not_offered",),
            ("not_invoked",),
            ("unusable",),
            ("not_acted_on",),
            ("no_outcome", "outcome_excluded", "outcome_unscoreable"),
            ("no_success",),
            ("under_reached",),
            ("works",),
        )
    )
    for name in names
}


def quoted_rows(body: str | None) -> list[tuple[str, str]]:
    """The (capability, first_break) pairs a PR body quotes from the monitor's report."""
    return _ROW_QUOTE.findall(body or "")


def changed_capability(files: Any) -> bool | None:
    """Whether a PR changed code and no instrument; None when its file list is unread or cut short."""
    if not isinstance(files, Mapping) or not isinstance(files.get("nodes"), list):
        return None
    paths = [str((node or {}).get("path") or "") for node in files["nodes"]]
    if any(path in INSTRUMENT_FILES for path in paths):
        return False
    if (files.get("pageInfo") or {}).get("hasNextPage"):
        return None
    return any(
        path.endswith((".py", ".sh", ".yml", ".js")) and not path.startswith(("tests/", "docs/"))
        for path in paths
    )


def tests_passed(ledger: Mapping[str, Any], since: int, now: int) -> dict[str, tuple[bool, int]]:
    """{capability: (passed, settled at)} for each held test settled in the window (see IMPROVEMENT_HOLDS_SINCE)."""
    out: dict[str, tuple[bool, int]] = {}
    for cid, cap in ledger.items():
        for event in cap.get("event_history") or []:
            if (
                event.get("type") == capabilities.CONDITION_SETTLED_EVENT
                and event.get("verdict") in ("pass", "fail")
                and event.get("probe") not in _MEASUREMENT_PROBES
                and int(event.get("held_since") or 0) >= IMPROVEMENT_HOLDS_SINCE
                and since <= int(event.get("timestamp") or 0) <= now
            ):
                out[cid] = (event["verdict"] == "pass", int(event["timestamp"]))
    return out


def tested_as_one(stamps: Mapping[str, int]) -> dict[str, int]:
    """One entry per test, at its latest time: capabilities `lane_hooks.ONE_TEST` reads together are one
    improvement."""
    import lane_hooks  # noqa: PLC0415 - heavy, and it imports this module's callers

    test_of = {cid: test for test, (pairs, _) in lane_hooks.ONE_TEST.items() for _, cid in pairs}
    tests: dict[str, list[str]] = {}
    for name in sorted(stamps):
        tests.setdefault(test_of.get(name, name), []).append(name)
    return {names[0]: max(stamps[name] for name in names) for names in tests.values()}


def improvements_since(now: int) -> int:
    """How far back the `improved` list reaches. The owner's test runs longer than WINDOW_DAYS, so an
    improvement must outlive the window its counts use; the longest hold bounds it."""
    longest = now - capabilities.MAX_HOLD_DAYS * 86400
    return min(now - WINDOW_DAYS * 86400, max(IMPROVEMENT_HOLDS_SINCE, longest))


def monitor_citations(gh_fn: Callable, since: int, now: int) -> list[dict] | None:
    """Merged MONITOR_CITATION_REPO PRs in [since, now] that quote a row; None when a read fails."""
    day = datetime.fromtimestamp(since, tz=timezone.utc).strftime("%Y-%m-%d")
    search = f'repo:{MONITOR_CITATION_REPO} is:pr is:merged "first_break" merged:>={day}'
    out: list[dict] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        after = ",after:" + json.dumps(cursor) if cursor else ""
        query = (
            "query {search(type:ISSUE,first:100,query:"
            + json.dumps(search)
            + after
            + "){pageInfo{hasNextPage endCursor}nodes{... on PullRequest{number mergedAt body "
            + "files(first:100){pageInfo{hasNextPage}nodes{path}}}}}}"
        )
        ok, raw, _err = gh_fn(["api", "graphql", "-f", "query=" + query])
        if not ok:
            return None
        try:
            data = json.loads(raw)
            if data.get("errors"):
                return None
            connection = data["data"]["search"]
            for node in connection["nodes"]:
                if not node or not node.get("mergedAt"):
                    continue
                stamp = int(
                    datetime.fromisoformat(node["mergedAt"].replace("Z", "+00:00")).timestamp()
                )
                rows = quoted_rows(node.get("body"))
                if rows and since <= stamp <= now:
                    out.append(
                        {
                            "pr": int(node["number"]),
                            "merged_at": stamp,
                            "rows": rows,
                            "changed_capability": changed_capability(node.get("files")),
                        }
                    )
            page = connection["pageInfo"]
            if not page["hasNextPage"]:
                return sorted(out, key=lambda c: c["pr"])
            cursor = page["endCursor"]
            if not cursor or cursor in seen:
                return None
            seen.add(cursor)
        except (KeyError, TypeError, ValueError):
            return None


def monitor_citation_chain(
    citations: list[dict] | None,
    rows: list[dict],
    tests: Mapping[str, tuple[bool, int]] | None = None,
    since: int = 0,
) -> dict[str, Any]:
    """acted_on / outcome / outcome_success for the monitor's own row (see MONITOR_CITATION_REPO).

    `tests` is `tests_passed`: each settled test is a decision acted on, with its result. The counts
    take what happened since `since`; `improved` takes all of it (`improvements_since`)."""
    if citations is None:
        return {"acted_on": None, "outcome": None, "outcome_success": None}
    current: dict[str, int] = {
        r["capability"]: BREAK_RANK[r["first_break"]]
        for r in rows
        if r.get("first_break") in BREAK_RANK
    }
    graded = moved = unread = 0
    improved: dict[str, int] = {}  # capability -> when it was changed or passed its test
    for cite in citations:
        pairs = [
            (cap, BREAK_RANK[then], current[cap])
            for cap, then in cite["rows"]
            if then in BREAK_RANK and cap in current
        ]
        recent = int(cite.get("merged_at") or 0) >= since
        graded += bool(pairs) and recent
        better = {cap for cap, before, after in pairs if after > before}
        if not better:
            continue
        changed = cite.get("changed_capability")
        unread += changed is None and recent
        if changed:
            moved += recent
            for cap in better:
                improved[cap] = max(improved.get(cap, 0), int(cite.get("merged_at") or 0))
    settled = tested_as_one({c: at for c, (_, at) in (tests or {}).items() if at >= since})
    won = {c: at for c, (ok, at) in (tests or {}).items() if ok}
    passed = tested_as_one({c: at for c, at in won.items() if at >= since})
    for cid, at in won.items():
        improved[cid] = max(improved.get(cid, 0), at)
    return {
        "acted_on": sum(int(c.get("merged_at") or 0) >= since for c in citations) + len(settled),
        "outcome": graded + len(settled),
        "outcome_success": moved + len(passed),
        "improved": tested_as_one(improved),
        "citations_unread": unread,
    }


def docs_drift_fleet(
    gh_fn: Callable, since: int, now: int, repos: Iterable[str]
) -> dict[str, int] | None:
    """docs_drift_chain summed over `repos`; None when any repo is unread, never a partial count."""
    from concurrent.futures import ThreadPoolExecutor

    def one(repo: str) -> dict[str, int] | None:
        start = since if repo == DOCS_DRIFT_REPO else max(since, DOCS_DRIFT_FLEET_SINCE)
        return docs_drift_chain(gh_fn, start, now, repo)

    with ThreadPoolExecutor(max_workers=4) as pool:
        chains = list(pool.map(one, dict.fromkeys(repos)))
    out = dict.fromkeys(DOCS_DRIFT_FIELDS, 0)
    for chain in chains:
        if chain is None:
            return None
        for field in DOCS_DRIFT_FIELDS:
            out[field] += chain[field]
    return out


def docs_drift_chain(
    gh_fn: Callable, since: int, now: int, repo: str = DOCS_DRIFT_REPO
) -> dict[str, int] | None:
    """docs-drift-fix-agent's value chain in `repo` in [since, now]; None when any read fails.

    `runs`: Maint 87 runs created in the window (the situation). `filed`: issues carrying the
    `documentation` label and the script's marker, created in the window (usable). `acted_on`: filed
    issues with at least one linked (closing-reference) PR. `outcome`: acted-on issues with a merged
    linked PR; `outcome_no_merge`: every linked PR closed unmerged; `outcome_open`: no merge yet and a
    linked PR still open. `outcome_success`: merged AND the issue closed. Every field is a count, so
    a measured zero prints 0 and an unread source prints None (unmeasured), never the same thing.
    """
    runs = _docs_drift_runs(gh_fn, since, now, repo)
    if runs is None:
        return None
    out = dict.fromkeys(DOCS_DRIFT_FIELDS, 0)
    out["runs"] = runs
    owner, name = repo.split("/", 1)
    cursor, seen = None, set()
    while True:
        after = ",after:" + json.dumps(cursor) if cursor else ""
        query = (
            "query {repository(owner:"
            + json.dumps(owner)
            + ",name:"
            + json.dumps(name)
            + "){issues(first:50,labels:["
            + json.dumps(DOCS_DRIFT_LABEL)
            + "],orderBy:{field:CREATED_AT,direction:DESC}"
            + after
            + "){pageInfo{hasNextPage endCursor}nodes{number createdAt state body "
            + "closedByPullRequestsReferences(first:10,includeClosedPrs:true)"
            + "{nodes{number state merged}}}}}}"
        )
        ok, raw, _err = gh_fn(["api", "graphql", "-f", "query=" + query])
        if not ok:
            return None
        try:
            data = json.loads(raw)
            if data.get("errors"):
                return None
            connection = data["data"]["repository"]["issues"]
            crossed = False
            for issue in connection["nodes"]:
                stamp = _iso_s(issue["createdAt"])
                if stamp is None or not isinstance(issue["body"], str):
                    return None
                if stamp < since:
                    crossed = True
                    break
                if stamp > now or not DOCS_DRIFT_MARKER.search(issue["body"]):
                    continue
                out["filed"] += 1
                prs = issue["closedByPullRequestsReferences"]["nodes"]
                if not prs:
                    continue
                out["acted_on"] += 1
                if any(pr["merged"] for pr in prs):
                    out["outcome"] += 1
                    out["outcome_success"] += issue["state"] == "CLOSED"
                elif any(pr["state"] == "OPEN" for pr in prs):
                    out["outcome_open"] += 1
                else:
                    out["outcome_no_merge"] += 1
            page = connection["pageInfo"]
            if crossed or not page["hasNextPage"]:
                return out
            cursor = page["endCursor"]
            if not cursor or cursor in seen:
                return None
            seen.add(cursor)
        except (KeyError, TypeError, ValueError):
            return None


def _docs_drift_situations(inputs: dict[str, Any]) -> int | None:
    """Maint 87 runs in the window; None when the chain was unread."""
    chain = inputs.get("docs_drift")
    return None if chain is None else chain["runs"]


# OWN-RECORD READERS (owner decision F1, 2026-12-21, the measurement-integrity program in the owner's
# audit folder). Where the program rebuilt a row from the capability's own records and found the
# generic column wrong, the column is read from that record instead, and the generic count stays
# beside it (`invocation_scope` names it "not counted"). A reader that cannot read its record
# returns None for the field: unmeasured, never the generic count and never zero.
#
# adversarial-review's acted-on chain is its DECLARED consumer (`adversarial.file_followup`): a
# BLOCKED panel files one follow-up issue (`<key>.followup.json` beside the panel artifact),
# acted on = the follow-up was closed by a merged PR, outcome = that fix PR's durability judgment,
# success = judged durable. Until this reader the row read two September ledger outcome links and
# printed acted_on 2 against 31 follow-ups closed by merged fixes (2026-12-21).
ADVERSARIAL_FOLLOWUP_FIELDS = (
    "followups_filed",
    "acted_on",
    *OUTCOME_SPLIT,
    "outcome_unrecorded",
    "outcome_success",
)
_GH_REPO = re.compile(r"^[\w.-]+/[\w.-]+$")


def adversarial_followups(now: int, state_dir: Path | None = None) -> list[tuple[str, int]] | None:
    """(repo, issue) of every follow-up filed for a panel recorded in the window; None when unread.

    A follow-up record whose issue is not yet known (a create still pending) is not counted: it is
    not yet a result anyone can act on. An ABSENT panel folder is a measured zero: `adversarial`
    creates it when it records its first panel, so on a machine with no folder no panel was ever
    recorded and no follow-up filed. A folder that exists and cannot be listed is unread."""
    import adversarial

    folder = (state_dir or _state_dir()) / adversarial.PANEL_ARTIFACT_DIR
    if not folder.exists():
        return []
    try:
        records = sorted(folder.glob("*.followup.json"))
    except OSError:
        return None
    out: list[tuple[str, int]] = []
    for record in records:
        try:
            followup = json.loads(record.read_text())
            panel = json.loads(
                record.with_name(record.name.replace(".followup.json", ".json")).read_text()
            )
        except FileNotFoundError:
            continue  # a follow-up whose panel record is gone has no window to fall in
        except (OSError, ValueError):
            return None  # an unread follow-up may be in the window
        if not isinstance(followup, dict) or not isinstance(panel, dict):
            return None
        if not _in_window(panel.get("recorded_at"), now):
            continue
        repo, issue = followup.get("repo"), followup.get("issue")
        if isinstance(repo, str) and _GH_REPO.match(repo) and type(issue) is int and issue > 0:
            out.append((repo, issue))
    return out


def _closing_prs(
    gh_fn: Callable, issues: list[tuple[str, int]]
) -> dict[tuple[str, int], list[dict]] | None:
    """The closing-reference PRs of each issue, one GraphQL call per repository and 50 issues."""
    out: dict[tuple[str, int], list[dict]] = {}
    by_repo: dict[str, list[int]] = {}
    for repo, number in issues:
        by_repo.setdefault(repo, []).append(number)
    for repo, numbers in sorted(by_repo.items()):
        owner, name = repo.split("/", 1)
        numbers = sorted(set(numbers))
        for start in range(0, len(numbers), 50):
            chunk = numbers[start : start + 50]
            fields = "".join(
                f"i{n}:issue(number:{n}){{closedByPullRequestsReferences(first:10,"
                "includeClosedPrs:true){nodes{number merged}}}"
                for n in chunk
            )
            query = (
                "query {repository(owner:"
                + json.dumps(owner)
                + ",name:"
                + json.dumps(name)
                + "){"
                + fields
                + "}}"
            )
            ok, raw, _err = gh_fn(["api", "graphql", "-f", "query=" + query])
            if not ok:
                return None
            try:
                data = json.loads(raw)
                if data.get("errors"):
                    return None
                repository = data["data"]["repository"]
                for n in chunk:
                    nodes = repository[f"i{n}"]["closedByPullRequestsReferences"]["nodes"]
                    out[(repo, n)] = [
                        {"number": int(pr["number"]), "merged": bool(pr["merged"])} for pr in nodes
                    ]
            except (KeyError, TypeError, ValueError):
                return None
    return out


# A fix PR's outcome, read from the Brain's `outcomes` rows for any run on that PR and classified
# by the canonical outcome classifier (`capability_effectiveness._classify` +
# `feedback.outcome_is_durable_success`, reading `feedback.LEARNING_EXCLUDED_FAILURE_CLASSES` and
# both verdicts + `merged` + `durability`, never `durability` alone).
def adversarial_followup_chain(
    followups: list[tuple[str, int]] | None, gh_fn: Callable | None, db: Path
) -> dict[str, int | None]:
    """adversarial-review's acted-on chain from its declared consumer; every field None when unread."""
    out: dict[str, int | None] = dict.fromkeys(ADVERSARIAL_FOLLOWUP_FIELDS)
    if followups is None:
        return out
    out["followups_filed"] = len(followups)
    if not followups:  # none filed: a measured zero all the way down, with nothing to read
        return {**out, **dict.fromkeys(ADVERSARIAL_FOLLOWUP_FIELDS[1:], 0)}
    if gh_fn is None:
        return out
    closing_prs = _closing_prs(gh_fn, followups) if followups else {}
    if closing_prs is None:
        return out
    fixed = {key: [pr["number"] for pr in prs if pr["merged"]] for key, prs in closing_prs.items()}
    fixed = {key: prs for key, prs in fixed.items() if prs}
    counts = dict.fromkeys(ADVERSARIAL_FOLLOWUP_FIELDS[1:], 0)
    if not fixed:
        return {**out, **counts}  # nothing to judge: a measured zero, with no Brain read needed
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            con.row_factory = sqlite3.Row
            for (repo, _issue), prs in sorted(fixed.items()):
                rows = [
                    dict(row)
                    for pr in prs
                    # Exact target, as `_joined_delivery_outcome` reads it: a local dispatcher run
                    # (`<repo>_<n>-<agent>-<ns>`) carries the PR in runs.target, a keepalive run in
                    # its id. GLOB, never LIKE: `_` in a repository name is a LIKE wildcard.
                    for row in con.execute(
                        "SELECT o.run_id, o.adjudicated_verdict, o.verifier_verdict, "
                        "o.durability, o.merged, o.failure_class "
                        "FROM outcomes o LEFT JOIN runs r ON r.run_id = o.run_id "
                        "WHERE r.target = ? OR o.run_id GLOB ?",
                        (f"{repo}#{pr}", f"keepalive:{repo}#{pr}:*"),
                    )
                ]
                counts["acted_on"] += 1
                if not rows:
                    counts["outcome_unrecorded"] += 1
                    continue
                classified = [(capability_effectiveness._classify(row), row) for row in rows]
                kinds = {kind for kind, _ in classified}
                if any(
                    kind == "terminal"
                    and feedback.outcome_is_durable_success(
                        **capability_effectiveness._outcome_fields(row)
                    )
                    for kind, row in classified
                ):
                    counts["outcome"] += 1
                    counts["outcome_success"] += 1
                elif "awaiting_sweep" in kinds:
                    # A merged run still awaiting durability_sweep can still resolve as durable
                    # success; do not let an earlier failed round or NON_PASS sibling finalize it.
                    counts["outcome_awaiting_sweep"] += 1
                elif "terminal" in kinds:
                    counts["outcome"] += 1
                elif "open" in kinds:
                    counts["outcome_open"] += 1
                elif "excluded" in kinds:
                    counts["outcome_excluded"] += 1
                else:
                    counts["outcome_no_merge"] += 1
    except (sqlite3.Error, OSError, ValueError):
        return out
    return {**out, **counts}


# codemod-campaign's situation is a FLEET CAMPAIGN: one mechanical change filed as one issue per repo in
# at least three fleet repos (owner decision 2026-12-09, the paired trial). Demand is counted from the
# fleet issue population (`inputs["fleet_issues"]`) via `campaign_trial.detect`, never from the trial's
# own `campaign_trial_members` table: an unwired detector must not hide real fleet campaigns as zero
# demand. Invocations (campaigns dispatched) and detector liveness (`screen_runs`) come from the Brain.
CODEMOD_CAMPAIGN_CAPABILITY = "codemod-campaign"


def _codemod_campaigns(inputs: dict[str, Any]) -> tuple[int, int] | None:
    """(campaigns filed since the detector went live, campaigns filed before it) in the window.

    Both from the fleet issue population, never from the trial's tables. The boundary is the
    screen's own (`campaign_trial.split_at_trial_start`): demand is what the surface COULD have
    offered, so a campaign filed before the surface existed is reported beside the row, not as a
    `not_offered` wiring break. None when the population is unread."""
    issues = inputs.get("fleet_issues")
    if issues is None:
        return None
    import campaign_trial

    in_window = [i for i in issues if i.get("in_window", True)]
    since, before = campaign_trial.split_at_trial_start(in_window)
    return (
        len(campaign_trial.detect(since)["campaigns"]),
        len(campaign_trial.detect(before)["campaigns"]),
    )


def _codemod_campaign_situations(inputs: dict[str, Any]) -> int | None:
    """Fleet campaigns filed since the detector went live, in the window; None when unread."""
    split = _codemod_campaigns(inputs)
    return None if split is None else split[0]


# range-lane-rollout (2026-12-13). Its situation is a RANGE-TYPED START: a range-typed issue
# opener-core recorded (`range_lane_rollout.opener_range_targets`, the lane's own population rule, over
# this monitor's window) or a range-arm member of a fleet campaign (the paired trial, which launches
# the range lane synchronously inside the opener's round). Counted whether or not the lane ran. Its
# executed path's own per-run record is the launch: the trial's launch record
# (`campaign_trial_events` `dispatched`, with its run ids) and every run carrying a range-lane-rollout
# influence edge (the daily slot's launches, `feedback.RECORD_RUN_INSTRUMENTED_CAPABILITIES`). Usable:
# a launched run that pushed a branch (`run_pushes`, the reflog reader's record). Until 2026-12-13 the
# row read `demand unmeasured; invocation 0` while the trial had launched Counter_Risk#1313 through
# this lane and its PR had merged: the trial's launches never reached the ledger (the dispatch child
# died before its heartbeat) and the lane was not edge-instrumented.
RANGE_LANE_CAPABILITY = "range-lane-rollout"

# Post-spawn evidence in the Brain. `feedback.record_run` (and influence edges it writes) and
# `feedback.record_execution_attempt(..., status='started')` both run before `subprocess.Popen` in
# `dispatcher._spawn`; a failed spawn can leave a run row, an edge, a `started` or
# `profile_process_start_failed` attempt, and later a GitHub-inferred `outcomes` row with no live
# process. Rows below are written only after the spawned process runs or completes.
_LAUNCH_CONFIRMED_SQL = (
    "EXISTS (SELECT 1 FROM run_pushes p WHERE p.run_id = r.run_id AND p.status = 'read' "
    "AND COALESCE(p.branches_json, '[]') NOT IN ('[]', ''))"
    " OR EXISTS (SELECT 1 FROM completion_events ce WHERE ce.run_id = r.run_id "
    "AND ce.producer = 'ledger_reconcile' AND ce.event_type = 'completion' "
    "AND ce.phase = 'execution')"
    " OR EXISTS (SELECT 1 FROM costs c WHERE c.run_id = r.run_id)"
    " OR EXISTS (SELECT 1 FROM execution_traces t WHERE t.run_id = r.run_id)"
    " OR EXISTS (SELECT 1 FROM execution_attempts ea WHERE ea.run_id = r.run_id "
    "AND COALESCE(ea.status, '') NOT IN ('', 'started') "
    "AND NOT (ea.status = 'failed' AND COALESCE(ea.fallback_reason, '') "
    "= 'profile_process_start_failed'))"
)


def _confirmed_launch_run_ids(
    db: Path,
    run_ids: list[str],
    *,
    trial_launch_ids: set[str] | None = None,
) -> list[str] | None:
    """Run ids the range lane actually started: trial launch record, or post-spawn Brain evidence.

    Returns None when edge run ids outside `trial_launch_ids` require Brain confirmation and the
    Brain cannot be read, so an unreadable Brain stays unmeasured rather than reading as zero.
    """
    if not run_ids:
        return []
    trial_launch_ids = trial_launch_ids or set()
    confirmed = sorted(set(run_ids) & trial_launch_ids)
    need_check = [r for r in run_ids if r not in trial_launch_ids]
    if not need_check:
        return confirmed
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            marks = ",".join("?" for _ in need_check)
            rows = con.execute(
                f"SELECT r.run_id FROM runs r WHERE r.run_id IN ({marks}) AND ("
                + _LAUNCH_CONFIRMED_SQL
                + ")",
                need_check,
            ).fetchall()
            confirmed.extend(str(r[0]) for r in rows)
    except (sqlite3.Error, OSError):
        return None
    return sorted(set(confirmed))


def _range_lane_population(
    db: Path,
    now: int,
    trial: Mapping[str, Any] | None,
    opener_targets: list[str] | None,
    edges: list[dict] | None,
) -> dict[str, Any]:
    """The range lane's demand, launches and usable launches; None per field when its source is
    unread (unmeasured, never zero)."""
    out: dict[str, Any] = {
        "demand": None,
        "demand_scope": "range-typed opener records and range-arm campaign members",
        "invocation_count": None,
        "invocation_scope": "range-lane launches (trial launch record and range-lane-rollout runs)",
        "usable": None,
        "usable_scope": "range-lane launches whose run pushed a branch (run_pushes)",
        "launch_run_ids": None,
    }
    if trial is not None and opener_targets is not None:
        out["demand"] = len(set(opener_targets) | set(trial.get("range_members") or []))
    own = own_edges_of(edges, RANGE_LANE_CAPABILITY)
    if trial is None or own is None:
        return out
    keys: set[str] = set()
    trial_launch_flat = {
        rid for ids in (trial.get("launch_run_ids") or {}).values() for rid in (ids or [])
    }
    for target, ids in (trial.get("launch_run_ids") or {}).items():
        keys.update(ids or [f"target:{target}"])
    edge_run_ids = [str(e["target_run_id"]) for e in own if e.get("target_run_id")]
    confirmed_edges = _confirmed_launch_run_ids(
        db, edge_run_ids, trial_launch_ids=trial_launch_flat
    )
    if confirmed_edges is None:
        return out
    keys.update(confirmed_edges)
    out["invocation_count"] = len(keys)
    run_ids = sorted(k for k in keys if not k.startswith("target:"))
    out["launch_run_ids"] = run_ids
    if not run_ids:
        out["usable"] = 0
        return out
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            marks = ",".join("?" for _ in run_ids)
            out["usable"] = int(
                con.execute(
                    f"SELECT COUNT(DISTINCT run_id) FROM run_pushes WHERE run_id IN ({marks}) "
                    "AND status='read' AND COALESCE(branches_json, '[]') NOT IN ('[]', '')",
                    run_ids,
                ).fetchone()[0]
            )
    except (sqlite3.Error, OSError):
        out["usable"] = None
    return out


def range_lane_edges(
    edges: list[dict] | None, launch_run_ids: list[str] | None
) -> list[dict] | None:
    """range-lane-rollout's acted-on edges: its own, plus the codemod-campaign edge of every run the
    range lane launched for the trial. Every codemod-campaign dispatch IS a range-lane launch
    (`campaign_trial.dispatch_range` plans through `range_lane_rollout.build_rollout` and tags both
    ids), but the lane was not edge-instrumented before 2026-12-13, so only the campaign's edge
    exists for those runs. One edge per run; a codemod-campaign edge on a run the lane never
    launched (a decision recorded before a failed spawn) is not the lane's."""
    own_all = own_edges_of(edges, RANGE_LANE_CAPABILITY)
    if own_all is None or launch_run_ids is None:
        return None
    launched = set(launch_run_ids)
    own = [e for e in own_all if e.get("target_run_id") in launched]
    seen = {e.get("target_run_id") for e in own}
    borrowed = [
        e
        for e in own_edges_of(edges, CODEMOD_CAMPAIGN_CAPABILITY) or []
        if e.get("target_run_id") in launched and e.get("target_run_id") not in seen
    ]
    return own + borrowed


# thompson-hybrid-routing's situation is a router EXPLORATION DRAW (any arm): the moment the
# exploration policy chooses a challenger. Counted by exploration_review's own reader, the routing-mode
# gate's population, never re-implemented here (2026-12-09).
THOMPSON_CAPABILITY = "thompson-hybrid-routing"


def exploration_evidence(
    window_days: int,
    *,
    since_ts: int | None = None,
    now: int | None = None,
    db: Path | None = None,
) -> dict:
    """exploration_review's recorded exploration evidence; imported late (it imports the router)."""
    import exploration_review

    return exploration_review._recorded_exploration_evidence(
        window_days, since_ts=since_ts, now=now, db=db
    )


def _exploration_draws(db: Path, now: int) -> int | None:
    return _exploration_readings(db, now)[0]


def _exploration_readings(db: Path, now: int) -> tuple[int | None, int | None]:
    """(exploration draws, Thompson-chosen challenger runs with outcome evidence) from ONE read of
    exploration_review's evidence. The second is thompson-hybrid-routing's usable step: a draw whose
    challenger run reached an outcome a learner can score (2026-12-10)."""
    evidence = exploration_evidence(WINDOW_DAYS, now=now, db=db)
    if "evidence_error" in evidence:
        return None, None
    thompson = sum(
        int(stat.get("outcome_runs") or 0)
        for stat in evidence.get("mode_counts") or []
        if stat.get("mode") == "thompson-hybrid"
    )
    return int(evidence["exploration_runs"]), thompson


def _thompson_situations(inputs: dict[str, Any]) -> int | None:
    return inputs.get("exploration_draws")


def chain_row(
    cid: str, *, now: int | None = None, path: Path | None = None, db: Path | None = None
) -> dict | None:
    """One capability's value-chain row, computed exactly as the weekly report computes it (the
    Brain's edges and the ledger's events over WINDOW_DAYS). For a reader that needs one row, such
    as `lane_hooks.coverage`, without a second store or a second classifier. None when the row is
    not live; its counts are None (unmeasured) when the Brain is unread."""
    now = int(time.time()) if now is None else now
    db_path = db or feedback.DB_PATH
    since = now - WINDOW_DAYS * 86400
    inputs = _brain(db_path, since, now)
    if cid in (AGY_CAPABILITY, CAPABILITY_ID):
        inputs["populations"][AGY_CAPABILITY] = _agy_population_from_db(db_path, since, now)
    rows = report(now=now, path=path, inputs=inputs)["rows"]
    return next((r for r in rows if r["capability"] == cid), None)


def _review_outcomes_situations(inputs: dict[str, Any]) -> int | None:
    """Lane-judge runs in the window (closer and opener judges); None when unread."""
    chain = inputs.get("review_outcomes")
    return None if chain is None else chain["demand"]


def _comparative_tilt_situations(inputs: dict[str, Any]) -> int | None:
    """Local implement runs whose `routing_metadata.route_decision` exists; None when unread."""
    return _comparative_tilt_counts(inputs.get("comparative_tilt_runs"))["demand"]


# AN ABSENT EXPERIMENTS DIRECTORY IS UNMEASURED, NEVER ZERO (2026-12-13). `exp_abcd.EXP_DIR` is
# `<checkout root>/experiments`, written by the tick in the tree it runs (the exec mirror) and
# gitignored everywhere else. Until 2026-12-13 an absent directory read as a measured zero ("no
# experiment ever launched here"), which is true only of the tick's own tree: the value-chain rows the
# owner's session produced from the source clone that day read strategy-experiments and
# synthesis-promotion `demand 0; first_break no_situation`, while the tick's report, from the mirror,
# read demand 36 and 35 for the same window. A clone reads the tick's experiments with
# ORCH_EXP_DIR=~/.codex/orchestrator-mirror/experiments.
EXPERIMENTS_ABSENT = (
    "experiments dir absent or unreadable here; the tick writes it in the exec mirror's tree, so a "
    "clone sets ORCH_EXP_DIR=<mirror>/experiments"
)


def _producer_implement_launches(now: int, exp_dir: Path | None = None) -> int | None:
    """Experiment-producer launches on an implement subject in the window: the situations at which
    `experiment_producer.strategy_pair_arm` decides whether to field a pair arm. Read from each
    experiment's own `meta.json` (`producer`, `task_type`, `launched_ts`), independently of whether a
    pair was fielded. None when the experiments directory is absent or cannot be read (see
    EXPERIMENTS_ABSENT); unreadable single files are skipped (an experiment whose meta cannot be
    read cannot have been planned from)."""
    if exp_dir is None:
        import exp_abcd

        exp_dir = exp_abcd.EXP_DIR
    try:
        dirs = [d for d in Path(exp_dir).iterdir() if d.is_dir()]
    except OSError:
        return None  # absent included: EXPERIMENTS_ABSENT
    count = 0
    for edir in dirs:
        try:
            meta = json.loads((edir / "meta.json").read_text())
        except (OSError, ValueError):
            continue
        launched = meta.get("launched_ts") if isinstance(meta, dict) else None
        if (
            meta.get("producer") == "experiment_producer"
            and (meta.get("task_type") or "implement") == "implement"
            and isinstance(launched, (int, float))
            and now - WINDOW_DAYS * 86400 <= launched <= now
        ):
            count += 1
    return count


SYNTHESIS_CAPABILITY = "synthesis-promotion"
SYNTHESIS_USABLE_PHASES = frozenset({"candidate_ready", "delegated_or_pr", "merged", "durable"})
SYNTHESIS_ACTED_PHASES = frozenset({"delegated_or_pr", "merged", "durable"})


# abcd-experiment's OWN RECORD (F1, 2026-12-21): an experiment exp_abcd launched in the window
# (`meta.json` `launched_ts`), whoever produced it. The ledger's writers sit on the legacy research
# path the capability no longer takes; its 4 invocations on 2026-12-21 were test events, against
# 42 producer experiments launched. Usable: a launched experiment exp_abcd evaluated
# (`eval-maps.json`), the result a winner is chosen from; its only success events were test events.
ABCD_CAPABILITY = "abcd-experiment"


def _abcd_launches(now: int, exp_dir: Path | None = None) -> tuple[int, int] | None:
    """(launched, evaluated) experiments in the window; None when the directory is absent or an
    entry unread."""
    if exp_dir is None:
        import exp_abcd

        exp_dir = exp_abcd.EXP_DIR
    try:
        dirs = [d for d in Path(exp_dir).iterdir() if d.is_dir()]
    except OSError:
        return None  # absent included: EXPERIMENTS_ABSENT
    launched = evaluated = 0
    for edir in dirs:
        try:
            meta = json.loads((edir / "meta.json").read_text())
        except FileNotFoundError:
            continue  # not an experiment
        except (OSError, ValueError):
            return None  # an unread experiment may have launched in the window
        if isinstance(meta, dict) and _in_window(meta.get("launched_ts"), now):
            launched += 1
            evaluated += (edir / "eval-maps.json").exists()
    return launched, evaluated


def _synthesis_phases(state: Mapping[str, Any]) -> set[str]:
    from synthesis_promotion import DELIVERY_PHASES  # noqa: PLC0415 - use the writer's phase names

    current = state.get("delivery_phase")
    if not isinstance(current, str) or current not in DELIVERY_PHASES:
        raise ValueError("invalid synthesis delivery phase")
    phases = {current}
    history = state.get("phase_history")
    if history is None:
        return phases
    if not isinstance(history, list):
        raise ValueError("invalid synthesis phase history")
    for entry in history:
        phase = entry.get("to") if isinstance(entry, Mapping) else None
        if not isinstance(phase, str) or phase not in DELIVERY_PHASES:
            raise ValueError("invalid synthesis phase history entry")
        phases.add(phase)
    return phases


def _synthesis_delivery_run_id(state: Mapping[str, Any]) -> str | None:
    delivery = state.get("delivery")
    if (
        isinstance(delivery, Mapping)
        and isinstance(delivery.get("run_id"), str)
        and delivery["run_id"]
    ):
        return delivery["run_id"]
    synthesis = state.get("synthesis")
    if isinstance(synthesis, Mapping):
        for key in ("root_run_id", "run_id"):
            value = synthesis.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _synthesis_outcomes(db: Path | None, run_ids: Sequence[str | None]) -> dict[str, int | None]:
    """What became of acted-on promotions, read live from Brain `outcomes` by the one classifier.

    Every acted-on experiment lands in exactly one `OUTCOME_SPLIT` bucket, so `outcome_success <=
    outcome <= acted_on` holds by construction. None when `db` is absent or unreadable.
    """
    fields = (*CLASS_FIELDS.values(), "outcome_success")
    if db is None:
        return dict.fromkeys(fields)
    try:
        rows: list[dict[str, Any]] = []
        missing = 0
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            con.row_factory = sqlite3.Row
            for run_id in run_ids:
                if not run_id:
                    missing += 1
                    continue
                row = con.execute(
                    "SELECT o.run_id, r.mode, r.pr_number, o.adjudicated_verdict, "
                    "o.verifier_verdict, o.durability, o.merged, o.failure_class "
                    "FROM outcomes o LEFT JOIN runs r ON r.run_id = o.run_id "
                    "WHERE o.run_id = ?",
                    (run_id,),
                ).fetchone()
                if row is None:
                    missing += 1
                    continue
                entry = dict(row)
                entry["delivery_eligibility"] = capability_effectiveness._delivery_eligibility(
                    entry.get("mode"), entry.get("pr_number"), entry.get("merged")
                )
                rows.append(entry)
    except (OSError, sqlite3.Error):
        return dict.fromkeys(fields)
    classified = [(capability_effectiveness._classify(row), row) for row in rows]
    classes = Counter(kind for kind, _ in classified)
    out: dict[str, int | None] = {field: classes[kind] for kind, field in CLASS_FIELDS.items()}
    out["outcome_open"] = int(out["outcome_open"] or 0) + missing
    out["outcome_success"] = sum(
        kind == "terminal"
        and feedback.outcome_is_durable_success(**capability_effectiveness._outcome_fields(row))
        for kind, row in classified
    )
    return out


def _synthesis_population(
    now: int,
    exp_dir: Path | None = None,
    *,
    since: int | None = None,
    db: Path | None = None,
) -> dict[str, Any]:
    """synthesis-promotion's chain in ONE unit: evaluated experiments launched in the window.

    Demand: evaluated experiments (`meta.json` `launched_ts` in window and `eval-maps.json` exists).
    Invocation: those that `synthesis-promotion` ran on (`synthesis-promotion.json`, or a
    `producer-delivery.json` receipt written by `deliver_producer_winner` carrying `candidate_id` or
    `local_verify`). Until 2026-12-27 invocation fell through to the ledger's generic heartbeat
    count (which began only on 2026-12-06, skipped `compile_producer_candidate`, and counted phase
    transitions rather than experiments), producing `usable 17 > invocation 14`.
    Usable: invoked experiments whose `synthesis-promotion.json` reached `candidate_ready` or beyond
    (current `delivery_phase` or `phase_history`).
    Acted on: usable experiments that reached external delivery (`delegated_or_pr`, `merged`, or
    `durable`).
    Outcome and success: those acted-on promotions' linked delivery runs, read live from Brain
    `outcomes` by the one classifier. Every step is a subset of the one before it. An absent or
    unreadable experiments directory is unmeasured (EXPERIMENTS_ABSENT)."""
    if exp_dir is None:
        import exp_abcd

        exp_dir = exp_abcd.EXP_DIR
    if since is None:
        since = now - WINDOW_DAYS * 86400
    unread: dict[str, Any] = {
        "demand": None,
        "usable": None,
        "situation_chain": _chain_fields(None),
    }
    try:
        dirs = [d for d in Path(exp_dir).iterdir() if d.is_dir()]
    except OSError:
        return unread  # absent included: EXPERIMENTS_ABSENT
    demand = 0
    invoked: int | None = 0
    usable: int | None = 0
    acted_runs: list[str | None] | None = []
    for edir in dirs:
        try:
            meta = json.loads((edir / "meta.json").read_text())
        except FileNotFoundError:
            continue  # not an experiment
        except (OSError, ValueError):
            return unread  # an unread experiment may be a situation
        if not isinstance(meta, dict):
            return unread
        if not _in_window(meta.get("launched_ts"), now, since=since):
            continue
        try:
            (edir / "eval-maps.json").stat()
        except FileNotFoundError:
            continue  # not evaluated yet
        except OSError:
            # A failed existence check cannot prove the experiment was unevaluated.
            return unread
        demand += 1
        try:
            state = json.loads((edir / "synthesis-promotion.json").read_text())
            if not isinstance(state, dict):
                raise ValueError("non-object promotion state")
            phases = _synthesis_phases(state)
        except FileNotFoundError:
            pass  # a producer delivery receipt can record the invocation instead
        except (OSError, ValueError):
            # An unread promotion state can change each of these counts.
            invoked = None
            usable = None
            acted_runs = None
            continue
        else:
            if invoked is not None:
                invoked += 1
            if usable is not None and phases & SYNTHESIS_USABLE_PHASES:
                usable += 1
            if acted_runs is not None and phases & SYNTHESIS_ACTED_PHASES:
                acted_runs.append(_synthesis_delivery_run_id(state))
            continue
        try:
            delivery = json.loads((edir / "producer-delivery.json").read_text())
            if not isinstance(delivery, dict):
                raise ValueError("non-object producer delivery")
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            invoked = None
            continue
        if invoked is not None and (
            delivery.get("candidate_id") or isinstance(delivery.get("local_verify"), Mapping)
        ):
            invoked += 1
    chain: dict[str, Any] = _chain_fields(None)
    chain["invocation_count"] = invoked
    chain["invocation_scope"] = (
        "evaluated experiments with synthesis-promotion.json or a deliver_producer_winner receipt"
    )
    chain["success_scope"] = (
        "delivered promotions whose linked Brain run merged and was judged durable (PASS)"
    )
    if acted_runs is not None:
        chain["acted_on"] = len(acted_runs)
        chain.update(_synthesis_outcomes(db, acted_runs))
    return {
        "demand": demand,
        "usable": usable,
        "usable_scope": "evaluated experiments promoted to a delivery candidate or beyond",
        "situation_chain": chain,
    }


def _strategy_situations(inputs: dict[str, Any]) -> int | None:
    return inputs.get("producer_implement_launches")


# DEMAND AND USABLE FROM POPULATIONS ANOTHER COMPONENT RECORDS (2026-12-10). Each row below states, in
# SQL over the Brain, the population of situations the capability exists for (`demand`) and how many of
# its runs produced a result a consumer could use (`usable`). Every population is written by a component
# other than the capability's own heartbeat — the dispatcher's `runs`, the reflog reader's `run_pushes`,
# the execution recorder's `execution_attempts`, the learner's `route_weights`, the research subject
# registry — so a capability that never fired still has its situations counted (CLAUDE.md §6, A1). Each
# query takes (since, now) and returns one integer. `usable` is omitted where the capability already
# declares `usable_signal='success'` from a real usable point.
_BOUNDED_TASK_TYPES = (
    "'review','offload','closer_interpret','closer_exception','closer_cli_qualification',"
    "'assess','research','code_review','analyze','investigation'"
)
_PUSHED = (
    "EXISTS (SELECT 1 FROM run_pushes p WHERE p.run_id = r.run_id AND p.status = 'read' "
    "AND COALESCE(p.branches_json, '[]') NOT IN ('[]', ''))"
)
_COMPLETED_WORKER = (
    "EXISTS (SELECT 1 FROM execution_attempts ea WHERE ea.run_id = r.run_id "
    "AND ea.operation_role = 'worker' AND ea.status IN ('complete', 'success'))"
)
BRAIN_POPULATIONS: dict[str, dict[str, str]] = {
    # Every bounded, read-only judgment or review job, in any mode except the role-run record (a role
    # run's backend call is itself an offload run, so counting both would count one job twice).
    "offload": {
        "demand": "SELECT COUNT(*) FROM runs r WHERE COALESCE(r.mode, '') != 'role' "
        f"AND r.task_type IN ({_BOUNDED_TASK_TYPES}) AND r.ts BETWEEN ? AND ?",
        "usable": "SELECT COUNT(*) FROM runs r WHERE r.mode = 'offload' AND r.ts BETWEEN ? AND ? AND "
        + _COMPLETED_WORKER,
        "usable_scope": "offload runs whose worker attempt completed (execution_attempts)",
        # OWN RECORD (2026-12-25): the ledger's heartbeat is written only inside ticks, and the lanes
        # that make most offloads run outside them (1,650 heartbeats for 14,780 runs).
        "invocation_count": "SELECT COUNT(*) FROM runs r WHERE r.mode = 'offload' "
        "AND r.ts BETWEEN ? AND ?",
        "invocation_scope": "offload runs the Brain recorded, every caller",
    },
    # A routing cell the learner has too little evidence on AND the router actually routes: the latest
    # route_weights version's (task_type, agent) cells below the prior's strength that a production
    # (non-role) run used in the window. A snapshot of open situations, not a flow. Until 2026-12-13
    # every starved cell counted: 47, of which 43 were cells no production run in 90 days used
    # (polish, epic, cross_repo, runtime_ac, role:*), whose starvation changes no routing decision.
    "research-scheduler": {
        "demand": "SELECT COUNT(*) FROM ("
        + ROUTED_STARVED_CELLS_SQL.format(threshold=repr(feedback.PRIOR_STRENGTH))
        + ")",
    },
    # The panel's usable result is a verdict it recorded (pass or fail) for the run it reviewed.
    # Demand comes from merged-PR shapes (`_merged_pr_populations`), not from the Brain.
    "adversarial-review": {
        "usable": "SELECT COUNT(DISTINCT run_id) FROM completion_events WHERE producer = "
        "'adversarial' AND validation_status = 'accepted' AND status IN ('pass', 'fail') "
        "AND created_ts BETWEEN ? AND ?",
        "usable_scope": "panel verdicts recorded (pass or fail)",
        # OWN RECORD (F1, 2026-12-21): every panel the Brain recorded, whatever its status. The
        # ledger's heartbeat is written only inside ticks and the panels run at merge, outside them:
        # 59 panels against 8 heartbeats on 2026-12-21 (all 8 an unmarked burst on 2026-11-08).
        "invocation_count": "SELECT COUNT(DISTINCT run_id) FROM completion_events WHERE producer = "
        "'adversarial' AND created_ts BETWEEN ? AND ?",
        "invocation_scope": "panel runs the Brain recorded, every status",
    },
    # A task chosen for multi-arm comparison: research subjects registered in the window, whichever
    # producer registered them (the research tick, the experiment producer, audit rounds).
    "abcd-experiment": {
        "demand": "SELECT COUNT(*) FROM research_subjects s WHERE s.created_ts BETWEEN ? AND ?",
    },
}


# Second pass (2026-12-10). Situations read from records other components write, and usable results
# from the record each capability's own consumer keeps. Each reader returns None for an unread source.
def _in_window(ts: Any, now: int, *, since: int | None = None) -> bool:
    if since is None:
        since = now - WINDOW_DAYS * 86400
    if isinstance(ts, bool):
        return False
    try:
        value = float(ts)
    except (TypeError, ValueError):
        return False
    return since <= value <= now


def _propensity_consult_counts(
    ledger: dict, now: int, db: Path | None = None
) -> dict[str, int | None]:
    """Read the first recorded order per advice digest and join its changed top candidate's trigger."""
    advice: dict[str, tuple[float, list[str], list[str]]] = {}
    triggers = {}
    prefix = capabilities.ADVICE_REF_PREFIX
    for cid, cap in ledger.items():
        for event in cap.get("event_history") or []:
            ref = str(event.get("ref") or "")
            if not ref.startswith(prefix) or _fixture(event):
                continue
            if not _in_window(event.get("timestamp"), now):
                continue
            stamp = float(event["timestamp"])
            meta = event.get("metadata") or {}
            if event.get("type") == "match" and meta.get("source") == "capability_advisor":
                before = meta.get("binding_order")
                after = meta.get("ranked_bound_order")
                if (
                    isinstance(before, list)
                    and isinstance(after, list)
                    and len(before) == len(after) == len(set(before))
                    and all(isinstance(cid, str) for cid in before + after)
                    and set(before) == set(after)
                ):
                    if ref not in advice or stamp < advice[ref][0]:
                        advice[ref] = (stamp, before, after)
            elif (
                event.get("type") == "invocation"
                and event.get("idempotency_key") == f"trigger:{cid}:{ref}"
            ):
                triggers[ref, cid] = (stamp, meta.get("deliverable"))

    counts = dict.fromkeys(("demand", "usable", "acted_on", "outcome", "outcome_success"))
    if not advice:
        return counts
    consults = {ref: offer for ref, offer in advice.items() if len(offer[2]) >= 2}
    counts["demand"] = len(consults)
    changed = {ref: offer for ref, offer in consults.items() if offer[1][0] != offer[2][0]}
    counts["usable"] = len(changed)
    deliverables = []
    for ref, (stamp, _, after) in changed.items():
        trigger = triggers.get((ref, after[0]))
        if trigger is not None and trigger[0] >= stamp:
            deliverables.append(trigger[1])
    counts["acted_on"] = len(deliverables)
    if not deliverables:
        counts.update(outcome=0, outcome_success=0)
    elif db is not None:
        targets = [target for target in deliverables if isinstance(target, str) and target]
        if not targets:
            return counts
        try:
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
                con.row_factory = sqlite3.Row
                outcomes = {
                    target: _joined_delivery_outcome(con, target, case_insensitive=True)
                    for target in set(targets)
                }
        except (OSError, sqlite3.Error):
            return counts
        judged = [
            row
            for target in targets
            if (row := outcomes[target])
            and row["merged"]
            and row["durability"] not in (None, "pending", feedback.DURABILITY_UNJUDGEABLE)
            and capability_effectiveness._classify(row) == "terminal"
        ]
        successes = sum(
            feedback.outcome_is_durable_success(**capability_effectiveness._outcome_fields(row))
            for row in judged
        )
        missing = len(deliverables) - len(targets)
        counts["outcome"] = None if missing and not judged else len(judged)
        counts["outcome_success"] = None if missing and not successes else successes
    return counts


# deliberate-break-verifier is read where it was restarted (F1, 2026-12-21; owner decision 2026-12-12):
# break_premerge's own store plus the closer's journal. Until 2026-12-23 each column came from a different
# mechanism: the runtime-AC gate's checks (demand, usable), ledger heartbeats (invocation), and edges the
# prompt lanes' agents reported about themselves until 2026-11-05 (acted_on, outcome, success).
# Demand: PRs the closer tried to merge or sent for repair since the check went live, less those a check
# found it does not apply to. Invocation: those with a check. Usable: those where it ran and gave an answer.
# Actionable: usable PRs with a hollow or broken proof in the window.
# Acted on: PRs whose repair brief named the hollow tests (the invoke arm). Outcome and success: their
# issues' next check (`break_premerge.rerun_outcome`, the trial's own reader).
DELIBERATE_BREAK_CAPABILITY = "deliberate-break-verifier"
_BREAK_CHECKED_ACTIONS = frozenset({"merge", "repair-dispatch"})
_BREAK_ANSWERS = frozenset({"PASS", "FAIL_HOLLOW", "FAIL_BROKEN"})


def _deliberate_break_population(
    now: int, ledger: dict | None = None, *, since: int | None = None
) -> dict[str, Any]:
    import break_premerge  # noqa: PLC0415
    import lane_hooks  # noqa: PLC0415 - lane_hooks imports this module lazily too

    unread = {
        "demand": None,
        "usable": None,
        "actionable": None,
        "situation_chain": _chain_fields(None),
    }
    rounds = _core_journal(_state_dir() / "closer-core/rounds.jsonl", now, since=since)
    if rounds is None or not break_premerge.store_path().exists():
        return {**unread, "usable_reason": "the closer's journal or the check's store is unread"}
    checks = [
        r
        for r in break_premerge.records()
        if r.get("kind", "verdict") == "verdict" and r.get("trigger") in ("merge", "repair")
    ]
    if not checks:
        return {**unread, "usable_reason": "the check's store holds no lane verdict"}
    live = min(float(r["ts"]) for r in checks)
    seen: set[str] = set()
    for row in rounds:
        if datetime.fromisoformat(row["ts"].replace("Z", "+00:00")).timestamp() < live:
            continue
        for item in row["items"]:
            if item.get("action") in _BREAK_CHECKED_ACTIONS and isinstance(item.get("pr"), int):
                seen.add(f"{str(item.get('target')).rsplit('#', 1)[0]}#{item['pr']}")
    verdicts: dict[str, set[str]] = {}
    hollow: set[str] = set()
    for r in checks:
        if _in_window(int(float(r["ts"])), now, since=since):
            pr = str(r.get("pr"))
            verdicts.setdefault(pr, set()).add(str(r.get("verdict")))
            if break_premerge.is_hollow(r):
                hollow.add(pr)
    exempt = {pr for pr, got in verdicts.items() if got == {"NOT_APPLICABLE"}}
    demand = seen - exempt
    checked = demand & set(verdicts)
    answered = {pr for pr in checked if verdicts[pr] & _BREAK_ANSWERS}
    hollow &= answered
    actionable = {pr for pr in answered if pr in hollow or "FAIL_BROKEN" in verdicts[pr]}
    caps = (
        ledger
        if ledger is not None
        else production_ledger(capabilities.load_declared(capabilities.REG))
    )
    briefed = [
        rec
        for rec in lane_hooks.arm_records(*lane_hooks.DBV_RESTART, ledger=caps)
        if rec["arm"] == "invoke" and _in_window(rec["ts"], now, since=since)
    ]
    # A brief acts on an answer: one for an issue with no answered check is named, never counted. The
    # unit stays the PR, so two issues one PR answers are one act; an issue checked on several PRs
    # belongs to the last one checked before its brief.
    answers: dict[str, list[tuple[float, str]]] = {}
    for r in checks:
        if (
            str(r.get("pr")) in answered
            and r.get("verdict") in _BREAK_ANSWERS
            and _in_window(int(float(r["ts"])), now, since=since)
        ):
            answers.setdefault(str(r.get("issue")), []).append((float(r["ts"]), str(r.get("pr"))))
    unanswered = sum(rec["target"] not in answers for rec in briefed)
    read = break_premerge.rerun_outcome()
    by_pr: dict[str, list[bool | None]] = {}
    for rec in briefed:
        if own := answers.get(rec["target"]):
            pr = max((a for a in own if a[0] <= rec["ts"]), default=min(own))[1]
            by_pr.setdefault(pr, []).append(read(rec["target"], rec["ts"]))
    # One failed issue settles its PR; short of that, an issue still pending keeps the whole PR pending.
    settled = [False if False in got else None if None in got else True for got in by_pr.values()]
    chain: dict[str, Any] = {**_chain_fields(0)}
    chain.update(
        invocation_count=len(checked),
        acted_on=len(by_pr),
        outcome=sum(v is not None for v in settled),
        outcome_open=sum(v is None for v in settled),
        outcome_success=sum(v is True for v in settled),
        success_scope=(
            "briefed PRs whose issues' next checks all passed with no hollow test; "
            f"{unanswered} more briefs had no answered check"
        ),
    )
    return {
        "demand": len(demand),
        "demand_scope": (
            f"PRs the closer merged or sent for repair since {time.strftime('%Y-%m-%d', time.gmtime(live))}; "
            f"{len(exempt & seen)} more the check does not apply to"
        ),
        "usable": len(answered),
        "actionable": len(actionable),
        "usable_scope": f"PRs where the check ran and answered; {len(hollow)} had a hollow test",
        "situation_chain": chain,
    }


# repo-playbook: a local delegation (dispatcher.plan_dispatch) the dispatcher recorded a playbook decision
# for (`routing_metadata.repo_playbook`, from 2026-12-10). Invocation and usable: the prompt carried the
# playbook. The record is read, not the ledger's events: those are written only inside a tick or by a
# lane-hook arm (2026-12-12, owner decision). EVERY repository counts (F1, 2026-12-21): until then only the
# registry's six did, while mined rules reach other repositories, so acted_on (every run that carried the
# block) exceeded invocation, 454 to 312. A dispatch with no record is reported beside demand, not in it.
REPO_PLAYBOOK_CAPABILITY = "repo-playbook"


def _unread_brain_population(cid: str) -> dict[str, Any]:
    if cid == REPO_PLAYBOOK_CAPABILITY:
        return {
            "demand": None,
            "usable": None,
            "invocation_count": None,
            "invocation_scope": "run records unavailable",
        }
    # research-usage-guard: unread table leaves every chain field unknown, never zero (#1941).
    if cid == "research-usage-guard":
        return _research_usage_guard_unreadable()
    if cid == AGY_CAPABILITY:
        return {"demand": None, "usable": None, "situation_chain": _chain_fields(None)}
    if cid == RUNTIME_AC_CAPABILITY:
        return {"demand": None, "usable": None, "actionable": None}
    return {"demand": None, "usable": None}


def _repo_playbook_population(con: sqlite3.Connection, since: int, now: int) -> dict[str, Any]:
    recorded = injected = held = unrecorded = 0
    first = now
    for ts, raw in con.execute(
        "SELECT ts, routing_metadata FROM runs WHERE source = 'orchestrator_local' "
        "AND mode IN ('local', 'full', 'composer') AND ts BETWEEN ? AND ?",
        (since, now),
    ):
        try:
            record = (json.loads(raw) if raw else {}).get("repo_playbook")
        except (ValueError, AttributeError):
            record = None
        if not isinstance(record, dict):
            unrecorded += 1
            continue
        recorded += 1
        first = min(first, int(ts))
        injected += bool(record.get("injected"))
        held += bool(record.get("held"))
    out: dict[str, Any] = {
        "demand": recorded if recorded or not unrecorded else None,
        "demand_scope": "local dispatches with a playbook record, every repository",
        "usable": injected if recorded else None,
        "usable_scope": f"dispatches whose prompt carried the playbook ({recorded} recorded)",
        "invocation_count": injected if recorded else None,
        "invocation_scope": (
            f"injections recorded on the run; {held} hold arms; {recorded - injected - held} had no "
            "rule to carry"
        ),
    }
    if recorded and unrecorded:
        out.update(
            demand_before_surface=unrecorded,
            demand_before_surface_basis="run",
            surface_live=time.strftime("%Y-%m-%d", time.gmtime(first)),
        )
    return out


# agy-runtime-isolation (F1, 2026-12-21) is a confinement property, so it is graded on confinement. Until
# 2026-12-23 its acted_on was its own dispatch tag and its outcomes were the merges of the PRs gemini
# opened. Every count is a DISPATCH. Demand: gemini dispatches that build a local command (offload and
# local; a role record is not a dispatch). Invocation: the dispatch tag written on the condition
# `build_command` applies the isolation. Checked (usable, acted_on, outcome): isolated dispatches whose own
# transcript could be read. A conversation is a dispatch's when it is in the dispatch's folder and began
# within two minutes of it, each used once (2026-12-24: 2,827 of 4,124 match; a two-hour window adds 2).
# Success: those that stayed confined. A breach is either
#   * a file the run's write or edit tool put outside its workspace and the isolated store; or
#   * a dispatch whose conversation is in the SHARED store (`~/.gemini`): isolation missing.
# Conversations no dispatch owns (hand runs, other tools) are named in the scope, never counted.
# A file written by a shell command is not visible in the transcript, and the row says so.
AGY_CAPABILITY = "agy-runtime-isolation"
_AGY_WRITE_TOOLS = ("write_file", "edit_file")
_AGY_START_WINDOW_S = (-60, 120)
# Test-isolation override for the default isolated gemini dir (used when ORCH_GEMINI_DIR is unset
# so tests do not have to export ORCH_GEMINI_DIR into subprocess dispatch checks).
_AGY_ISOLATED_ROOT: Path | None = None


class _AgyConversation(NamedTuple):
    cid: str
    folders: list[str]
    began: int


def _agy_conversations(store: Path, since: int) -> list[_AgyConversation]:
    """The store's conversations changed since `since`. The store writes both times as ISO text; any
    other representation raises, so the row reads unmeasured instead of silently finding no conversation.
    """
    from urllib.parse import unquote

    # Every row is read and parsed before the window applies: a bound in SQL compares text, so it would
    # drop a row whose time is not valid ISO before anything could reject it.
    with sqlite3.connect(
        (store / "conversation_summaries.db").resolve().as_uri() + "?mode=ro", uri=True
    ) as con:
        rows = con.execute(
            "SELECT conversation_id, workspace_uris, last_modified_time, last_user_input_time "
            "FROM conversation_summaries"
        ).fetchall()
    out = []
    for cid, uris, changed, began in rows:
        if datetime.fromisoformat(changed).timestamp() < since:
            continue
        folders = [
            os.path.realpath(unquote(u.removeprefix("file://"))) for u in json.loads(uris or "[]")
        ]
        out.append(
            _AgyConversation(str(cid), folders, int(datetime.fromisoformat(began).timestamp()))
        )
    return out


def _agy_dispatch_place(target: str) -> str:
    """Where a dispatch ran: its offload folder, or its worktree's name without the lane."""
    import provision

    if target.startswith("offload:/"):
        return os.path.realpath(target.removeprefix("offload:"))
    try:
        return provision.worktree_name(target, "")
    except (ValueError, TypeError):
        return ""


def _agy_match(
    dispatches: list[tuple[str, int]], conversations: list[_AgyConversation]
) -> dict[int, _AgyConversation]:
    """Dispatch index -> its conversation, closest start first, each conversation used once."""
    import provision

    base = os.path.realpath(provision.WORKTREES_DIR) + os.sep
    by_place: dict[str, list[_AgyConversation]] = {}
    for conv in conversations:
        places = set(conv.folders)
        for folder in conv.folders:
            if folder.startswith(base):
                name = folder.removeprefix(base).split(os.sep)[0]
                places.add(name.rpartition("__")[0] + "__")
        for place in places:
            by_place.setdefault(place, []).append(conv)
    low, high = _AGY_START_WINDOW_S
    pairs = sorted(
        (
            (abs(conv.began - ts), i, conv)
            for i, (target, ts) in enumerate(dispatches)
            for conv in by_place.get(_agy_dispatch_place(target), [])
            if low <= conv.began - ts <= high
        ),
        key=lambda pair: (pair[0], pair[1], pair[2].cid),
    )
    matched: dict[int, _AgyConversation] = {}
    used: set[str] = set()
    for _, i, conv in pairs:
        if i not in matched and conv.cid not in used:
            matched[i] = conv
            used.add(conv.cid)
    return matched


def _agy_outside_writes(transcript: Path, folders: list[str], store: Path) -> list[str]:
    allowed = [*folders, os.path.realpath(store)]
    outside = []
    with transcript.open(errors="replace") as handle:
        for line in handle:
            if not any(f'"{tool}"' in line for tool in _AGY_WRITE_TOOLS):
                continue
            for call in json.loads(line).get("tool_calls") or []:
                if call.get("name") not in _AGY_WRITE_TOOLS:
                    continue
                named = str((call.get("args") or {}).get("Path") or "")
                path = os.path.realpath(os.path.join(folders[0] if folders else "/", named))
                if named and not any(path == a or path.startswith(a + os.sep) for a in allowed):
                    outside.append(path)
    return outside


def agy_confinement(dispatches: list[tuple[str, int]], since: int) -> dict[str, Any] | None:
    """What each gemini dispatch `(target, ts)` left behind; None when either store cannot be read.

    `read` and `unread` hold the dispatch indexes by whether their transcript could be read, `outside` the ones that wrote a file
    outside their folder (index -> path), `shared` the ones whose conversation is in the shared store.
    `other` counts the conversations no dispatch owns, `other_outside` those of them that wrote outside.
    """
    import adapters

    isolated = Path(
        os.environ.get("ORCH_GEMINI_DIR")
        or _AGY_ISOLATED_ROOT
        or adapters.AGENT_RUNTIME / "gemini" / ".gemini"
    )
    app = adapters.AGY_HOME.name
    read: set[int] = set()
    outside: dict[int, str] = {}
    unread: set[int] = set()
    other = other_outside = 0
    try:
        conversations = _agy_conversations(isolated / app, since)
        matched = _agy_match(dispatches, conversations)
        owner = {conv.cid: i for i, conv in matched.items()}
        for conv in conversations:
            i = owner.get(conv.cid)
            other += i is None
            logs = isolated / app / "brain" / conv.cid / ".system_generated" / "logs"
            transcript = logs / "transcript_full.jsonl"
            if not transcript.exists():
                transcript = logs / "transcript.jsonl"
            try:
                wrote = _agy_outside_writes(transcript, conv.folders, isolated)
            except (OSError, ValueError, AttributeError):
                if i is not None:
                    unread.add(i)
                continue
            if i is None:
                other_outside += bool(wrote)
                continue
            read.add(i)
            if wrote:
                outside[i] = wrote[0]
        shared: set[int] = set()
        left = [i for i in range(len(dispatches)) if i not in matched]
        if left and (adapters.AGY_HOME / "conversation_summaries.db").exists():
            leaked = _agy_match(
                [dispatches[i] for i in left], _agy_conversations(adapters.AGY_HOME, since)
            )
            shared = {left[i] for i in leaked}
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return None
    return {
        "read": read,
        "unread": unread,
        "outside": outside,
        "shared": shared,
        "other": other,
        "other_outside": other_outside,
    }


def _agy_population(con: sqlite3.Connection, since: int, now: int) -> dict[str, Any]:
    rows = con.execute(
        "SELECT r.target, r.ts, EXISTS (SELECT 1 FROM influence_edges e WHERE e.target_run_id = r.run_id "
        f"AND e.capability_id = '{AGY_CAPABILITY}' AND e.accepted = 1) FROM runs r "
        "WHERE r.agent = 'gemini' AND r.mode IN ('offload', 'local') AND r.ts BETWEEN ? AND ? "
        "ORDER BY r.ts",
        (since, now),
    ).fetchall()
    if not rows:
        empty_chain: dict[str, Any] = {**_chain_fields(0), "invocation_count": 0}
        empty_chain["success_scope"] = "no gemini local or offload dispatches in window"
        return {
            "demand": 0,
            "demand_scope": "gemini dispatches that run a local command (offload and local)",
            "invocation_count": 0,
            "invocation_scope": "gemini runs the dispatcher isolated (dispatch tag)",
            "usable": 0,
            "usable_scope": "no isolated runs to check",
            "situation_chain": empty_chain,
        }
    found = agy_confinement([(str(target or ""), int(ts)) for target, ts, _ in rows], since)
    tagged = {i for i, row in enumerate(rows) if row[2]}
    chain: dict[str, Any] = {**_chain_fields(None)}
    out: dict[str, Any] = {
        "demand": len(rows),
        "demand_scope": "gemini dispatches that run a local command (offload and local)",
        "invocation_count": len(tagged),
        "invocation_scope": "gemini runs the dispatcher isolated (dispatch tag)",
        "usable": None,
        "usable_reason": "the gemini conversation stores were not readable",
        "situation_chain": chain,
    }
    if found is None:
        return out
    breached = set(found["outside"]) | found["shared"]
    # A dispatch in the shared store is checked too: its breach is known without a transcript.
    checked = (found["read"] | found["shared"]) & tagged
    chain.update(
        dict.fromkeys(CLASS_FIELDS.values(), 0),
        invocation_count=len(tagged),
        acted_on=len(checked),
        outcome=len(checked),
        outcome_success=len(checked - breached),
    )
    latest = ""
    if found["outside"]:
        i = max(found["outside"])  # rows are in time order
        day = time.strftime("%Y-%m-%d", time.gmtime(int(rows[i][1])))
        latest = f" (latest {day}: {found['outside'][i]})"
    chain["success_scope"] = (
        f"runs that stayed confined; {len(found['outside'])} wrote a file outside their folder"
        f"{latest}, {len(found['shared'])} used the shared store; {len(breached - tagged)} of these ran "
        f"without isolation; {found['other']} conversations belong to no dispatch, "
        f"{found['other_outside']} of which wrote outside; files written by shell commands not seen"
    )
    del out["usable_reason"]
    out["usable"] = len(checked)
    unread = (found["unread"] & tagged) - checked
    out["usable_scope"] = (
        f"isolated runs whose transcript was checked; {len(unread)} unreadable, "
        f"{len(tagged - checked - unread)} left none"
    )
    return out


def _agy_population_from_db(db: Path, since: int, now: int) -> dict[str, Any]:
    """Read agy-runtime-isolation's Brain dispatches and Antigravity stores, read-only.

    Kept out of `BRAIN_READERS` because `agy_confinement` scans external Antigravity conversation
    stores on disk rather than Brain SQLite alone; called by `collect_inputs` and by `chain_row`
    only when this row or the monitor's own row is requested.
    """
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            return _agy_population(con, since, now)
    except (sqlite3.Error, OSError, ValueError):
        return _unread_brain_population(AGY_CAPABILITY)


# testgen-lane (owner decision 2026-12-23): graded on the test-generation gate's saved result, not on
# dispatch edges (170 of its 187 credited runs also counted for the coverage autopilot). Its situation is a
# LOCAL test-writing run, the only kind that can run the gate; a hosted run cannot. Counting starts at the
# first run whose completion step recorded the gate. Invocation: the run saved a result. Usable: its last
# result measured everything it claims. Acted on: that result passed and the run pushed.
TESTGEN_CAPABILITY = "testgen-lane"
TESTGEN_BAR = (8, 10)  # saved results among the first runs that push work; stop 2027-03-31


def _testgen_population(con: sqlite3.Connection, since: int, now: int) -> dict[str, Any]:
    rows = con.execute(
        "SELECT r.run_id, r.ts, g.status, g.results_json, "
        f"{_PUSHED} AS pushed, o.adjudicated_verdict, o.verifier_verdict, o.durability, o.merged, "
        "o.failure_class FROM runs r LEFT JOIN testgen_gate_runs g ON g.run_id = r.run_id "
        "LEFT JOIN outcomes o ON o.run_id = r.run_id WHERE r.task_type = 'testgen' "
        "AND r.mode = 'local' AND r.ts BETWEEN ? AND ? ORDER BY r.ts",
        (since, now),
    ).fetchall()
    live = con.execute(
        "SELECT MIN(r.ts) FROM runs r JOIN testgen_gate_runs g ON g.run_id = r.run_id"
    ).fetchone()[0]
    counted = [r for r in rows if live is not None and r[1] >= live]
    saved = [(r, json.loads(r[3])[-1]) for r in counted if r[2] == "saved"]
    usable = [(r, last) for r, last in saved if last.get("measured")]
    acted = [r for r, last in usable if last.get("ok") and r[4]]
    pushed = [r for r in counted if r[4]]
    first = pushed[: TESTGEN_BAR[1]]
    keys = (
        "adjudicated_verdict",
        "verifier_verdict",
        "durability",
        "merged",
        "failure_class",
    )
    chain: dict[str, Any] = _classified_outcomes(
        [{"run_id": r[0], **dict(zip(keys, r[5:]))} for r in acted]
    )
    chain.update(
        invocation_count=len(saved),
        invocation_scope=(
            f"runs that saved the gate's result; {sum(r[2] == 'saved' for r in first)} of the first "
            f"{len(first)} that pushed work (bar {TESTGEN_BAR[0]} of {TESTGEN_BAR[1]}, stop 2027-03-31)"
        ),
        success_scope="runs whose tests passed the gate, merged and stayed durable",
    )
    out: dict[str, Any] = {
        "demand": len(counted),
        "demand_scope": "local test-writing runs; a hosted run cannot run the gate",
        "usable": len(usable),
        "usable_scope": "gate results that measured every check",
        "situation_chain": chain,
    }
    if len(rows) > len(counted):
        out.update(
            demand_before_surface=len(rows) - len(counted),
            demand_before_surface_basis="run",
            surface_live=time.strftime("%Y-%m-%d", time.gmtime(live if live is not None else now)),
        )
    return out


def _testgen_population_from_db(db: Path, since: int, now: int) -> dict[str, Any]:
    """Read testgen-lane's Brain dispatches, read-only."""
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            return _testgen_population(con, since, now)
    except (sqlite3.Error, OSError, ValueError):
        return _unread_brain_population(TESTGEN_CAPABILITY)


def _runtime_ac_population_from_db(db: Path, since: int, now: int) -> dict[str, Any]:
    """Read runtime-ac-checks Brain gate events and rechecks, read-only."""
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            return _runtime_ac_population(con, since, now)
    except (sqlite3.Error, OSError, ValueError):
        return _unread_brain_population(RUNTIME_AC_CAPABILITY)


# research-usage-guard (owner revival 2026-12-20, #1941): every research follow-up consults
# `research_usage_guard.assess_and_record_opportunity`, which appends one
# `research_usage_opportunities` row. Demand: opportunities in the window with ts>0 (ts=0 rows are
# missing-spec backfills and are excluded). Usable: rows with a recorded decision (every
# opportunity row). The rest of the row is read from the same table in the same situation:
# acted_on, admissions that dispatched and refusals/deferrals that did not; outcome, admitted rows
# with a terminal outcome plus refusals; success, admitted `completed` plus `duplicate` refusals
# (evaluator calls avoided). Dispatched admissions still in `dispatching` are `outcome_open` (can
# still resolve via `update_opportunity_outcome`); `deferred` rows never resolve and are counted in
# `outcome_no_merge` so a deferral-only window reads `outcome_unscoreable`, not waiting. An
# unreadable table is unmeasured (None), never zero.
# A live (ts>0) `missing-spec-objective-only` row is a refusal: `exp_abcd` records it with
# eligible=False when it skips model evaluation of a missing-spec experiment.
# An admission counts as acted on only once its terminal_outcome left `unknown`:
# `research_usage_guard._save_opportunity` commits `dispatching` at dispatch entry, and the table
# has no separate post-call dispatch column, so `unknown` is the only "not dispatched" reading.
RESEARCH_USAGE_GUARD_CAPABILITY = "research-usage-guard"
_RESEARCH_USAGE_REFUSALS = frozenset(
    {"duplicate", "blocked_by_anomaly", "blocked_by_limit", "missing-spec-objective-only"},
)
_RESEARCH_USAGE_DEFERRALS = frozenset({"deferred"})
# A postponement because the research arm is switched off is the switch's act, not a limit's.
_RESEARCH_USAGE_NOT_A_LIMIT = "research_arm_disabled"
RESEARCH_USAGE_GUARD_SUCCESS_SCOPE = "requests refused, so their evaluators never ran"
RESEARCH_USAGE_GUARD_USABLE_SCOPE = (
    "requests that met a limit and were refused or postponed (ts>0; excludes ts=0 missing-spec "
    "backfills); {admitted} admitted in the window, not counted"
)


def _research_usage_guard_unreadable() -> dict[str, Any]:
    return {
        "demand": None,
        "usable": None,
        "usable_scope": RESEARCH_USAGE_GUARD_USABLE_SCOPE.format(admitted="an unread number"),
        "situation_chain": {
            "invocation_count": None,
            "acted_on": None,
            **{field: None for field in CLASS_FIELDS.values()},
            "outcome_success": None,
            "success_scope": RESEARCH_USAGE_GUARD_SUCCESS_SCOPE,
        },
    }


def _research_usage_guard_counts(db: Path, since: int, now: int) -> dict[str, Any]:
    """_research_usage_guard_population over [since, now], read-only."""
    try:
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            return _research_usage_guard_population(con, since, now)
    except (sqlite3.Error, OSError, ValueError):
        return _research_usage_guard_unreadable()


def _research_usage_guard_population(
    con: sqlite3.Connection, since: int, now: int
) -> dict[str, Any]:
    """The guard in the situation it exists for (owner decision 2026-12-25): a request that meets a limit.

    demand: requests refused or postponed by a limit, plus any admitted although its signature had
    already been admitted (a limit that should have refused and did not). An ordinary admission is not
    the guard's work: until 2026-12-25 every admitted experiment that completed was its success (51 of
    54). A window with no such request reads `no_situation`, which is good news for a limit."""
    import research_usage_guard  # noqa: PLC0415 - schema owner checks its own table

    try:
        if not research_usage_guard._table_exists(con, "research_usage_opportunities"):
            return _research_usage_guard_unreadable()
        rows = con.execute(
            "SELECT decision, reason, signature, ts FROM research_usage_opportunities "
            "WHERE ts > 0 AND ts <= ? ORDER BY ts",
            (now,),
        ).fetchall()
    except sqlite3.Error:
        return _research_usage_guard_unreadable()
    refused = postponed = admitted = missed = 0
    seen: set[str] = set()
    for decision, reason, signature, ts in rows:
        kind = str(decision or "")
        inside = ts >= since
        if kind == "admitted":
            admitted += inside
            missed += inside and signature in seen
            seen.add(signature)
        elif kind in _RESEARCH_USAGE_REFUSALS:
            refused += inside
        elif kind in _RESEARCH_USAGE_DEFERRALS and reason != _RESEARCH_USAGE_NOT_A_LIMIT:
            postponed += inside
    stopped = refused + postponed
    return {
        "demand": stopped + missed,
        "demand_scope": f"requests that met a limit; {missed} of them admitted anyway",
        "usable": stopped,
        "usable_scope": RESEARCH_USAGE_GUARD_USABLE_SCOPE.format(admitted=admitted),
        "situation_chain": {
            "invocation_count": stopped,
            "acted_on": stopped,
            **{field: 0 for field in CLASS_FIELDS.values()},
            "outcome": refused,
            "outcome_no_merge": postponed,
            "outcome_success": refused,
            "success_scope": RESEARCH_USAGE_GUARD_SUCCESS_SCOPE,
        },
    }


# runtime-ac-checks (2026-12-12, owner decision): the situation is an agent PR whose issue names an
# executable acceptance check, not an issue carrying the `runtime-ac` label. Until this date the row's
# demand was the label population (`demand 1` in the 2026-12-12 switch review) while the keepalive
# ingest saw ~260 PRs a week and authored specs for about half: the row described a path that hardly
# carries traffic. Demand: distinct PRs the ingest authored a shadow spec for in the window whose spec
# holds at least one non-manual check. Usable requires a check verdict with an execution code
# on an identified PR head or merge commit. Actionable counts usable PRs with a failed verdict.
#
# Past usable (2026-12-19, owner decision "Count once the test is fixed"): the row is read in the
# hollow route's situation (`runtime_ac_hollow.chain`). acted_on: a hollow finding routed to the PR's
# agent; success: a later head or the merge PASSED the routed break check (the same
# `_confirmed_hollow_tests` rule the renewal probe reads through `defect_audit`); a later head or
# merge still hollow is a terminal failure; a merge whose recheck could not grade the break is
# excluded. Until this date these steps came from two October delivery edges onto keepalive runs, a
# different consumer, and no step past usable could ever see a strengthened test.
RUNTIME_AC_CAPABILITY = "runtime-ac-checks"
RUNTIME_AC_SUCCESS_SCOPE = (
    "routed hollow tests a later head or the merge passed the break check of; acted on = a "
    "hollow finding routed to the PR's agent"
)


def _runtime_ac_check_verdicts(evidence: Any) -> set[str]:
    return {
        row["status"]
        for row in evidence or []
        if isinstance(row, dict)
        and row.get("status") in ("PASS", "FAIL")
        and type(row.get("returncode")) is int
        and (
            row.get("type") in {"command", "frontend", "deliberate_break", "non_regression"}
            # The older head writer emitted only pytest command rows, without a type.
            or (row.get("type") is None and runtime_ac._invokes_pytest(row.get("command")))
        )
        # Older records could label a pytest command that never ran its tests as FAIL.
        and not runtime_ac.pytest_unrunnable_exit(row.get("command"), row["returncode"])
    }


def _runtime_ac_population(con: sqlite3.Connection, since: int, now: int) -> dict[str, Any]:
    demand: set[str] = set()
    verdicts_by_pr: dict[str, set[str]] = {}
    shadow: list[dict] = []
    for payload, created_ts in con.execute(
        "SELECT payload_json, created_ts FROM completion_events WHERE producer = 'runtime_ac_gate' "
        "AND phase = 'verification' AND created_ts BETWEEN ? AND ?",
        (since, now),
    ):
        try:
            gate = json.loads(payload).get("runtime_ac_gate") or {}
        except (ValueError, AttributeError):
            # Unmeasured past usable too: without a chain the row would fall back to the generic
            # delivery edges this population replaces.
            return {
                "demand": None,
                "usable": None,
                "actionable": None,
                "situation_chain": _unmeasured_hollow_chain("a gate event unreadable"),
            }
        if isinstance(gate, dict):
            shadow.append({**gate, "created_ts": int(created_ts or 0)})
        target = str(gate.get("target") or "")
        if not target or gate.get("shadow_only") is not True:
            continue
        if target not in demand and gate.get("spec_path"):
            try:
                spec = json.loads(Path(str(gate["spec_path"])).read_text(encoding="utf-8"))
                checks = [
                    check
                    for criterion in spec.get("acceptance_criteria") or []
                    for check in criterion.get("checks") or []
                ]
                if any(c.get("type") != "manual" for c in checks):
                    demand.add(target)
            except (OSError, ValueError, TypeError, AttributeError):
                pass  # a spec file gone since: the PR is not counted on either side
        if gate.get("gate_status") == "executed" and re.fullmatch(
            r"[a-fA-F0-9]{40}", str(gate.get("observed_head_sha") or "")
        ):
            if verdicts := _runtime_ac_check_verdicts(gate.get("audit_evidence")):
                verdicts_by_pr.setdefault(target, set()).update(verdicts)
    rechecks: list[dict] = []
    unreadable_rechecks = 0
    for payload, created_ts in con.execute(
        "SELECT payload_json, created_ts FROM completion_events WHERE producer = 'runtime_ac_gate' "
        "AND phase = 'post_merge_recheck' AND created_ts BETWEEN ? AND ?",
        (since, now),
    ):
        try:
            result = json.loads(payload).get("runtime_ac_post_merge") or {}
        except (ValueError, AttributeError):
            # usable skips it; the hollow chain cannot (it may be the merge observation)
            unreadable_rechecks += 1
            continue
        if isinstance(result, dict):
            rechecks.append({**result, "created_ts": int(created_ts or 0)})
        if (
            result.get("result") in ("PASS", "FAIL")
            and result.get("pr")
            and re.fullmatch(r"[a-fA-F0-9]{40}", str(result.get("merge_sha") or ""))
        ):
            if verdicts := _runtime_ac_check_verdicts(result.get("check_evidence")):
                verdicts_by_pr.setdefault(str(result["pr"]), set()).update(verdicts)
    usable = demand & verdicts_by_pr.keys()
    return {
        "demand": len(demand),
        "usable": len(usable),
        "actionable": sum("FAIL" in verdicts_by_pr[pr] for pr in usable),
        "usable_scope": "agent PRs with an executable acceptance spec whose checks returned PASS "
        "or FAIL on the PR head or on the merge commit",
        "situation_chain": (
            _unmeasured_hollow_chain(f"{unreadable_rechecks} merge rechecks unreadable")
            if unreadable_rechecks
            else runtime_ac_hollow_chain(shadow, rechecks, since, now)
        ),
    }


def _unmeasured_hollow_chain(why: str) -> dict[str, Any]:
    return {
        "acted_on": None,
        **{field: None for field in CLASS_FIELDS.values()},
        "outcome_success": None,
        "success_scope": f"unmeasured: {why}",
    }


def runtime_ac_hollow_chain(
    shadow: list[dict], rechecks: list[dict], since: int, now: int, path: Path | None = None
) -> dict[str, Any]:
    """runtime-ac-checks past usable, from `runtime_ac_hollow.chain` (the one classifier); every
    field None when the routed record cannot be read: unmeasured, never zero."""
    import runtime_ac_hollow  # noqa: PLC0415 - the record's owner reads its own record

    fields: dict[str, Any] = {field: 0 for field in CLASS_FIELDS.values()}
    try:
        got = runtime_ac_hollow.chain(
            since=since, now=now, events=shadow, post_merge=rechecks, path=path
        )
    except OSError as exc:
        return _unmeasured_hollow_chain(
            f"routed hollow-task record unreadable ({type(exc).__name__})"
        )
    fields.update(
        acted_on=got["acted_on"],
        outcome=got["outcome"],
        outcome_open=got["outcome_open"],
        outcome_excluded=got["outcome_excluded"],
        outcome_success=got["outcome_success"],
    )
    scope = RUNTIME_AC_SUCCESS_SCOPE
    if got["malformed_records"]:
        scope += f"; {got['malformed_records']} routed records unreadable"
    fields["success_scope"] = scope
    return fields


BRAIN_READERS: dict[str, Callable[[sqlite3.Connection, int, int], dict[str, Any]]] = {
    RUNTIME_AC_CAPABILITY: _runtime_ac_population,
    REPO_PLAYBOOK_CAPABILITY: _repo_playbook_population,
    TESTGEN_CAPABILITY: _testgen_population,
    RESEARCH_USAGE_GUARD_CAPABILITY: _research_usage_guard_population,
}


# The counts a BRAIN_POPULATIONS entry may declare. `invocation_count` is an OWN-RECORD reading: it
# replaces the ledger's invocation events in `report()`, which keeps the ledger count beside it.
BRAIN_POPULATION_COUNTS = ("demand", "usable", "invocation_count")


def _brain_populations(con: sqlite3.Connection, since: int, now: int) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for cid, spec in BRAIN_POPULATIONS.items():
        row: dict[str, Any] = {}
        for key in BRAIN_POPULATION_COUNTS:
            if key in spec:
                try:
                    row[key] = int(con.execute(spec[key], (since, now)).fetchone()[0])
                except sqlite3.Error:
                    row[key] = None  # unread: unmeasured, never zero
        for key in ("usable_scope", "invocation_scope"):
            if key in spec:
                row[key] = spec[key]
        out[cid] = row
    for cid, reader in BRAIN_READERS.items():
        try:
            out[cid] = reader(con, since, now)
        except sqlite3.Error:
            out[cid] = _unread_brain_population(cid)
    return out


# The closer's stalled-PR hook (lane_hooks `closer:stall`) records, per item, which capabilities the
# hook offered and what each preparer returned. The SITUATION is written by the closer, not by the
# capability: an unmerged PR it dispatched a repair for. Usable: the capability's preparer returned text
# for that PR (`invoke` or `hold` — the hold arm is built and discarded, so it is usable output the arm
# withholds). Counted as distinct PRs.
#
# partitioned-review was read here, at `closer:judge`, until 2026-12-12. The owner moved it to corpus
# reviews that day (option A of its assessment, PR #1753), so its row is now read in that situation
# (`_corpus_review_population` below). The judge journal is no longer its population: the hook binds
# nothing, and that population would read zero demand, which the weekly review would take for
# "no demand" (ADDING_CAPABILITIES Part 3, A1).
STALL_HOOK_CAPABILITIES = (
    "stall-watcher",
    "redirect-policy",
    "redirect-plan",
    "live-keepalive-supervisor",
)


# The rest of a stall-hook row is read in the same situation (2026-12-10). Until then only demand and
# usable were: invocation counted every ledger invocation on every surface, and acted_on/outcome/
# success counted Brain edges from other consumers. live-keepalive-supervisor's row read "invocation
# 79; usable 12; acted_on 4; success 0" on 2026-12-10: 67 of the 79 were its daily stage-2 tick phase,
# and the 4 were issues close_verified_issues closed in November, before the hook existed, whose
# outcome rows carry no merge and so could never be a success. Nothing in the row read the 12 stalled
# PRs. Here, at closer:stall: invocation is a stalled PR the hook consulted the capability for (any
# arm or answer); acted_on, one whose continuation was dispatched with its text (the invoke arm; the
# hold arm's text is withheld); outcome, the closer's disposition for it after that first dispatch, by
# the hook's own reader (lane_hooks.stall_outcome: met/followup merged, parked did not, obsolete or
# nothing yet is open); success, merged.
STALL_HOOK_ANSWERS = ("invoke", "hold", "declined", "not_applicable", "no_invoker", "error")
STALL_SUCCESS_SCOPE = "stalled PRs continued with its text that then merged (closer disposition)"


def _closer_hook_populations(
    now: int, path: Path | None = None, outcomes: Path | None = None, *, since: int | None = None
) -> dict[str, dict] | None:
    rounds = _core_journal(path or _state_dir() / "closer-core/rounds.jsonl", now, since=since)
    if rounds is None:
        return None
    stalls: set[str] = set()
    first_seen: dict[str, int] = {}
    hook_live: int | None = None
    usable: dict[str, set[str]] = {cid: set() for cid in STALL_HOOK_CAPABILITIES}
    consulted: dict[str, set[str]] = {cid: set() for cid in STALL_HOOK_CAPABILITIES}
    acted: dict[str, dict[str, int]] = {cid: {} for cid in STALL_HOOK_CAPABILITIES}
    for row in rounds:
        stamp = int(datetime.fromisoformat(row["ts"].replace("Z", "+00:00")).timestamp())
        for item in row["items"]:
            target = item.get("target")
            if not target:
                continue
            if item.get("action") == "repair-dispatch" and item.get("verdict") == "UNMERGED":
                stalls.add(target)
                first_seen[target] = min(first_seen.get(target, stamp), stamp)
            hook = item.get("stall_hook")
            if isinstance(hook, dict):
                stalls.add(target)
                first_seen[target] = min(first_seen.get(target, stamp), stamp)
                hook_live = stamp if hook_live is None else min(hook_live, stamp)
                for cid in STALL_HOOK_CAPABILITIES:
                    if cid in (hook.get("invoke") or []) or cid in (hook.get("hold") or []):
                        usable[cid].add(target)
                    if any(cid in (hook.get(k) or []) for k in STALL_HOOK_ANSWERS):
                        consulted[cid].add(target)
                    if cid in (hook.get("invoke") or []):
                        first = acted[cid].get(target)
                        acted[cid][target] = stamp if first is None else min(first, stamp)
    read = None
    try:
        import lane_hooks  # noqa: PLC0415 - lane_hooks imports this module lazily too

        read = lane_hooks.stall_outcome(outcomes)
    except OSError:
        pass  # the closer's outcome log unread: outcome unmeasured, never zero
    # DEMAND SINCE THE HOOK EXISTED (2026-12-21, F2). A PR that stalled before the closer's first
    # stall_hook record could never meet these capabilities: on 2026-12-21, 306 of the 427 stalls in
    # the window predate the hook (2026-12-06). They print beside demand, never in it.
    before = (
        set()
        if hook_live is None
        else {t for t in stalls if first_seen.get(t, hook_live) < hook_live}
    )
    split = {}
    if before:
        split = {
            "demand_before_surface": len(before),
            "demand_before_surface_basis": "stalled",
            "surface_live": time.strftime("%Y-%m-%d", time.gmtime(hook_live)),
        }
    out = {}
    for cid in STALL_HOOK_CAPABILITIES:
        verdicts = None if read is None else [read(t, since) for t, since in acted[cid].items()]
        out[cid] = {
            **split,
            "demand": len(stalls - before),
            "usable": len(usable[cid]),
            "usable_scope": "stalled PRs for which its closer:stall preparer returned text",
            "situation_chain": {
                "invocation_count": len(consulted[cid]),
                "acted_on": len(acted[cid]),
                **{field: 0 for field in CLASS_FIELDS.values()},
                "outcome": None if verdicts is None else sum(v is not None for v in verdicts),
                "outcome_open": None if verdicts is None else sum(v is None for v in verdicts),
                "outcome_success": None if verdicts is None else sum(v is True for v in verdicts),
                "success_scope": STALL_SUCCESS_SCOPE,
            },
        }
    return out


# Capabilities whose only live mechanism is a lane PREPARER (lane_hooks.PREPARERS) at the opener's start
# or the closer's repair/salvage, and whose row nothing else reads (2026-12-13). lane_hooks records
# each arm through capability_propensity under `ref="advice:<digest>"`, and the generic row drops
# every `advice:` ref (advisor self-reports, #471), so these rows read `invocation 0; first_break
# not_invoked` while the same report's lane-hook section printed cross-repo-coordination "invoke
# 12/12 judged (18 assigned)". Read here, in the hooks' own record (`lane_hooks.arm_records`, the
# population `lane_hooks.compare` judges): invocation, a target the preparer applied to (an arm was
# drawn: its text was built, on either arm); usable, the same targets (the text exists, as for the
# stall hook); acted_on, a target whose brief carried the text (the invoke arm; the hold arm's text
# is withheld); outcome, the lane's own reader for the hook of its first invoke arm
# (lane_hooks.compare's reader: the closer's disposition), None while the lane has not decided;
# success, True. Demand stays the capability's own situation query.
LANE_ARM_CAPABILITIES = (
    "cross-repo-coordination",
    "epic-decomposition",
    "frontend-verifier",
)
# cross-repo-coordination's acted_on is the DELIVERED PR (owner decision F1, 2026-12-21: a column reads
# the capability's own record). Its brief asks for a 'Cross-repo order' section in the PR body, so a
# briefed target counts as acted on when a PR linked to it carries that section. "The brief carried the
# text" only repeats the invocation. Read on 2026-12-23: 20 of 21 briefed issues' PRs carry it and 0 of
# 11 withheld ones do.
PLAN_SECTION_CAPABILITY = "cross-repo-coordination"
# The section's label opening a line (a heading, bold, or "label:"), never the phrase in prose: agents
# paste the brief itself into PR bodies (Portable-Alpha-Extension-Model#2608), and that is not a plan.
PLAN_SECTION = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+(?:[^\w\n]|\d)*cross-repo order\b"
    r"|(?:[-*][ \t]+)?(?:\*\*|__)?cross-repo order[ \t]*(?::|\*\*|__|\r?$))",
    re.I | re.M,
)
PLAN_SECTION_SUCCESS_SCOPE = "targets whose PR carries a 'Cross-repo order' section and whose issue the closer then judged met"
LANE_ARM_USABLE_SCOPE = "targets whose lane preparer built its text (invoke or hold arm)"
LANE_ARM_SUCCESS_SCOPE = "targets briefed with its text whose issue the closer then judged met"


def _lane_arm_reader(hook: str, cid: str) -> Callable[[str, int], bool | None]:
    import lane_hooks  # noqa: PLC0415 - lane_hooks imports this module lazily too

    lane = hook.split(":", 1)[0]
    return (
        lane_hooks.CAPABILITY_OUTCOME_READERS.get((hook, cid))
        or lane_hooks.HOOK_OUTCOME_READERS.get(hook)
        or lane_hooks.OUTCOME_READERS[lane]
    )()


# frontend-verifier's usable step is the VERIFIER'S OWN RESULT (2026-12-13), not the brief: an arm
# proves only that the agent was asked to serve the page and drive it. Usable: an invoke-arm target
# with a frontend_verify.py run (any verdict) recorded in the target's own checkout after the arm,
# matched by repository and the lanes' branch name (`<agent>/issue-N`, `closer-rK/issue-N`).
# Acted on: those targets (the agent delivered with the verdict in hand); outcome and success as for
# the other lane-arm rows. The run record starts with this change, so arms before it can show no run
# and read not usable: "instructed but never ran" breaks at usable. The tick doctor's heartbeat is
# never a run (it names no checkout).
VERIFIED_RUN_CAPABILITIES = ("frontend-verifier",)
FRONTEND_USABLE_SCOPE = (
    "briefed targets with a frontend_verify.py verdict recorded on their own branch (runs recorded "
    "from 2026-12-13)"
)
# AN ARM FROM BEFORE THE RUN RECORD IS UNMEASURED, NEVER UNUSABLE (2026-12-20). The record went live
# with the first deploy carrying #1807 (ed816a33, mirror-sync-history 2026-12-13T09:13:54Z). All
# three invoke arms the row held were drawn before it (12-06 23:17Z, 12-13 02:33Z and 03:52Z), so
# the row printed `usable 0; first_break unusable` for a week. The agents' own dispatch logs show
# two of the three DID run frontend_verify.py and used its verdicts (trip-planner#2146's repair: six
# runs, a failing refresh path found and fixed; #2147's salvage: `ok: false` pasted into #2151).
# No record could hold them, and one sentinel must not mean both "not recorded" and "never ran":
# those arms print beside usable, and with no invoke arm after the record usable is unmeasured.
FRONTEND_RUNS_LIVE = 1797153234  # 2026-12-13T09:13:54Z
FRONTEND_BEFORE_RECORD_REASON = (
    "every invoked target ({n}) was invoked only before frontend_verify.py's run record went live "
    "2026-12-13T09:13Z; none since"
)
# Lane branches: the opener's `<agent>/issue-N` for every agent the router can start, this tool's
# provision defaults, and closer-core's numbered repair branches. Provision also resumes checkouts
# with a hyphenated suffix on their issue branch. The agents come from router.agent_names(), so a
# newly routed agent's runs count without editing this file (agy's were missed while it was a list).
_LANE_PREFIXES = ("orch", "orchestrator")


@functools.lru_cache(maxsize=1)
def _issue_branch() -> re.Pattern[str]:
    import router  # noqa: PLC0415

    names = sorted({*router.agent_names(), *_LANE_PREFIXES})
    prefixes = "|".join(re.escape(n) for n in names) + "|closer-r[0-9]+"
    return re.compile(rf"(?:{prefixes})/issue-([0-9]+)(?:-[^/]+)?")


def _frontend_runs(path: Path | None = None) -> list[dict] | None:
    """frontend_verify.py's run records; [] when none was ever written, None when unreadable."""
    import frontend_verify  # noqa: PLC0415

    try:
        text = (path or frontend_verify.runs_path()).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []  # written by every --url run since 2026-12-13: absent means none ran
    except (OSError, UnicodeDecodeError):
        return None
    runs = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            runs.append(row)
    return runs


def _verified(target: str, since: int, runs: list[dict]) -> bool:
    repo, _, number = target.partition("#")
    for run in runs:
        match = _issue_branch().fullmatch(str(run.get("branch") or ""))
        if (
            match
            and match.group(1) == number
            and str(run.get("repo") or "").lower() == repo.lower()
            and isinstance(run.get("ts"), (int, float))
            and run["ts"] >= since
        ):
            return True
    return False


def linked_pr_bodies(gh_fn: Callable, targets: Iterable[str]) -> dict[str, list[str]] | None:
    """{issue target: bodies of the PRs linked to it}, one GraphQL query per 25 targets.

    None when any read fails: a partial answer would read an unread PR as one without the section.
    """
    out: dict[str, list[str]] = {}
    wanted = sorted(set(targets))
    for start in range(0, len(wanted), 25):
        batch = wanted[start : start + 25]
        parts = []
        for index, target in enumerate(batch):
            repo, _, number = target.partition("#")
            owner, _, name = repo.partition("/")
            if not (name and number.isdigit()):
                return None
            parts.append(
                f"t{index}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)})"
                f"{{issue(number:{number}){{closedByPullRequestsReferences("
                "first:100,includeClosedPrs:true){pageInfo{hasNextPage} nodes{body}}}}"
            )
        ok, raw, _err = gh_fn(["api", "graphql", "-f", "query=query {" + " ".join(parts) + "}"])
        if not ok:
            return None
        try:
            answer = json.loads(raw)
            if answer.get("errors"):
                return None
            for index, target in enumerate(batch):
                linked = answer["data"][f"t{index}"]["issue"]["closedByPullRequestsReferences"]
                if linked["pageInfo"]["hasNextPage"]:
                    return None
                out[target] = [str(node["body"] or "") for node in linked["nodes"]]
        except (AttributeError, KeyError, TypeError, ValueError):
            return None
    return out


def _lane_arm_populations(
    now: int,
    ledger: dict | None = None,
    reader: Callable[[str, str], Callable[[str, int], bool | None]] | None = None,
    runs: list[dict] | None | bool = False,
    pr_bodies: Callable[[Iterable[str]], dict[str, list[str]] | None] | None = None,
    *,
    since: int | None = None,
) -> dict[str, dict]:
    """`runs`: frontend_verify.py's records (False: read them from the state dir; None: unread).
    `pr_bodies`: linked PR bodies per target; without it the delivered section is unmeasured."""
    import lane_hooks  # noqa: PLC0415

    run_records = _frontend_runs() if runs is False else runs

    caps = (
        ledger
        if ledger is not None
        else production_ledger(capabilities.load_declared(capabilities.REG))
    )
    out: dict[str, dict] = {}
    readers: dict[str, Callable[[str, int], bool | None] | None] = {}
    for cid in LANE_ARM_CAPABILITIES:
        hooks = sorted(
            {
                str((e.get("metadata") or {}).get("lane_hook"))
                for e in (caps.get(cid) or {}).get("event_history") or []
                if (e.get("metadata") or {}).get("lane_hook")
            }
        )
        armed: set[str] = set()
        first_invoke: dict[str, tuple[int, str]] = {}
        # A verified-run capability's cutoff applies to each RECORD before the earliest-per-target
        # merge: a target invoked at one hook before the run record and at another after it keeps
        # its later invoke for the run match (CodeRabbit on #1936).
        # arm_records keeps the first assignment per target, so the cutoff is passed to it (`since`)
        # rather than applied afterwards: a later invoke at the SAME hook survives it too.
        cutoff = FRONTEND_RUNS_LIVE if cid in VERIFIED_RUN_CAPABILITIES else 0
        early: set[str] = set()
        for hook in hooks:
            for rec in lane_hooks.arm_records(hook, cid, ledger=caps):
                if not _in_window(rec["ts"], now, since=since):
                    continue
                armed.add(rec["target"])
                if rec["arm"] == "invoke" and rec["ts"] < cutoff:
                    early.add(rec["target"])
            # A window's first invoke per target is the first INSIDE it (CodeRabbit on #2117):
            # filtering after arm_records' first-per-target choice drops a target whose earlier
            # invoke predates the window, so the window start is passed in with the cutoff.
            floor = max(cutoff, since or 0) if since is not None else cutoff
            eligible = (
                lane_hooks.arm_records(hook, cid, ledger=caps, since=floor)
                if floor
                else lane_hooks.arm_records(hook, cid, ledger=caps)
            )
            for rec in eligible:
                if rec["arm"] == "invoke" and _in_window(rec["ts"], now, since=since):
                    seen = first_invoke.get(rec["target"])
                    if seen is None or rec["ts"] < seen[0]:
                        first_invoke[rec["target"]] = (rec["ts"], hook)
        usable: int | None = len(armed)
        usable_scope = LANE_ARM_USABLE_SCOPE
        usable_reason = None
        if cid in VERIFIED_RUN_CAPABILITIES:
            usable_scope = FRONTEND_USABLE_SCOPE
            # Targets whose every invoke predates the record: unmeasured, printed beside usable.
            before = len(early - set(first_invoke))
            if not isinstance(run_records, list):
                usable = None
                first_invoke = {}
                if before:  # an unmeasured usable prints its reason, never its scope: say it there
                    usable_reason = (
                        "frontend_verify.py run record unreadable; "
                        f"+{before} targets invoked only before the record, unmeasured"
                    )
            elif before and not first_invoke:
                usable = None
                usable_reason = FRONTEND_BEFORE_RECORD_REASON.format(n=before)
            else:
                first_invoke = {
                    t: v for t, v in first_invoke.items() if _verified(t, v[0], run_records)
                }
                usable = len(first_invoke)
            if before and usable is not None:
                usable_scope += f"; +{before} targets invoked only before the record, unmeasured"
        acted_unread = usable is None
        if cid == PLAN_SECTION_CAPABILITY and first_invoke:
            bodies = pr_bodies(first_invoke) if pr_bodies is not None else None
            if bodies is None:
                acted_unread = True
            else:
                first_invoke = {
                    t: v
                    for t, v in first_invoke.items()
                    if any(PLAN_SECTION.search(body) for body in bodies.get(t, []))
                }
        results: list[bool | None] = []
        unread = False
        for target, (ts, hook) in {} if acted_unread else first_invoke.items():
            key = f"{hook}|{cid}"
            if key not in readers:
                try:
                    readers[key] = (reader or _lane_arm_reader)(hook, cid)
                except Exception:  # noqa: BLE001 - an unreadable outcome source is unmeasured
                    readers[key] = None
            read = readers[key]
            if read is None:
                unread = True
                break
            try:
                results.append(read(target, ts))
            except Exception:  # noqa: BLE001 - one unreadable outcome stays undecided
                results.append(None)
        verdicts = None if unread or acted_unread else results
        chain: dict[str, Any] = {
            "invocation_count": len(armed),
            "acted_on": None if acted_unread else len(first_invoke),
            **{field: 0 for field in CLASS_FIELDS.values()},
            "outcome": None if verdicts is None else sum(v is not None for v in verdicts),
            "outcome_open": None if verdicts is None else sum(v is None for v in verdicts),
            "outcome_success": None if verdicts is None else sum(v is True for v in verdicts),
            "success_scope": (
                PLAN_SECTION_SUCCESS_SCOPE
                if cid == PLAN_SECTION_CAPABILITY
                else LANE_ARM_SUCCESS_SCOPE
            ),
        }
        out[cid] = {
            "usable": usable,
            "usable_scope": usable_scope,
            "situation_chain": chain,
            "armed_targets": sorted(armed),
        }
        if usable_reason:
            out[cid]["usable_reason"] = usable_reason
    return out


# partitioned-review's situation since 2026-12-12 (owner decision, option A of its assessment, PR #1753):
# a CORPUS of claims that one lead disposes and that two witnesses of different providers can re-read,
# at least TRIAL_MIN_ITEMS (20) items. Two live populations, both written by the LEAD, never by the
# capability, so demand is measured whether or not the review ran:
#   * research-program D4 verifications (`D4-verify-merged-*` units done in the program's queue) whose
#     table parses to >= 20 merged PRs, by `partitioned_review.d4_items`, the parser the trial uses;
#   * repo-audit phase 3, the candidate findings a round disposes against the tip: the program's
#     `D-audit-*` units done in the queue, counted when the artifact states `Phase 3 candidates: N`
#     with N >= 20. A round that states no count is UNKNOWN (`demand_unknown`), never a zero and never
#     a member: the audit records do not carry the corpus size until the brief asks for that line.
#     Interactive phase-3 corpora reach no queue; one the trial record holds is counted from there.
# The rest of the chain is the trial record (`partitioned_review.trial_rows`), in corpus units. The
# WIRING steps read every trial's rows: offered, the review step offered it (a row past the advisor);
# invoked, the review ran (a plan and its synthesis exist); usable, every partition complete and its
# adjudication too (a counted corpus). They are facts about whether the review was offered and ran, and
# a re-registered trial does not undo them: until 2026-12-16 they read the current TRIAL_ID only, so
# PRC-2 (2026-12-15) dropped the review PRC-1 ran and scored on 2026-12-13 and the row fell back to
# `not_offered`, the misreading this row exists to prevent. The SCORED steps read the second reader's
# population since PRC-4 (2026-12-19, `partitioned_review.second_reader_population`: PRC-3's review-only
# items, then the current trial's): acted on, the corpus put a review-only finding (`b`, a defect the
# review confirmed with valid citations that the lead's sealed table did not mark) into that
# population, which the trial then judges; outcome, at least one of those findings has a FINAL truth
# (its 30-day repair window closed, decided by durability_sweep's repair rule and the deliberate-break
# check, never by a reader); success, at least one is REAL. Until PRC-4 success was any `b`, which
# PRC-3 showed is not the same thing (its 15 `b` items include findings no repair or check confirms).
# An audit assertion is no merged PR, so no truth source reads it: audit corpora stop at usable. No
# production consumer acts on the review yet: the trial is its consumer until it decides. The pass
# number stays `partitioned_review.py trial-status`.
# The D4 SURFACE WAS UNBOUND ON 2026-12-19 (owner decision after PRC-4 FAILED). Whether the D4 tables
# are still this capability's situation is read from ONE place, the advisor's declared binding for
# `research-program:review` (`_research_review_bound`), never from a date or a second flag here: while
# it is unbound, D4 units leave the demand and the research surface's trial rows leave every step, and
# the rows are printed once as HISTORY (all time, never counted), as the closer:judge arms are. Without
# that, demand would keep counting D4 tables nothing reviews, and the row would read as broken wiring
# (`not_offered`) and invite another trial of a surface the owner closed. Re-binding restores all of it.
CORPUS_REVIEW_CAPABILITY = "partitioned-review"
CORPUS_RAN_STATUSES = frozenset({"scored", "incomplete", "unsealed"})
# PRC-5's arrival rows (partitioned_review.AUDIT_ARRIVAL_STATUSES) are written before any review: a
# qualifying one is a situation the review has not been offered yet, never a review that ran.
CORPUS_NOT_OFFERED_STATUSES = frozenset(
    {
        "too_small",
        "not_offered",
        "awaiting_review",
        "no_candidate_file",
        "invalid_candidate_file",
        "unstated_count",
    }
)
CORPUS_DEMAND_SCOPE = "corpora of >= 20 items: research-program D4 verifications and repo-audit phase-3 candidate sets"
CORPUS_DEMAND_SCOPE_RETIRED = (
    "corpora of >= 20 items: repo-audit phase-3 candidate sets (research-program D4 verifications "
    "unbound 2026-12-19)"
)
CORPUS_UNSIZED_LABEL = "audit rounds state no phase-3 candidate count"
CORPUS_UNREAD_LABEL = "unread artifacts"
CORPUS_SUCCESS_SCOPE = (
    "corpora whose review-only finding (a defect the lead's sealed disposition missed, every citation "
    "valid) is REAL by a truth no reader wrote: PRC-5 (repo-audit phase-3 lists), the filed finding "
    "closed within 30 days by a merged PR whose deliberate-break check passes; PRC-4 (D4, FAIL) was "
    "a stated repair or a contradicting break check (pass number: partitioned_review.py trial-status)"
)


def _research_program_home() -> Path:
    return Path(
        os.environ.get(
            "RESEARCH_PROGRAM_HOME", str(Path.home() / ".codex/automations/research-program")
        )
    )


def _research_review_bound() -> bool:
    """True while partitioned-review is declared on the research program's D4 review surface."""
    import capability_advisor  # noqa: PLC0415 - the one record of the binding
    import partitioned_review  # noqa: PLC0415

    declared = capability_advisor.SURFACE_BINDINGS.get(
        partitioned_review.RESEARCH_REVIEW_SURFACE, {}
    )
    return CORPUS_REVIEW_CAPABILITY in declared


def _corpus_review_demand(
    now: int, home: Path | None = None, *, d4: bool = True
) -> tuple[set[str], dict[str, int]] | None:
    """The qualifying corpora the leads disposed in the window (keys: the artifact's real path), and
    the done units whose corpus size is unknown, by reason (`unsized`: an audit round that states no
    count; `unread`: an artifact that cannot be read). None when the program's queue is unread."""
    import partitioned_review  # noqa: PLC0415 - the trial's own parser and threshold

    queue = (home or _research_program_home()) / "queue.jsonl"
    try:
        lines = queue.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    since = now - WINDOW_DAYS * 86400
    members: set[str] = set()
    unknown = {"unsized": 0, "unread": 0}
    for line in lines:
        try:
            unit = json.loads(line)
        except ValueError:
            continue
        if not isinstance(unit, dict) or unit.get("status") != "done":
            continue
        uid = str(unit.get("id") or "")
        audit, is_d4 = uid.startswith("D-audit-"), uid.startswith("D4-verify-merged")
        if not (audit or (is_d4 and d4)):
            continue
        out = str(unit.get("out") or "")
        done = _iso_s(unit.get("done_at"))
        if done is None:  # an older row with no stamp: the artifact's own time places it
            try:
                done = int(Path(out).stat().st_mtime)
            except (OSError, ValueError):
                unknown["unread"] += 1
                continue
        if not since <= done <= now:
            continue
        try:
            text = Path(out).read_text(encoding="utf-8")
        except (OSError, ValueError):
            unknown["unread"] += 1  # a done unit whose artifact cannot be read: size unknown
            continue
        if is_d4:
            size: int | None = len(partitioned_review.d4_items(text))
        else:
            stated = partitioned_review.PHASE3_CANDIDATES.search(text)
            size = int(stated.group(1)) if stated else None
        if size is None:
            unknown["unsized"] += 1
        elif size >= partitioned_review.TRIAL_MIN_ITEMS:
            members.add(os.path.realpath(out))
    return members, unknown


def _corpus_key(row: Mapping[str, Any]) -> str:
    ref = row.get("corpus_ref")
    if ref:
        ref_str = str(ref)
        if row.get("surface") == "research-program:review":
            return os.path.realpath(ref_str)
        try:
            ref_path = Path(ref_str)
            has_sep = os.sep in ref_str or (os.altsep is not None and os.altsep in ref_str)
            is_abs_file_like = (
                os.path.isabs(ref_str)
                and not ref_str.endswith(("/", os.sep))
                and not ref_path.is_dir()
            )
            if is_abs_file_like or (has_sep and ref_path.is_file()):
                return os.path.realpath(ref_str)
        except (OSError, ValueError):
            pass
    return f"corpus:{row.get('corpus_id') or row.get('lead_sha256') or ref}"


def _corpus_trial_chain(
    now: int,
    since: int | None = None,
    trial_file: Path | None = None,
    *,
    research: bool | None = None,
) -> dict[str, Any] | None:
    """The trial record's steps over corpora whose row falls in [since, now]. None when unread.
    `research` keeps every surface (None), only the D4 review surface (True), or every other (False).
    """
    import partitioned_review  # noqa: PLC0415

    try:
        rows = partitioned_review.trial_rows(trial_file, trial=None)
    except (OSError, ValueError):
        return None
    since = now - WINDOW_DAYS * 86400 if since is None else since
    population = partitioned_review.second_reader_population(rows)
    truth_file = (
        trial_file.parent / partitioned_review.second_reader_truth_path().name
        if trial_file
        else None
    )
    try:
        truths = partitioned_review.second_reader_truths(truth_file)
    except OSError:
        return None
    unit_truths: dict[tuple[str, str], set[str]] = defaultdict(set)
    for unit in population["units"]:
        corpus = population["corpora"][unit["corpus"]]
        truth = (truths.get(unit["unit"]) or {}).get("truth") or partitioned_review.TRUTH_PENDING
        unit_truths[(corpus["trial"], corpus["corpus_id"])].add(truth)
    counted = {id(r) for r in partitioned_review._trial_counted_rows(rows)}
    seen: dict[str, set[str]] = defaultdict(set)
    fabricated_keys: set[str] = set()
    for row in rows:
        ts = row.get("ts")
        if not isinstance(ts, (int, float)) or not since <= ts <= now:
            continue
        if int(row.get("items") or 0) < partitioned_review.TRIAL_MIN_ITEMS:
            continue
        if research is not None and research != (
            row.get("surface") == partitioned_review.RESEARCH_REVIEW_SURFACE
        ):
            continue
        key = _corpus_key(row)
        status = row.get("status")
        seen["situation"].add(key)
        if status not in CORPUS_NOT_OFFERED_STATUSES:
            seen["offered"].add(key)
        # An `incomplete` row with no partition count is a staging abort written before 2026-12-13
        # (now `unstaged`): no reader ran, so it is offered, never invoked.
        if status in CORPUS_RAN_STATUSES and (
            status != "incomplete" or row.get("partitions_total") is not None
        ):
            seen["invoked"].add(key)
        if id(row) in counted:
            seen["usable"].add(key)
            ident = (
                str(row.get("trial")),
                str(row.get("corpus_id") or row.get("lead_sha256") or ""),
            )
            found = unit_truths.get(ident)
            if not found:
                continue  # no review-only finding of the second reader's population: wiring only
            has_fabricated = bool(row.get("fabricated"))
            if has_fabricated:
                fabricated_keys.add(key)
            seen["acted"].add(key)
            if found & partitioned_review.FINAL_TRUTHS:
                seen["outcome"].add(key)
            if partitioned_review.TRUTH_REAL in found and not has_fabricated:
                seen["success"].add(key)
    seen["success"] -= fabricated_keys
    return seen


# The closer:judge arms partitioned-review drew from 2026-12-09 until the hook was unbound on 2026-12-12
# stay visible on its row as HISTORY, never counted in it: lane_hooks.review() lists bound hooks only, so
# with the hook unbound nothing else prints them. Read by lane_hooks.compare through the hook's own
# reader, judge_outcome (truth the judge did not write), so this line and any arm comparison agree.
def _judge_hook_history(now: int | None = None, ledger: dict | None = None) -> dict[str, Any]:
    """The closer:judge invoke/hold arms and their judge_outcome scores, or `unmeasured` with why."""
    try:
        import lane_hooks  # noqa: PLC0415 - lane_hooks imports this module lazily too

        hook = lane_hooks.CLOSER_JUDGE_HOOK
        try:
            if ledger is None:
                import capabilities  # noqa: PLC0415

                # The ledger is replaced atomically. Read the persisted arm events once, with a
                # missing file distinguishable from a valid payload containing no assignments.
                ledger = capabilities._read_ledger_unlocked(Path(capabilities.REG))["capabilities"]
            records = lane_hooks.arm_records(hook, CORPUS_REVIEW_CAPABILITY, ledger=ledger)
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            return {"hook": hook, "unmeasured": f"capability ledger: {exc}"}
        cmp = lane_hooks.compare(
            hook,
            CORPUS_REVIEW_CAPABILITY,
            ledger=ledger,
            now=now,  # the report's clock decides which arms are still maturing
            report_source_failures=True,
        )
    except Exception as exc:  # noqa: BLE001 - unread history is unmeasured, never zero arms
        return {"hook": "closer:judge", "unmeasured": f"{type(exc).__name__}: {exc}"[:160]}
    out: dict[str, Any] = {"hook": hook, "reader": "lane_hooks.judge_outcome"}
    if "unmeasured" in cmp:
        out["unmeasured"] = cmp["unmeasured"]
        return out
    out["arms"] = {side: cmp[side] for side in ("invoke", "hold")}
    if records:
        out["first"] = _day(records[0]["ts"])
        out["last"] = _day(records[-1]["ts"])
    return out


def _day(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d")


def format_judge_history(history: Mapping[str, Any]) -> str:
    """One FYI line for the row's closer:judge history."""
    if history.get("unmeasured"):
        return f"history {history.get('hook')} (unbound 2026-12-12): unmeasured ({history['unmeasured']})"
    arms = history.get("arms") or {}
    span = f"{history['first']}..{history['last']}" if history.get("first") else "no arms drawn"
    parts = [
        f"{side} {a['success']}/{a['judged']} judged ({a['assigned']} assigned, "
        f"{a['maturing']} maturing)"
        for side, a in arms.items()
    ]
    return (
        f"history {history.get('hook')} {span} (unbound 2026-12-12; {history.get('reader')}): "
        + ", ".join(parts)
        + "; not counted in the row"
    )


def _corpus_review_population(
    now: int,
    home: Path | None = None,
    trial_file: Path | None = None,
    history: dict[str, Any] | None = None,
) -> dict[str, Any]:
    bound = _research_review_bound()
    demand = _corpus_review_demand(now, home, d4=bound)
    chain = _corpus_trial_chain(now, trial_file=trial_file, research=None if bound else False)
    row: dict[str, Any] = {
        "demand_scope": CORPUS_DEMAND_SCOPE if bound else CORPUS_DEMAND_SCOPE_RETIRED
    }
    row["judge_history"] = _judge_hook_history(now) if history is None else history
    if not bound:
        row["d4_history"] = _d4_review_history(now, trial_file)
    if demand is None:
        row["demand"] = None  # the program's queue unread: unmeasured, never zero
    else:
        members, unknown = demand
        # A corpus the trial ran on is a situation whatever the queue shows (an interactive audit).
        members |= set() if chain is None else chain["situation"]
        total = sum(unknown.values())
        # With unknowns or an unreadable trial record, a zero is not "no situation": it is
        # unmeasured (interactive phase-3 corpora live only in the trial record).
        row["demand"] = None if (total or chain is None) and not members else len(members)
        if total:
            row["demand_unknown"] = total
            row["demand_unknown_label"] = " / ".join(
                f"{n} {label}" if len([v for v in unknown.values() if v]) > 1 else label
                for n, label in (
                    (unknown["unsized"], CORPUS_UNSIZED_LABEL),
                    (unknown["unread"], CORPUS_UNREAD_LABEL),
                )
                if n
            )
    if chain is None:
        row["usable"] = None
        row["situation_chain"] = {
            field: None
            for field in (
                "offered",
                "invocation_count",
                "acted_on",
                *CLASS_FIELDS.values(),
                "outcome_success",
            )
        }
        return row
    acted = len(chain["acted"])
    row["usable"] = len(chain["usable"])
    row["usable_scope"] = (
        "corpora reviewed with every partition and adjudication complete (every trial's record)"
    )
    row["situation_chain"] = {
        "offered": len(chain["offered"]),
        "invocation_count": len(chain["invoked"]),
        "invocation_scope": "qualifying corpora the witness review ran on (every trial's record)",
        "acted_on": acted,
        **{field: 0 for field in CLASS_FIELDS.values()},
        "outcome": len(chain["outcome"]),
        "outcome_success": len(chain["success"]),
        "success_scope": CORPUS_SUCCESS_SCOPE,
    }
    return row


def _d4_review_history(now: int, trial_file: Path | None = None) -> dict[str, Any]:
    """The unbound D4 surface's trial rows over all time, for one FYI line; never counted in the row."""
    chain = _corpus_trial_chain(now, 0, trial_file, research=True)
    if chain is None:
        return {"unmeasured": "trial record unread"}
    return {step: len(chain[step]) for step in ("invoked", "usable", "acted", "outcome", "success")}


def format_d4_history(history: Mapping[str, Any]) -> str:
    """One FYI line for partitioned-review's unbound D4 surface."""
    head = "history research-program:review (unbound 2026-12-19 after PRC-4 FAILED)"
    if history.get("unmeasured"):
        return f"{head}: unmeasured ({history['unmeasured']})"
    return (
        f"{head}: corpora reviewed {history.get('invoked', 0)}, usable {history.get('usable', 0)}, "
        f"with a review-only finding {history.get('acted', 0)}, judged {history.get('outcome', 0)}, "
        f"real {history.get('success', 0)}; not counted in the row"
    )


def corpus_review_acted(
    now: int, since: int | None = None, trial_file: Path | None = None
) -> int | None:
    """partitioned-review's `acted_on` in its corpus situation, for the row and both acted_on indexes
    (the admission gate's), so they cannot disagree. None when the trial record is unread."""
    chain = _corpus_trial_chain(
        now, since, trial_file, research=None if _research_review_bound() else False
    )
    return None if chain is None else len(chain["acted"])


# The Brain's own two rows (2026-12-10). Their situations are written by the DISPATCHER, not by the
# Brain: every run it started (`start` in the capacity ledger, which adapters.LEDGER appends before any
# Brain write) is a run the store must hold, and every run it saw complete is a run whose completion
# lineage must be recorded. Usable: the Brain holds that run (`runs`), or holds at least one accepted
# completion event for it. Distinct run_ids in the window.
FEEDBACK_STORE_CAPABILITY = "feedback-store"
LINEAGE_CAPABILITY = "completion-event-lineage"


def _capacity_ledger_runs(now: int, path: Path | None = None) -> dict[str, set[str]] | None:
    if path is None:
        path = Path(os.environ.get("HANDOFF_DIR", str(Path.home() / ".codex/handoff"))) / (
            "capacity-ledger.ndjson"
        )
    out: dict[str, set[str]] = {"start": set(), "complete": set()}
    torn: set[str] = set()  # line numbers of torn appends mentioning a run
    try:
        with path.open() as stream:
            for number, line in enumerate(stream, 1):
                if '"run_id"' not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    torn.add(
                        str(number)
                    )  # a torn append: disclosed, and alone it is no measured zero
                    continue
                event, run_id, ts = row.get("event"), row.get("run_id"), row.get("ts")
                if event in out and run_id and isinstance(ts, (int, float)):
                    if now - WINDOW_DAYS * 86400 <= ts <= now:
                        out[event].add(str(run_id))
    except OSError:
        return None
    if torn and not (out["start"] or out["complete"]):
        return None
    out["torn"] = torn
    return out


def _store_populations(db: Path, now: int, runs: dict[str, set[str]] | None) -> dict[str, dict]:
    blank = {"demand": None, "usable": None, "invocation_count": None}
    if runs is None:
        return {FEEDBACK_STORE_CAPABILITY: dict(blank), LINEAGE_CAPABILITY: dict(blank)}
    since = now - WINDOW_DAYS * 86400 - 86400  # a run recorded just after a start before the window
    try:
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            stored = {r[0] for r in con.execute("SELECT run_id FROM runs WHERE ts >= ?", (since,))}
            lineage = {
                r[0]
                for r in con.execute(
                    "SELECT DISTINCT run_id FROM completion_events WHERE created_ts >= ? "
                    "AND validation_status = 'accepted'",
                    (since,),
                )
            }
            written = {
                r[0]
                for r in con.execute(
                    "SELECT DISTINCT run_id FROM completion_events WHERE created_ts >= ?", (since,)
                )
            }
    except (sqlite3.Error, OSError, ValueError):
        return {
            FEEDBACK_STORE_CAPABILITY: {
                "demand": len(runs["start"]),
                "usable": None,
                "invocation_count": None,
            },
            LINEAGE_CAPABILITY: {
                "demand": len(runs["complete"]),
                "usable": None,
                "invocation_count": None,
            },
        }
    unknown = len(runs.get("torn") or ())  # torn ledger lines: demand is a lower bound
    return {
        # OWN RECORD (F1, 2026-12-21): invocation is the store's own write, counted per run in the
        # demand population. The ledger's column is a `daily_heartbeat`, one per DAY (feedback-store
        # 85 and completion-event-lineage 76 against ~16,800 runs on 2026-12-21).
        FEEDBACK_STORE_CAPABILITY: {
            "demand_unknown": unknown,
            "demand": len(runs["start"]),
            "invocation_count": len(runs["start"] & stored),
            "invocation_scope": "started runs the store wrote (Brain runs)",
            "usable": len(runs["start"] & stored),
            "usable_scope": "started runs the Brain holds",
        },
        LINEAGE_CAPABILITY: {
            "demand_unknown": unknown,
            "demand": len(runs["complete"]),
            "invocation_count": len(runs["complete"] & written),
            "invocation_scope": "completed runs with a completion event written, any validation",
            "usable": len(runs["complete"] & lineage),
            "usable_scope": "completed runs with an accepted completion event",
        },
    }


# What the Brain's two rows and research-scheduler's launches are ACTED ON by (2026-12-13). All three
# read `acted_on` from edges naming the capability, and nothing names them: they are substrate (the
# store, the lineage) or upstream of the run (the scheduler plans; abcd-experiment's arms run). Their
# consumers act through records other components write, read here from those records:
#   feedback-store: the router ranked the run's agent from the store's learned weights. The run's
#     recorded route decision names the learned bucket and the chosen agent's observations there
#     (`learned_n_obs` > 0, router.route_decision_record). 2,512 runs in the 30 days to 2026-12-13.
#     A pick whose record names no observations is not counted (prior only, or not recorded).
#   completion-event-lineage: a capability's edge was anchored on the run's accepted completion
#     event. The edge writer requires that envelope (feedback._latest_completion_event_id), and
#     outcome propagation follows it (feedback._propagate_outcome_lineage_in_conn), so every
#     capability outcome the learners read passes through this lineage. Counted once per run.
#   research-scheduler: a launched experiment (its `success` heartbeat, ref = exp id) whose implementer
#     runs carry an evaluation the quality learner consumes (feedback.relearn_quality: an
#     evaluations_v2 row for the run's experiment member, learning population). Outcome: the same
#     (the score is the experiment's terminal result for the learner). Success: a scored cell
#     (task_type, agent) the learner held below PRIOR_STRENGTH observations at launch: evidence
#     where the learner was starved, which is the scheduler's situation.
# The first two are graded by `outcome_counts`, the one classifier of acted-on runs: each consumer act
# is presented as an accepted edge onto its run, so role runs stay associations, experiment member
# runs stay set aside, and excluded classes stay excluded exactly as for edge rows.
RESEARCH_SCHEDULER_CAPABILITY = "research-scheduler"
CONSUMER_ACT_SCOPES = {
    FEEDBACK_STORE_CAPABILITY: "runs whose agent the router ranked from the store's learned weights",
    LINEAGE_CAPABILITY: "runs whose accepted completion event anchors a capability edge",
    RESEARCH_SCHEDULER_CAPABILITY: (
        "launched experiments whose arms carry evaluations the quality learner consumes"
    ),
}
CONSUMER_SUCCESS_SCOPES = {
    FEEDBACK_STORE_CAPABILITY: "learned-routed runs merged and judged durable (PASS)",
    LINEAGE_CAPABILITY: "lineage-anchored runs merged and judged durable (PASS)",
    RESEARCH_SCHEDULER_CAPABILITY: (
        "scored experiments with a cell below PRIOR_STRENGTH observations at launch"
    ),
}
_RUN_EDGE_COLUMNS = (
    "r.run_id AS target_run_id, r.role_name AS target_role_name, r.mode AS target_mode, "
    "r.pr_number AS target_pr_number, r.routing_metadata AS target_routing_metadata, "
    "o.adjudicated_verdict, o.verifier_verdict, o.durability, o.merged, o.failure_class"
)


def _as_consumer_edge(cid: str, row: Mapping[str, Any]) -> dict[str, Any]:
    edge = {**dict(row), "capability_id": cid, "accepted": 1, "counterfactual": 0}
    edge["durability"] = str(edge.get("durability") or "").lower() or None
    return edge


def _learned_routed_runs(con: sqlite3.Connection, since: int, now: int) -> list[dict]:
    out = []
    for row in con.execute(
        f"SELECT {_RUN_EDGE_COLUMNS} FROM runs r LEFT JOIN outcomes o ON o.run_id = r.run_id "
        "WHERE r.ts BETWEEN ? AND ? AND r.routing_metadata LIKE '%learned_n_obs%'",
        (since, now),
    ):
        decision = _parse_route_decision(row["target_routing_metadata"]) or {}
        try:
            observed = int(decision.get("learned_n_obs") or 0) > 0
        except (TypeError, ValueError):
            observed = False
        if observed and decision.get("chosen"):
            out.append(_as_consumer_edge(FEEDBACK_STORE_CAPABILITY, row))
    return out


def _lineage_anchored_runs(edges: list[dict] | None) -> list[dict] | None:
    """One accepted, non-counterfactual edge per run whose target event is set, as lineage's act."""
    if edges is None:
        return None
    seen: dict[str, dict] = {}
    for edge in edges:
        if (
            edge.get("accepted") != 1
            or edge.get("counterfactual")
            or not edge.get("target_event_id")
        ):
            continue
        seen.setdefault(str(edge["target_run_id"]), {**edge, "capability_id": LINEAGE_CAPABILITY})
    return list(seen.values())


def _scored_experiments(con: sqlite3.Connection, since: int, now: int) -> dict[str, dict]:
    """{exp_id: {"under_observed": bool}} for experiments whose implementer runs, recorded in the
    window, carry an evaluation the quality learner consumes."""
    learning = ",".join(f"'{a}'" for a in feedback.LEARNING_ASSIGNMENTS)
    rows = con.execute(
        "SELECT r.experiment_id, r.task_type, r.agent, r.ts FROM runs r "
        "JOIN evaluations_v2 e ON e.experiment_id = r.experiment_id "
        "AND e.implementer_member_id = json_extract(r.routing_metadata, '$.experiment_member_id') "
        "WHERE r.experiment_id IS NOT NULL AND r.ts BETWEEN ? AND ? "
        f"AND COALESCE(r.assignment, 'experimental') IN ({learning})",
        (since - 86400, now),
    ).fetchall()
    launched: dict[str, int] = {}
    for exp_id, _, _, ts in rows:
        launched[exp_id] = min(int(ts), launched.get(exp_id, int(ts)))
    out: dict[str, dict] = {}
    for exp_id, task_type, agent, _ in rows:
        version = con.execute(
            "SELECT MAX(version) FROM route_weights WHERE ts <= ?", (launched[exp_id],)
        ).fetchone()[0]
        n_obs = (
            None
            if version is None
            else con.execute(
                "SELECT n_obs FROM route_weights WHERE version = ? AND task_type = ? AND agent = ?",
                (version, task_type, agent),
            ).fetchone()
        )
        # No learned cell for it at launch is the most starved a cell can be.
        starved = n_obs is None or int(n_obs[0] or 0) < feedback.PRIOR_STRENGTH
        entry = out.setdefault(str(exp_id), {"under_observed": False})
        entry["under_observed"] = entry["under_observed"] or starved
    return out


def research_scheduler_chain(
    launches: list[str], scored: Mapping[str, Mapping[str, Any]] | None
) -> dict[str, int | None]:
    """research-scheduler's steps past usable, from its launched exp ids and the scored index."""
    fields = ("acted_on", *CLASS_FIELDS.values(), "outcome_success")
    if scored is None:
        return {field: None for field in fields}
    acted = [exp for exp in dict.fromkeys(launches) if exp in scored]
    return {
        **{field: 0 for field in CLASS_FIELDS.values()},
        "acted_on": len(acted),
        "outcome": len(acted),
        "outcome_success": sum(bool(scored[exp]["under_observed"]) for exp in acted),
    }


def consumer_act_counts(
    cid: str, inputs: Mapping[str, Any], cap: Mapping[str, Any], now: int
) -> dict[str, int | None]:
    """acted_on and the outcome split for the three rows above; None fields when unread. ONE
    computation for the printed row and `acted_on_index`, so the gate and the row agree."""
    if cid == RESEARCH_SCHEDULER_CAPABILITY:
        return research_scheduler_chain(
            _research_launches(cap, now), inputs.get("scored_experiments")
        )
    acts = (
        inputs.get("learned_routed_runs")
        if cid == FEEDBACK_STORE_CAPABILITY
        else _lineage_anchored_runs(inputs.get("edges"))
    )
    return outcome_counts(cid, acts)


def _research_launches(cap: Mapping[str, Any], now: int) -> list[str]:
    return [
        str(e.get("ref"))
        for e in cap.get("event_history", [])
        if e.get("type") == "success"
        and e.get("ref")
        and now - WINDOW_DAYS * 86400 <= int(e.get("timestamp") or 0) <= now
        and not _fixture(e)
        and not e.get("metadata", {}).get("experiment_id")
        and not str(e.get("ref")).startswith("advice:")
    ]


# The two capability observers (2026-12-10). Since 2026-12-22 demand, invocation and usable are the
# findings their runs reported (`_observer_situation`). This table reads the CONTEXT beside them: the
# rows their latest artifact, written inside the window, judged, each artifact's own live `total` (a
# finding list is no denominator: a row whose own record shows a run leaves `never_fired`, and it was
# judged all the same). An artifact older than the window
# judged nothing in it (0); an unreadable one is unmeasured.
OBSERVER_ARTIFACTS = {
    "capability-activation-audit": (
        "capability-activation.json",
        lambda a: int(a["total"]),
        "live rows the latest activation audit judged",
    ),
    "capability-firing-monitor": (
        "capability-firing-monitor.json",
        lambda a: int(a["total"]),
        "live rows the latest firing review judged",
    ),
}


def _observer_usable(now: int, state_dir: Path | None = None) -> dict[str, dict]:
    out: dict[str, dict] = {}
    ran: dict[str, int] = {}  # stamp of a readable artifact in the window, however few rows
    for cid, (name, judged, scope) in OBSERVER_ARTIFACTS.items():
        try:
            artifact = json.loads(((state_dir or _state_dir()) / name).read_text())
            if str(artifact.get("ledger_measurement") or "").startswith("unmeasured"):
                raise ValueError("the observer could not read its ledger")
            stamp = int(artifact["generated_at"])
            in_window = now - WINDOW_DAYS * 86400 <= stamp <= now
            usable = judged(artifact) if in_window else 0
            if in_window:
                ran[cid] = stamp
        except (OSError, ValueError, KeyError, TypeError):
            usable = None
        out[cid] = {"usable": usable, "usable_scope": scope}
    # Past usable (2026-12-13): each finding an observer names becomes one agent issue
    # (`instrument_findings.reconcile`, run after the observer step). Acted on: a merged PR referencing
    # that issue; outcome and success: the observer stopped reporting the finding after that merge.
    # No record yet (nothing reconciled on this machine) leaves the generic counts standing.
    import instrument_findings  # noqa: PLC0415 - the record's owner reads its own record

    path = instrument_findings.record_path(state_dir)
    if path.exists():
        record = instrument_findings.load_record(state_dir)
        for cid in OBSERVER_ARTIFACTS:
            counts = instrument_findings.chain(record, cid, now)
            out[cid]["situation_chain"] = _observer_chain(counts)
            if counts is None or cid not in ran:
                continue
            run = ((record or {}).get("runs") or {}).get(cid) or {}
            if int(run.get("artifact_ts") or 0) < ran[cid]:
                # The record has not reconciled the current artifact yet, so its finding count may
                # be a stale zero beside a run that reported findings: unmeasured, never no_situation.
                out[cid].update(
                    demand=None,
                    demand_scope=f"{instrument_findings.RECORD_NAME} has not reconciled the current run",
                    invocation_count=None,
                    usable=None,
                    usable_reason="findings of the current run not yet reconciled",
                )
                continue
            out[cid].update(_observer_situation(counts["findings"], out[cid]["usable"]))
    return out


def _observer_situation(findings: int, judged: int) -> dict[str, Any]:
    """An observer that READ its rows (owner decision 2026-12-22): its situation is a row with something
    wrong, and its findings are the ones it saw. The row used to count every row it judged as a usable
    result, so a clean audit read `not_acted_on` with nothing to act on. Zero findings is now
    `no_situation`. An observer that did not run keeps the old reading (demand every live row, usable 0
    or unread), so a stopped observer never looks like a clean one."""
    note = f"findings its runs reported in the window; {judged} live rows judged, defects it missed unknown"
    return {
        "demand": findings,
        "demand_scope": note,
        "invocation_count": findings,
        "invocation_scope": "each finding is one the observer reported",
        "usable": findings,
        "usable_scope": note,
    }


def _observer_chain(counts: dict[str, int] | None) -> dict[str, Any]:
    if counts is None:
        return {
            "acted_on": None,
            **{field: None for field in CLASS_FIELDS.values()},
            "outcome_success": None,
        }
    chain: dict[str, Any] = {field: 0 for field in CLASS_FIELDS.values()}
    chain.update(
        acted_on=counts["acted_on"],
        outcome=counts["outcome"],
        outcome_open=counts["outcome_open"],
        outcome_success=counts["outcome_success"],
        success_scope=(
            "findings the observer stopped reporting after a merged PR referencing their agent "
            f"issue; {counts['findings']} findings in the window, acted on = such a merged PR, "
            f"{counts['cleared_unattributed']} cleared with no referencing PR"
        ),
    )
    return chain


# Second pass (2026-12-10): artifact-backed usable results and computed situations.
# switch-review: a declared held switch (`capability_recurrence_check.SWITCH_ON_CRITERIA`, the switches
# whose deferred decisions must not be forgotten). Usable: the in-window weekly review raised it.
# feature-reflection-cli: a reusable structure (module docstring + `_selftest`) the feature registry
# lacks, plus those the registry gained in the window (`first_seen`); counted from the tree and the
# registry by the scan's pure helper, so no scan is credited. Usable: the registry records written in
# the window.
# evidence-acquisition: usable is the in-window plan's assignments (demand is computed in `report`
# from `capabilities.unblock`, which needs the ledger).
# local-model-profile-trial: its situation is a change of an agent's main model, read on live work
# (`model_change_review`, owner decision 2026-12-23); usable is a verdict, acted on a decision citing it.
SWITCH_REVIEW_CAPABILITY = "switch-review"
FEATURE_SCAN_CAPABILITY = "feature-scan"
FEATURE_REFLECTION_CAPABILITY = "feature-reflection-cli"
EVIDENCE_ACQUISITION_CAPABILITY = "evidence-acquisition"
PROFILE_TRIAL_CAPABILITY = "local-model-profile-trial"
ADMISSION_CAPABILITY = "capability-admission-gate"


def _artifact(state_dir: Path, name: str) -> dict:
    data = json.loads((state_dir / name).read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{name} is not an object")
    return data


def review_positions(review: Mapping[str, Any]) -> dict[str, str]:
    """Each switch a weekly review raised, by position: "held" (in `held_off`, OFF) or "idle" (in
    `on_but_idle`, ON with nothing done). A switch in neither is "clear" (ON and doing something, or
    OFF with its capability retired): the review no longer raises it."""
    out: dict[str, str] = {}
    for key, position in (("held_off", "held"), ("on_but_idle", "idle")):
        for row in review.get(key) or []:
            if isinstance(row, dict) and row.get("flag"):
                out[str(row["flag"])] = position
    return out


# switch-review's chain past usable (2026-12-11). The review raises each decision-ready switch as a
# non-blocking owner question (`feedback.owner_questions`, target `switch:<FLAG>`, options
# on/off/investigate, auto-expiring). Read from records other components write: the owner's answer
# (`answer_owner_question`) and the switch's position in a LATER review, which reads the tick's own
# environment. Counted per declared switch with a question in the window:
#   acted_on: a question answered, or the switch's position in the latest review differs from the
#     position it was raised from (`switch_review.question_position`): someone changed the tick.
#     An `expired_default` is NOT acted on: the default is what happens when nobody decides, so
#     counting it would credit every unread question at expiry (a ratified non-decision).
#   outcome: acted on, with a review after the decision to read it (else outcome_open).
#   success: the decision carried out in that review: the switch left held/idle ("clear"), its
#     position moved, or it matches the answer (on: idle; off: held). "investigate" is carried out
#     only by the switch leaving held/idle.
SWITCH_ANSWER_POSITION = {"on": "idle", "off": "held"}
SWITCH_SUCCESS_SCOPE = (
    "raised switches whose decision the next review shows carried out (matches the answer, "
    "moved, or no longer held/idle)"
)


def _chain_fields(value: int | None) -> dict[str, int | None]:
    return {
        field: value
        for field in ("invocation_count", "acted_on", *CLASS_FIELDS.values(), "outcome_success")
    }


def _switch_review_chain(row: dict, questions: list[dict] | None, now: int) -> None:
    if "positions" not in row:
        return  # no review population supplied: the generic counts stand
    positions = row.pop("positions")
    review_ts = row.pop("review_ts", None)
    if positions is None:
        row["situation_chain"] = _chain_fields(None)
        return
    import capability_recurrence_check

    declared = set(capability_recurrence_check.SWITCH_ON_CRITERIA)
    fresh = _in_window(review_ts, now)
    chain: dict[str, Any] = _chain_fields(None)
    # The review examines every declared switch each time it runs.
    chain["invocation_count"] = len(declared) if fresh else 0
    chain["success_scope"] = SWITCH_SUCCESS_SCOPE
    raised = set(positions) & declared if fresh else set()
    if questions is None:
        row["usable"] = len(raised)
        row["situation_chain"] = chain
        return
    import switch_review

    asked: dict[str, list[dict]] = {}
    for q in questions:
        flag = str(q.get("target") or "").removeprefix("switch:")
        if flag in declared and _in_window(q.get("ts"), now):
            asked.setdefault(flag, []).append(q)
    row["usable"] = len(raised | set(asked))
    row["usable_scope"] = (
        "declared switches the in-window review raised or asked the owner about in the window"
    )
    later = isinstance(review_ts, (int, float))
    verdicts: list[bool | None] = []  # per acted switch: success, or None while open
    for flag, rows in asked.items():
        now_pos = positions.get(flag, "clear")
        verdict: tuple[bool, bool | None] | None = None  # (acted, success-or-None)
        for q in sorted(rows, key=lambda r: int(r.get("ts") or 0)):
            ts = int(q.get("ts") or 0)
            raised_pos = switch_review.question_position(str(q.get("question") or ""), flag)
            moved = later and review_ts > ts and raised_pos is not None and now_pos != raised_pos
            answered = q.get("status") == "answered"
            if not (answered or moved):
                continue
            decided = int(q.get("answered_ts") or ts) if answered else ts
            if not (moved or (later and review_ts > decided)):
                verdict = (True, None)  # acted, no review since: open
                continue
            words = re.findall(r"[a-z]+", str(q.get("answer") or "").lower())
            wanted = SWITCH_ANSWER_POSITION.get(words[0]) if words and answered else None
            verdict = (True, now_pos == "clear" or moved or wanted == now_pos)
        if verdict is not None:
            verdicts.append(verdict[1])
    chain.update({field: 0 for field in CLASS_FIELDS.values()})
    chain["acted_on"] = len(verdicts)
    chain["outcome"] = sum(v is not None for v in verdicts)
    chain["outcome_open"] = sum(v is None for v in verdicts)
    chain["outcome_success"] = sum(v is True for v in verdicts)
    row["situation_chain"] = chain


# feature-scan (owner decision 2026-12-23): its situation is a new module under src/, checked on the pull
# request that adds it (`.github/workflows/new-module-check.yml`, `feature_scan.check_new_modules`). The
# chain is read from GitHub, counted from the commit that put the check on main:
#   demand: modules proposed since then: those now on main and not there before, plus those a merged PR
#     dropped after the check flagged them. invocation / usable: the ones the check flagged with its list,
#     or that carry a `Nearest:` line.
#   acted_on: CHANGED COURSE. The check flagged the module and the merged PR either dropped it and edited a
#     listed match, or ships it importing a listed match it did not import when flagged. A line added to
#     pass the check is not a change of course.
# Retire it if none of the first NEW_MODULE_BAR modules changed course. Any failed read is None.
NEW_MODULE_REPO = "stranske/Orchestrator"
NEW_MODULE_WORKFLOW = "new-module-check.yml"
NEW_MODULE_BAR = 15
_RAW = "Accept: application/vnd.github.raw+json"


class _Unread(Exception):
    """A GitHub read this chain needs failed."""


def new_module_chain(gh_fn: Callable) -> dict[str, Any] | None:
    try:
        return _new_module_chain(gh_fn)
    except (_Unread, KeyError, TypeError, ValueError, SyntaxError):
        return None


def _new_module_chain(gh_fn: Callable) -> dict[str, Any]:
    import feature_scan

    def raw(path: str, *extra: str) -> str:
        ok, text, _err = gh_fn(["api", *extra, f"repos/{NEW_MODULE_REPO}/{path}"])
        if not ok:
            raise _Unread(path)
        return text

    def pages(path: str, key: str | None = None) -> list[dict]:
        out: list[dict] = []
        page = 1
        while True:
            sep = "&" if "?" in path else "?"
            data = json.loads(raw(f"{path}{sep}per_page=100&page={page}"))
            rows = data[key] if key else data
            out += rows
            if len(rows) < 100:
                return out
            page += 1

    def modules_at(ref: str) -> set[str]:
        rows = json.loads(raw(f"contents/src?ref={ref}"))
        return {
            r["name"] for r in rows if r["type"] == "file" and feature_scan._is_module(r["name"])
        }

    out: dict[str, Any] = {"live": None, "proposed": 0, "checked": 0, "changed": 0, "open": 0}
    commits = pages(f"commits?path=.github/workflows/{NEW_MODULE_WORKFLOW}")
    if not commits:
        return out  # the check is not on main yet
    live = commits[-1]
    out["live"] = _iso_s(live["commit"]["committer"]["date"])
    shipped = modules_at("main") - modules_at(live["sha"])
    flags: dict[tuple[int, str], dict] = {}  # (PR, module) -> the first failure's record
    merged: dict[int, bool] = {}
    runs = pages(f"actions/workflows/{NEW_MODULE_WORKFLOW}/runs?status=failure", "workflow_runs")
    for run in sorted(runs, key=lambda r: r["created_at"]):
        if (_iso_s(run["created_at"]) or 0) < (out["live"] or 0):
            continue
        prs = json.loads(raw(f"commits/{run['head_sha']}/pulls"))
        checks = pages(f"check-suites/{run['check_suite_id']}/check-runs", "check_runs")
        for note in [n for c in checks for n in pages(f"check-runs/{c['id']}/annotations")]:
            record = feature_scan.parse_flag(str(note.get("message") or ""))
            if record is None or note.get("title") != feature_scan.FLAG_TITLE:
                continue
            for pr in prs:
                merged[pr["number"]] = bool(pr["merged_at"])
                flags.setdefault(
                    (pr["number"], Path(note["path"]).name), record | {"state": pr["state"]}
                )
    sources = {name: raw(f"contents/src/{name}?ref=main", "-H", _RAW) for name in shipped}
    changed, folded = set(), set()
    for (number, module), record in flags.items():
        if module in shipped:
            now_uses = feature_scan.imports_of(sources[module]) & record["closest"]
            if now_uses - record["used"]:
                changed.add(module)
        elif merged[number]:
            edited = {Path(f["filename"]).name for f in pages(f"pulls/{number}/files")}
            if module not in edited:
                folded.add(module)
                if edited & record["closest"]:
                    changed.add(module)
        elif record["state"] == "open":
            out["open"] += 1
    flagged = {module for _, module in flags}
    said = {n for n, text in sources.items() if feature_scan._NEAREST_LINE.search(text)}
    out["proposed"] = len(shipped | folded)
    out["checked"] = len((shipped & (flagged | said)) | folded)
    out["changed"] = len(changed)
    return out


def _new_module_situations(inputs: dict[str, Any]) -> int | None:
    chain = inputs.get("new_modules")
    return None if chain is None else chain["proposed"]


def _registration_preflight(ledger: Mapping[str, Any], now: int) -> dict[str, int]:
    """In-window registered rows by whether their preflight ran, read from the registration event's
    `preflight_runs` (capabilities._seed_declared_rows, 2026-12-20). `unrecorded` is a row
    registered before the event carried the field (the five of 2026-11-09..28): history, neither a
    run nor a skipped preflight. `unknown` is a record that could not be read at registration."""
    out = {"registered": 0, "ran": 0, "not_run": 0, "unknown": 0, "unrecorded": 0}
    for cap in ledger.values():
        events = [
            e
            for e in (cap or {}).get("event_history", [])
            if e.get("type") in ("declaration_registered", "gate_registered")
            and _in_window(e.get("timestamp"), now)
            and not _fixture(e)
        ]
        if not events:
            continue
        out["registered"] += 1
        event = events[0]
        if "preflight_runs" not in event:
            out["unrecorded"] += 1
        elif event["preflight_runs"] is None:
            out["unknown"] += 1
        elif int(event["preflight_runs"]) > 0:
            out["ran"] += 1
        else:
            out["not_run"] += 1
    return out


def _registration_gap(ledger: Mapping[str, Any], now: int) -> dict[str, Any]:
    """The registration half of the dedup rule (CLAUDE.md §0): did each new row's preflight run?"""
    gap = _registration_preflight(ledger, now)
    if not gap["registered"]:
        return {}
    return {
        "registration_preflight": gap,
        "scope_note": (
            f"{gap['registered']} rows registered in the window: preflight ran for {gap['ran']}, "
            f"did not run for {gap['not_run']}, unknown {gap['unknown']}, registered before the "
            f"registration event recorded it {gap['unrecorded']}"
        ),
    }


def _feature_scan_counts(chain: Mapping[str, Any] | None) -> dict[str, Any]:
    fields = ("invocation_count", "usable", "acted_on", "outcome", "outcome_success")
    if chain is None:
        return dict.fromkeys((*fields, *CLASS_FIELDS.values()))
    changed = chain["changed"]
    out = dict.fromkeys(CLASS_FIELDS.values(), 0) | dict(
        zip(fields, (chain["checked"], chain["checked"], changed, changed, changed))
    )
    live = chain["live"]
    since = (
        "not on main yet" if live is None else time.strftime("since %Y-%m-%d", time.gmtime(live))
    )
    out["success_scope"] = (
        f"new modules that changed course after the check: {changed} of {chain['proposed']} {since} "
        f"(retire if 0 of the first {NEW_MODULE_BAR}); {chain['open']} flagged on open pull requests"
    )
    return out


def _artifact_populations(
    now: int,
    state_dir: Path | None = None,
    *,
    feature_root: Path | None = None,
    feature_registry: Path | None = None,
) -> dict[str, dict]:
    state = state_dir or _state_dir()
    out: dict[str, dict] = {}

    import capability_recurrence_check

    declared = set(capability_recurrence_check.SWITCH_ON_CRITERIA)
    switch: dict[str, Any] = {
        "demand": len(declared),
        "usable_scope": "declared switches the in-window review raised for a decision",
    }
    try:
        review = _artifact(state, "switch-review.json")
        positions = review_positions(review)
        switch["usable"] = (
            len(set(positions) & declared) if _in_window(review["generated_at"], now) else 0
        )
        switch["positions"] = positions
        switch["review_ts"] = int(review["generated_at"])
    except (OSError, ValueError, KeyError, TypeError):
        switch["usable"] = None
        switch["positions"] = None  # unread: the rest of the chain is unmeasured, never zero
    out[SWITCH_REVIEW_CAPABILITY] = switch

    try:
        import feature_scan
        import features

        registry = features.load(feature_registry) if feature_registry else features.load()
        unlogged, _, _ = feature_scan.unlogged_structures(
            feature_root or feature_scan.HERE, registry
        )
        fresh = [v or {} for v in registry.values() if _in_window((v or {}).get("first_seen"), now)]
        demand: int | None = len(unlogged) + len(fresh)
        # Reflection's own path is scan -> apply_scan -> record_use(..., "feature_scan"); a record
        # some other caller wrote (the 2026-11-06 bulk registry write) is not its result.
        reflected: int | None = sum("feature_scan" in (v.get("uses") or []) for v in fresh)
    except Exception:  # noqa: BLE001 - an unread tree or registry leaves the population unknown
        demand = reflected = None
    out[FEATURE_REFLECTION_CAPABILITY] = {
        "demand": demand,
        "usable": reflected,
        "usable_scope": "structures the scan recorded in the registry (apply_scan) in the window",
    }

    try:
        plan = _artifact(state, "evidence-acquisition-plan.json")
        # An assignment with no items is the plan saying "no matching work" (state
        # `no_matching_work`): nothing reached a consumer, so it is not usable output.
        assigned = sum(
            1 for row in plan.get("assignments") or [] if isinstance(row, dict) and row.get("items")
        )
        ea_usable: int | None = assigned if _in_window(plan["generated_at"], now) else 0
    except (OSError, ValueError, KeyError, TypeError):
        ea_usable = None
    out[EVIDENCE_ACQUISITION_CAPABILITY] = {
        "usable": ea_usable,
        "usable_scope": "matching work the in-window plan assigned to a feedable capability",
    }

    import model_change_review  # noqa: PLC0415 - the comparison's owner reads its own record

    trial: dict[str, Any] = {
        "demand_scope": "changes of an agent's main model, read from its runs",
        "invocation_scope": "changes the weekly comparison has finished reading",
        "usable_scope": "changes with a verdict (clear drop or not)",
    }
    try:
        rep = _artifact(state, model_change_review.ARTIFACT)
        rows = [r for r in rep["changes"] if _in_window(r["since"], now)]
        read = [r for r in rows if r["state"] in model_change_review.DECIDED]
        used = sum(model_change_review.cited(r, rep["citations"]) for r in read)
        chain: dict[str, Any] = {field: 0 for field in CLASS_FIELDS.values()}
        chain.update(acted_on=used, outcome=used, outcome_success=used)
        chain["success_scope"] = "a recorded model decision that cites the comparison"
        trial.update(
            demand=len(rows),
            invocation_count=sum(r["state"] != "waiting" for r in rows),
            usable=len(read),
            situation_chain=chain,
        )
    except (OSError, ValueError, KeyError, TypeError):
        trial.update(
            demand=None, invocation_count=None, usable=None, situation_chain=_chain_fields(None)
        )
    out[PROFILE_TRIAL_CAPABILITY] = trial

    # capability-admission-gate: usable is the rows the in-window weekly review's admission section
    # judged (switch_review runs `capability_admission.report` on the live ledger, FYI only); demand
    # (rows registered in the window) is computed in `report` from the ledger's events.
    try:
        section = _artifact(state, "switch-review.json").get("capability_admission") or {}
        judged = section.get("judged")
        if not isinstance(judged, list):
            admission: dict[str, Any] = {"judged": None}
        elif _in_window(section.get("generated_at"), now):
            admission = {
                "judged": [str(cid) for cid in judged],
                # Lists from the same review, or None where an older artifact lacks them.
                **{
                    key: (
                        [str(cid) for cid in section[key]]
                        if isinstance(section.get(key), list)
                        else None
                    )
                    for key in ("enforced", "enforced_failing")
                },
                "catches": section.get("catches"),
            }
        else:
            admission = {"judged": [], "enforced": [], "enforced_failing": []}
    except (OSError, ValueError, TypeError):
        admission = {"judged": None}
    out[ADMISSION_CAPABILITY] = admission
    return out


# WHY A ROW STAYS UNMEASURED (2026-12-10). A row the monitor cannot grade names what it would need,
# so `unmeasured` is a stated gap with its remedy, never a silent one (CLAUDE.md §6: a field you cannot
# fill says "unknown — would need X"). Declared here, in the reviewed tree, not typed into the live
# ledger's machine-local `notes` (a declaration overlay of `notes` would also overwrite each row's
# dedup history). Printed only while the row is unmeasured; a row that becomes measurable stops
# printing it, so a stale entry is harmless and is removed with the fix that measures the row.
UNMEASURED_REASONS: dict[str, str] = {
    "capability-admission-gate": "usable is the weekly switch review's admission section, acted_on "
    "the catches that review keeps (from 2026-12-25); unmeasured until a review has run on that code",
    # cross-repo-coordination and epic-decomposition left this table on 2026-12-13: their rows are
    # read from the lane hooks' arm records (`_lane_arm_populations`).
    "strategy-experiments": "demand is the experiment producer's implement launches, read from "
    + EXPERIMENTS_ABSENT,
    "synthesis-promotion": "demand is the evaluated experiments, read from " + EXPERIMENTS_ABSENT,
    "local-model-profile-trial": "the weekly main-model comparison (model-change-review.json) has not "
    "been written yet, or cannot be read",
    "range-lane-rollout": "demand is opener-core's range-typed records plus the trial's range-arm "
    "members, launches the trial's launch record plus range-lane-rollout runs (from 2026-12-13); "
    "unmeasured only when opener-core's targets or the Brain cannot be read",
    "runtime-ac-checks": "demand and usable are read from the Brain's runtime-AC gate events and the "
    "spec files they name (from 2026-12-12); unmeasured only when the Brain cannot be read",
    "repo-playbook": "usable is recorded per dispatch from 2026-12-10 "
    "(runs.routing_metadata.repo_playbook); unmeasured until the first such run",
}


# Issue-shaped situations: a fleet issue filed in the window that the capability's OWN lane preparer
# applies to, counted from `inputs["fleet_issues"]` (the GitHub population, title, body and labels)
# whether or not the capability ever ran on it. One predicate, two callers: the opener:start preparer
# that draws the arm and this demand count, so the measured population and the acted-on one cannot
# drift apart (latched-gate question 3).
# Until 2026-12-13 this counted only issues whose LABELS `backlog.classify` maps to the task type,
# while both preparers read the issue's text. epic-decomposition read `demand 0; first_break
# no_situation` with 4 epic-sized issues in the window (12 or more tasks; none carries an epic label)
# and an invoke arm on one of them (Workflows#5777). cross-repo-coordination's label rule counted
# consumer-sync issues (17 on 2026-12-13); its preparer applies to 105, by the dependency wording.
# runtime-ac-checks left this table on 2026-12-12: its situation is the PR population
# (`_runtime_ac_population`), not the `runtime-ac` label.
ISSUE_PREPARER_SITUATIONS = {
    "cross-repo-coordination": "dependent_repos",
    "epic-decomposition": "is_epic_sized",
}


def issue_context(issue: Mapping[str, Any]) -> dict[str, Any]:
    """A fleet issue in the shape the lane preparers read (opener:start's context)."""
    return {
        "title": issue.get("title") or "",
        "issue_body": issue.get("body") or "",
        "labels": [
            str(node.get("name") or "") for node in (issue.get("labels") or {}).get("nodes") or []
        ],
        "target": f"{issue.get('repository') or ''}#{issue.get('number') or ''}",
    }


# WHEN EACH PREPARER'S SURFACE WENT LIVE (2026-12-20). The preparer runs at the opener's START, so an
# issue it applies to is offerable only if it was still open when the hook existed: one CLOSED before
# then was never started under it, and counting it as demand reads as a trigger that missed it.
# epic-decomposition read `demand 24; invocation 1` on 2026-12-19, and the row was taken as "the
# trigger misses most epic-sized issues". It did not: 23 of the 24 closed before the hook went live
# (16 were filed before opener-core existed, 17 were coverage-autopilot rounds), and of the 186
# opener starts from 2026-12-06 to 12-20 exactly one was epic-sized (Workflows#5777), which drew an
# arm. A 90-day demand window against a 14-day-old surface is the population mismatch
# `_codemod_campaigns` fixed for codemod-campaign (latched-gate question 3: the measured population
# must be the one the drain can reach). Both hooks were bound at opener:start by #1588, merged
# 2026-12-06T18:50Z. The issues closed before it print beside the row, never as demand.
ISSUE_PREPARER_SURFACE_LIVE = {
    "cross-repo-coordination": 1796583006,  # 2026-12-06T18:50Z, #1588
    "epic-decomposition": 1796583006,  # 2026-12-06T18:50Z, #1588
}


# ISSUES THE OPENER NEVER STARTS (2026-12-23). A paused issue is parked and an `automated` one is a
# machine's own record (the consumer-drift report, the sync campaign queue), so no agent is started
# on either and the preparer cannot brief one. They match its text rule because they list repositories.
# They print beside the row, never as demand. An issue that WAS started and parked later stays demand:
# it drew an arm (`armed_targets`) or carries an `agent:*` label. The preparer's own rule, and the trial's population, are
# unchanged.
NEVER_STARTED_LABELS = frozenset({"agents:paused", "automated"})


def _never_started(issue: Mapping[str, Any], armed: Sequence[str] | None) -> bool:
    """`armed`: targets the preparer's hook drew an arm for; None (unread) never excludes an issue."""
    context = issue_context(issue)
    return (
        armed is not None
        and context["target"] not in armed
        and not NEVER_STARTED_LABELS.isdisjoint(context["labels"])
        and not any(label.startswith("agent:") for label in context["labels"])
    )


def _closed_ts(issue: Mapping[str, Any]) -> int | None:
    """When the issue closed, or None when it is open or its close time is not in the record."""
    raw = issue.get("closedAt")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return int(datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def _issue_preparer_split(cid: str, inputs: dict[str, Any]) -> tuple[int, int, int] | None:
    """(issues the preparer applies to that were open when its surface went live, those closed
    before it, those since that the opener never starts) among the fleet issues filed in the window
    or open older issues armed in the window; None when the population is unread. An issue whose
    close time is not in the record counts as demand: unknown is never "not offerable".
    """
    issues = inputs.get("fleet_issues")
    if issues is None:
        return None
    import lane_hooks  # noqa: PLC0415 - lane_hooks imports this module lazily too

    applies = getattr(lane_hooks, ISSUE_PREPARER_SITUATIONS[cid])
    live = ISSUE_PREPARER_SURFACE_LIVE.get(cid, 0)
    armed = ((inputs.get("populations") or {}).get(cid) or {}).get("armed_targets")
    armed_targets = frozenset(armed) if armed is not None else frozenset()
    offerable = before = held = 0
    for issue in issues:
        context = issue_context(issue)
        if (
            not issue.get("in_window", True) and context["target"] not in armed_targets
        ) or not applies(context):
            continue
        closed = _closed_ts(issue)
        if closed is not None and closed < live:
            before += 1
        elif _never_started(issue, armed):
            held += 1
        else:
            offerable += 1
    return offerable, before, held


def _issue_preparer_situations(cid: str) -> Callable[[dict[str, Any]], int | None]:
    def count(inputs: dict[str, Any]) -> int | None:
        split = _issue_preparer_split(cid, inputs)
        return None if split is None else split[0]

    return count


# Merged-PR situations (2026-12-10), read from fleet_shapes' per-PR facts cache
# (`<state>/fleet-shapes-facts.json`: paths, line counts, merged_ts for every fleet PR it fetched),
# which fleet_shapes writes whether or not either capability ran.
# adversarial-review: a merge the PURE shape rule calls high-stakes
# (`adversarial.high_stakes_from_shape`, heartbeat-free; the live trigger at merge since 2026-12-06).
# frontend-verifier: a merge that changed a served UI file outside tests.
ADVERSARIAL_CAPABILITY = "adversarial-review"
# The shape rule became the live trigger at merge on 2026-12-06 (`adversarial.high_stakes_from_shape`).
# A high-stakes merge before it could not get a panel from the trigger; it prints beside demand
# (owner decision F2, 2026-12-21: demand since the surface went live). 1,392 of 1,542 on 2026-12-21.
ADVERSARIAL_TRIGGER_LIVE = 1796515200  # 2026-12-06T00:00:00Z
FRONTEND_CAPABILITY = "frontend-verifier"
FRONTEND_SUFFIXES = (".tsx", ".jsx", ".vue", ".svelte", ".html", ".htm", ".css", ".scss", ".less")


def adversarial_live_merges(facts: Mapping[str, Any], now: int) -> dict[str, dict[str, Any]]:
    """The in-window high-stakes merges a panel is owed. The monitor counts these as demand and
    `adversarial_sweep` starts panels from them: one function, so the backlog cannot drift from what
    drains it."""
    import adversarial

    return {
        ref: fact
        for ref, fact in facts.items()
        if isinstance(fact, dict)
        and isinstance(fact.get("merged_ts"), (int, float))
        and max(ADVERSARIAL_TRIGGER_LIVE, now - WINDOW_DAYS * 86400) <= fact["merged_ts"] <= now
        and adversarial.high_stakes_from_shape(fact) is not None
    }


def _merged_pr_populations(now: int, path: Path | None = None) -> dict[str, dict]:
    try:
        facts = json.loads((path or _state_dir() / "fleet-shapes-facts.json").read_text())["facts"]
        unknown = sum(
            isinstance(f, dict)
            and bool(f.get("unavailable"))
            and now - WINDOW_DAYS * 86400 <= (f.get("attempted_ts") or now) <= now
            for f in facts.values()
        )
        merged = [
            f
            for f in facts.values()
            if isinstance(f, dict)
            and isinstance(f.get("merged_ts"), (int, float))
            and now - WINDOW_DAYS * 86400 <= f["merged_ts"] <= now
        ]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {ADVERSARIAL_CAPABILITY: {"demand": None}, FRONTEND_CAPABILITY: {"demand": None}}
    import adversarial
    import fleet_shapes

    def ui(fact: dict) -> bool:
        return any(
            str(p).lower().endswith(FRONTEND_SUFFIXES) and fleet_shapes.path_class(str(p)) == "code"
            for p in fact.get("paths") or []
        )

    high = [f for f in merged if adversarial.high_stakes_from_shape(f) is not None]
    live = adversarial_live_merges(facts, now)
    counts = {
        ADVERSARIAL_CAPABILITY: len(live),
        FRONTEND_CAPABILITY: sum(ui(f) for f in merged),
    }
    # A PR fleet_shapes could not fetch is unknown, not "no situation": with unknowns, a zero is
    # unmeasured and a positive count is a lower bound (disclosed as `demand_unknown`).
    out = {
        cid: {"demand": None if unknown and not n else n, "demand_unknown": unknown}
        for cid, n in counts.items()
    }
    if len(high) > len(live):
        out[ADVERSARIAL_CAPABILITY].update(
            demand_before_surface=len(high) - len(live),
            demand_before_surface_basis="merged",
            surface_live=time.strftime("%Y-%m-%d", time.gmtime(ADVERSARIAL_TRIGGER_LIVE)),
        )
    return out


# Callables can be replaced/extended without changing reporting or adding telemetry.
SITUATION_QUERIES: dict[str, Callable[[dict[str, Any]], int | None]] = {
    "closer-core": _closer_core_situations,
    "local-loop": _local_loop_situations,
    "opener-core": _opener_core_situations,
    "sync-core": _sync_core_situations,
    COVERAGE_AUTOPILOT_CAPABILITY: _coverage_autopilot_situations,
    COMPARATIVE_TILT_CAPABILITY: _comparative_tilt_situations,
    REVIEW_OUTCOMES_CAPABILITY: _review_outcomes_situations,
    "role-triage": _open_issues,
    "role-adjudicator": _disputes,
    feedback.RELAY_PACING_CAPABILITY: _capacity_policy_situations,
    STRATEGY_CAPABILITY: _strategy_situations,
    DOCS_DRIFT_CAPABILITY: _docs_drift_situations,
    FEATURE_SCAN_CAPABILITY: _new_module_situations,
    CODEMOD_CAMPAIGN_CAPABILITY: _codemod_campaign_situations,
    THOMPSON_CAPABILITY: _thompson_situations,
    **{cid: _issue_preparer_situations(cid) for cid in ISSUE_PREPARER_SITUATIONS},
}


def situation_count(cap_id: str, inputs: dict[str, Any]) -> int | None:
    if cap_id in SITUATION_QUERIES:
        return SITUATION_QUERIES[cap_id](inputs)
    populations = inputs.get("populations") or {}
    if cap_id in populations:
        return populations[cap_id].get("demand")
    # Lane probes and rail inputs must carry an independent measured denominator.
    # Advisor offers and cadence invocations cannot substitute for that population.
    probes = inputs.get("precondition_probes", {}).get(cap_id)
    if probes is not None:
        measured = [
            p["precondition_met"] for p in probes if isinstance(p.get("precondition_met"), bool)
        ]
        # A supplied empty population is measured zero. Any unknown member
        # makes the population incomplete, even alongside measured results.
        if len(measured) != len(probes):
            return None
        return sum(measured)
    return inputs.get("cadence_inputs", {}).get(cap_id)


def _ledger_populations(ledger: dict, inputs: Mapping[str, Any], now: int) -> dict[str, dict]:
    """Populations only the ledger can count (2026-12-10). evidence-acquisition: a live row whose
    gate is short and worth feeding (`capabilities.unblock(...)["feed"]`, the verdict the lane must
    obey, computed here whether or not the lane ran). capability-admission-gate: a row registered in
    the window (`declaration_registered` / `gate_registered`, written by capabilities.py); usable is
    those the in-window weekly admission review judged."""
    populations = {cid: dict(row) for cid, row in (inputs.get("populations") or {}).items()}
    if PROPENSITY_CAPABILITY in ledger:
        chain = _propensity_consult_counts(ledger, now, inputs.get("delivery_db"))
        populations[PROPENSITY_CAPABILITY] = {
            "demand": chain.pop("demand"),
            "demand_scope": "recorded advice with at least two returned bound candidates",
            "usable": chain.pop("usable"),
            "usable_scope": "ranking moved a different bound candidate to first place",
            "usable_reason": "no in-window advice recorded both bound candidate orders",
            "consult_outcomes": {
                **dict.fromkeys(OUTCOME_SPLIT),
                **chain,
                "success_scope": "re-ranked top-entry triggers whose explicit PR merged and held",
            },
        }
    if EVIDENCE_ACQUISITION_CAPABILITY in ledger:
        live = [c for c in ledger.values() if c.get("status") not in capabilities.NOT_LIVE_STATES]
        try:
            feedable: int | None = sum(
                bool(capabilities.unblock(cap, now=now).get("feed")) for cap in live
            )
        except Exception:  # noqa: BLE001 - an unreadable row leaves the population unknown
            feedable = None
        row = populations.setdefault(EVIDENCE_ACQUISITION_CAPABILITY, {})
        row["demand"] = feedable
    if ADMISSION_CAPABILITY in ledger:
        registered = {
            cid
            for cid, cap in ledger.items()
            if any(
                e.get("type") in ("declaration_registered", "gate_registered")
                and _in_window(e.get("timestamp"), now)
                and not _fixture(e)
                for e in cap.get("event_history", [])
            )
        }
        row = populations.setdefault(ADMISSION_CAPABILITY, {})
        row["demand"] = len(registered)
        if "judged" in row:
            judged = row.pop("judged")
            enforced = row.pop("enforced", None)
            failing = row.pop("enforced_failing", None)
            catches = row.pop("catches", None)
            judged_new = None if judged is None else registered & set(judged)
            row["usable"] = None if judged_new is None else len(judged_new)
            row["usable_scope"] = "rows registered in the window the weekly admission review judged"
            row["situation_chain"] = _admission_chain(judged_new, enforced, failing, catches)
    return populations


# capability-admission-gate's chain past usable (owner decision 2026-12-25). A gate's work is what it
# stops. Until that date every registered row that stood complete was its success, so the row read
# `works` whether or not it had ever stopped anything. acted_on and outcome: incomplete capabilities it
# caught (`admission_catches`: a red CI run on the gate's test, or a preflight that named a missing
# part). success: those since completed or withdrawn. A block where the gate itself was at fault is
# listed and not counted. No catch reads `not_acted_on`.
ADMISSION_SUCCESS_SCOPE = (
    "incomplete capabilities it caught since 2026-12-25 and that were then completed or withdrawn: "
    "{names}; blocks where the gate was at fault {gate_edited}; ledger-wide enforced failing {failing}"
)


def _admission_chain(
    judged: set[str] | None,
    enforced: list[str] | None,
    failing: list[str] | None,
    catches: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    chain: dict[str, Any] = _chain_fields(None)
    if judged is None:
        return chain
    chain["invocation_count"] = len(judged)
    if enforced is None or failing is None or not isinstance(catches, Mapping):
        return chain  # no kept scan of its catches: unmeasured, never zero
    chain.update({field: 0 for field in CLASS_FIELDS.values()})
    chain["acted_on"] = chain["outcome"] = int(catches["caught"])
    chain["outcome_success"] = int(catches["completed"])
    chain["success_scope"] = ADMISSION_SUCCESS_SCOPE.format(
        names=", ".join(catches.get("names") or []) or "none",
        gate_edited=int(catches.get("gate_edited") or 0),
        failing=len(failing),
    )
    return chain


def first_break(row: Mapping[str, Any]) -> str | None:
    demand = row["situation_count"]
    if demand is None:
        return None
    if demand == 0:
        return "no_situation"
    for field, broken in (
        ("offered", "not_offered"),
        ("invocation_count", "not_invoked"),
        ("usable", "unusable"),
        ("acted_on", "not_acted_on"),
        ("outcome", "no_outcome"),
        # A terminal outcome is not yet value: `works` needs a durable success (2026-10-12, owner
        # decision). Three capabilities held one terminal outcome and no success each.
        ("outcome_success", "no_success"),
    ):
        if row.get(field) is None:
            return None
        if row[field] == 0:
            if field == "offered" and row.get("invocation_count"):
                continue
            if field == "outcome":
                return _no_outcome_break(row)
            return broken
    return "under_reached" if under_reached(row) else "works"


# THE COVERAGE GRADE (owner decision F2, 2026-12-21). `works` is the first zero's absence: one success
# anywhere passes, however few of the capability's situations it reached. adversarial-review read
# `works` while 55 of 147 high-stakes merges since its trigger went live got a panel. A row that would
# grade `works` grades `under_reached` instead when ALL of these hold:
# - its invocation column is the capability's own record (`invocation_source`), never the ledger's
#   generic count: on 2026-12-21 the generic column counted DAYS on three rows and would have flagged
#   them falsely;
# - its chain is consistent (`integrity`), so the units of invocation and demand can be compared;
# - its demand counts only situations the mechanism could have met (`coverage_basis`): demand since
#   the surface went live (`surface_live`), or a capability registered before the window opened. The
#   stall chain's 427 included 306 stalls from before its hook existed;
# - demand is at least UNDER_REACHED_MIN_DEMAND and invocation is below UNDER_REACHED_SHARE of it.
# It ranks after `no_success` and before `works`: everything upstream delivers, but not to most of
# the situations. It blocks nothing; the advisor's `maturity` prints it as the grade.
UNDER_REACHED_MIN_DEMAND = 20
UNDER_REACHED_SHARE = 0.5


def coverage(row: Mapping[str, Any]) -> float | None:
    """invocation / demand where both are comparable (see the coverage grade); None otherwise."""
    demand, invoked = row.get("situation_count"), row.get("invocation_count")
    if (
        row.get("invocation_source") != "own_record"
        or row.get("integrity") == "inconsistent"
        or not row.get("coverage_basis")
        or not isinstance(demand, int)
        or not isinstance(invoked, int)
        or demand <= 0
    ):
        return None
    return invoked / demand


def under_reached(row: Mapping[str, Any]) -> bool:
    share = coverage(row)
    return (
        share is not None
        and row["situation_count"] >= UNDER_REACHED_MIN_DEMAND
        and share < UNDER_REACHED_SHARE
    )


def _no_outcome_break(row: Mapping[str, Any]) -> str:
    """Which break an acted-on capability with no terminal outcome has: waiting, or never.

    `no_outcome` only while something can still resolve: an acted-on run with no outcome yet, or a
    merge the durability sweep has not judged. Otherwise nothing here can ever be scored, and one
    sentinel for both would read a dead end as patience. `outcome_excluded`: every acted-on run
    that is evidence resolved into a class no learner may score; attribution, not time, would
    change it. `outcome_unscoreable`: the rest (runs that never merge, a mix with
    excluded ones). The same split `capability_effectiveness` reports as
    `excluded_only` and `unscoreable`. A row that does not carry the split stays `no_outcome`.
    """
    split = [row.get(f) for f in OUTCOME_SPLIT]
    if not all(isinstance(n, int) for n in split):
        return "no_outcome"
    if row["outcome_open"] or row["outcome_awaiting_sweep"]:
        return "no_outcome"
    excluded = row["outcome_excluded"]
    return "outcome_excluded" if 0 < excluded == row["acted_on"] else "outcome_unscoreable"


def outcome_counts(cid: str, own_edges: list[dict] | None) -> dict[str, int | None]:
    """The last three value-chain steps over one capability's non-counterfactual edges.

    Each accepted edge is classified by `capability_effectiveness._classify`, the one classifier of
    these edges, from `feedback`'s predicates (`role_target_kind`, `LEARNING_EXCLUDED_FAILURE_CLASSES`
    and `outcome_is_terminal`, all read at call time). An edge onto a role run is an association,
    set aside beside `acted_on`. `outcome` counts acted-on runs whose outcome is TERMINAL, good or
    bad, and `outcome_success` those of them that are a durable success
    (`feedback.outcome_is_durable_success`, the lifecycle's predicate). Every class has its own
    field, so nothing set aside is hidden in a smaller count. The capacity row also counts
    version-exact relay round completions (including failure), and completed exit=0 round
    successes, without inventing PR outcomes.
    None when the edges are unread:
    unmeasured, never zero.
    """
    fields = ("acted_on", *CLASS_FIELDS.values(), "outcome_success")
    if own_edges is None:
        return {field: None for field in fields}
    accepted = [e for e in own_edges if e.get("accepted") == 1]
    relay = [
        e
        for e in accepted
        if cid == feedback.RELAY_PACING_CAPABILITY
        and e.get("capability_version_id") == feedback.RELAY_PACING_VERSION
        and e.get("relay_round_status") in {"completed", "failed", "rate-limited"}
    ]
    accepted_delivery = [e for e in accepted if e not in relay]
    classified = [
        (
            capability_effectiveness._classify(
                {
                    **e,
                    "role_kind": feedback.role_target_kind(cid, e.get("target_role_name")),
                    "experiment_member": feedback.experiment_member_target(
                        e.get("target_routing_metadata")
                    ),
                    "delivery_eligibility": capability_effectiveness._delivery_eligibility(
                        e.get("target_mode"), e.get("target_pr_number"), e.get("merged")
                    ),
                }
            ),
            e,
        )
        for e in accepted_delivery
    ]
    classes = Counter(c for c, _ in classified)
    return {
        "acted_on": len(accepted) - sum(classes[c] for c in ACTED_ON_SET_ASIDE),
        **{
            field: classes[c] + (len(relay) if c == "terminal" else 0)
            for c, field in CLASS_FIELDS.items()
        },
        "outcome_success": sum(
            e.get("relay_round_status") == "completed" and e.get("relay_round_exit_status") == 0
            for e in relay
        )
        + sum(
            c == "terminal"
            and feedback.outcome_is_durable_success(**capability_effectiveness._outcome_fields(e))
            for c, e in classified
        ),
    }


def own_edges_of(edges: list[dict] | None, cid: str) -> list[dict] | None:
    """One capability's non-counterfactual edges; None when the edges were never read."""
    if edges is None:
        return None
    return [e for e in edges if e.get("capability_id") == cid and not e.get("counterfactual")]


def _admission_acts(_db: Path, now: int) -> int | None:
    import admission_catches  # noqa: PLC0415 - reads the kept answers, never GitHub

    got = admission_catches.catches(admission_catches.DECIDED_AT, now)
    # No catch yet is what its own test judges (it retires on that), never a renewal rule before it.
    return got["caught"] or None if got else None


def _offload_acts(db: Path, now: int) -> int | None:
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        use = review_outcomes.lane_use(con, now - WINDOW_DAYS * 86400, now)
    return None if use is None else use["acted_on"]


def _campaign_acts(db: Path, now: int) -> int | None:
    import campaign_trial  # noqa: PLC0415 - it imports backlog

    got = campaign_trial.value_chain_counts(db, now=now, window_s=WINDOW_DAYS * 86400)
    return None if got is None else got["dispatched"]


def _monitor_acts(_db: Path, _now: int) -> int | None:
    rows = (_artifact(_state_dir(), "switch-review.json").get("value_chain") or {}).get(
        "rows"
    ) or []
    return next((r.get("acted_on") for r in rows if r.get("capability") == CAPABILITY_ID), None)


# Rows whose acted_on is not a Brain edge (owner decisions 2026-12-25): the renewal rule reads the same
# record the printed row does, without GitHub.
ROW_ACTS: dict[str, Callable[[Path, int], int | None]] = {
    ADMISSION_CAPABILITY: _admission_acts,
    "offload": _offload_acts,
    "codemod-campaign": _campaign_acts,
    CAPABILITY_ID: _monitor_acts,
}

# Weekly rows whose `situation_chain` is the acted_on source: `acted_on_index` must not count Brain
# edges for these (owner decision 2026-12-25, Orchestrator#2099).
ACTED_ON_SITUATION_CHAIN_CAPABILITIES = frozenset(
    {
        *STALL_HOOK_CAPABILITIES,
        *LANE_ARM_CAPABILITIES,
        ROUTE_WEIGHTS_EXPORT_CAPABILITY,
        COMPARATIVE_TILT_CAPABILITY,
        REVIEW_OUTCOMES_CAPABILITY,
        COVERAGE_AUTOPILOT_CAPABILITY,
        CORPUS_REVIEW_CAPABILITY,
        RESEARCH_USAGE_GUARD_CAPABILITY,
        TESTGEN_CAPABILITY,
        AGY_CAPABILITY,
        DELIBERATE_BREAK_CAPABILITY,
        RUNTIME_AC_CAPABILITY,
        SYNTHESIS_CAPABILITY,
        *ROW_ACTS,
        *CONSUMER_ACT_SCOPES,
    }
)


def _situation_chain_acted_on(population: Mapping[str, Any] | None) -> int | None:
    if not isinstance(population, Mapping):
        return None
    chain = population.get("situation_chain")
    return None if not isinstance(chain, Mapping) else chain.get("acted_on")


_PRINTED_ACTS: dict[tuple, dict[str, int | None]] = {}


def _printed_acts(db: Path, now: int, declared: frozenset[str]) -> dict[str, int | None] | None:
    """`acted_on` as `report` prints it, read without GitHub; None when the report cannot be made.

    It takes 20 to 35 seconds on the live records, so one process makes it once per Brain, hour and set
    of capabilities. A failed reading is not kept: the next call tries again.
    """
    key = (str(db), now // 3600, declared)
    if key not in _PRINTED_ACTS:
        try:
            read = collect_inputs(now=now, gh_fn=None, repos=[], db=db, agy_stores=False)
            rows = report(now=now, inputs=read, include_expired=True)["rows"]
        except Exception as exc:  # noqa: BLE001 -- only the rows that need the page go unmeasured
            print(
                f"value-chain monitor: page not read, {type(exc).__name__}: {exc}", file=sys.stderr
            )
            return None
        _PRINTED_ACTS[key] = {row["capability"]: row["acted_on"] for row in rows}
    return _PRINTED_ACTS[key]


def acted_on_index(
    db: Path, now: int, capability_ids, *, page: bool = True
) -> tuple[dict[str, int | None] | None, str]:
    """`acted_on` per capability over the window and edges the weekly report prints.

    ONE computation, consumed by `capability_admission.req_consumer_acts` (the tenth part): the
    gate and the printed row read the same Brain, the same window and the same classifier, so
    they cannot disagree about whether a declared consumer ever acted. None with the reason when
    the Brain is unreadable — unmeasured, never zero.

    A capability without a reader of its own here takes the row `report` prints, read without GitHub.
    Until #2282 it took the Brain's general edges, so the closer, opener and sync lanes stood at 0
    here and at 1,463, 1,144 and 831 on the page. The page is the live ledger's: a caller that reads
    another ledger passes `page=False`. If the page cannot be read, only those rows are None.
    """
    inputs = _brain(db, now - WINDOW_DAYS * 86400, now)
    edges = inputs.get("edges")
    if edges is None:
        return None, (inputs.get("errors") or ["Brain evidence unavailable"])[0]
    index: dict[str, int | None] = {}
    capability_ids = list(capability_ids)
    stall_hooks: dict[str, dict] | None = None
    lane_arms: dict[str, dict] | None = None
    stall_loaded = lane_loaded = False
    printed: dict[str, int | None] | None = None
    for cid in capability_ids:
        if cid == ROUTE_WEIGHTS_EXPORT_CAPABILITY:
            index[cid] = _route_weights_export_outcomes(inputs.get("policy_switches"))["acted_on"]
        elif cid == COMPARATIVE_TILT_CAPABILITY:
            index[cid] = _comparative_tilt_counts(inputs.get("comparative_tilt_runs"))["acted_on"]
        elif cid == REVIEW_OUTCOMES_CAPABILITY:
            chain = inputs.get("review_outcomes")
            index[cid] = None if chain is None else chain["acted_on"]
        elif cid == COVERAGE_AUTOPILOT_CAPABILITY:
            # The same rounds and Brain join the weekly row prints, so the gate and the row agree.
            rounds = _coverage_autopilot_rounds(now)
            outcomes = (
                None
                if rounds is None
                else _coverage_autopilot_outcomes(db, now, rounds["opened"], rounds["usable"])
            )
            index[cid] = None if outcomes is None else outcomes["acted_on"]
        elif cid == CORPUS_REVIEW_CAPABILITY:
            index[cid] = corpus_review_acted(now)
        elif cid == RESEARCH_USAGE_GUARD_CAPABILITY:
            population = (inputs.get("populations") or {}).get(cid) or {}
            chain = population.get("situation_chain")
            # No request met a limit: there was nothing to act on, which is not a failure to act.
            acted = chain.get("acted_on") if isinstance(chain, Mapping) else None
            index[cid] = None if population.get("demand") == 0 else acted
        elif cid == RUNTIME_AC_CAPABILITY:
            population = (inputs.get("populations") or {}).get(cid) or {}
            chain = population.get("situation_chain")
            index[cid] = chain.get("acted_on") if isinstance(chain, Mapping) else None
        elif cid == TESTGEN_CAPABILITY:
            population = (inputs.get("populations") or {}).get(cid) or {}
            chain = population.get("situation_chain")
            index[cid] = chain.get("acted_on") if isinstance(chain, Mapping) else None
        elif cid in ROW_ACTS:
            try:
                index[cid] = ROW_ACTS[cid](db, now)
            except (sqlite3.Error, OSError, ValueError, KeyError, TypeError):
                index[cid] = None
        elif cid == AGY_CAPABILITY:
            chain = _agy_population_from_db(db, now - WINDOW_DAYS * 86400, now).get(
                "situation_chain"
            )
            index[cid] = None if not isinstance(chain, Mapping) else chain.get("acted_on")
        elif cid == DELIBERATE_BREAK_CAPABILITY:
            try:
                pops = _deliberate_break_population(now)
            except (OSError, ValueError, KeyError, TypeError):
                index[cid] = None
            else:
                chain = pops.get("situation_chain")
                index[cid] = None if not isinstance(chain, Mapping) else chain.get("acted_on")
        elif cid == SYNTHESIS_CAPABILITY:
            index[cid] = _situation_chain_acted_on(_synthesis_population(now))
        elif cid in STALL_HOOK_CAPABILITIES:
            if not stall_loaded:
                stall_hooks = _closer_hook_populations(now)
                stall_loaded = True
            index[cid] = _situation_chain_acted_on(
                None if stall_hooks is None else stall_hooks.get(cid)
            )
        elif cid in LANE_ARM_CAPABILITIES:
            if not lane_loaded:
                try:
                    lane_arms = _lane_arm_populations(now)
                except (OSError, ValueError, KeyError, TypeError):
                    lane_arms = None
                lane_loaded = True
            index[cid] = _situation_chain_acted_on(
                None if lane_arms is None else lane_arms.get(cid)
            )
        elif cid in CONSUMER_ACT_SCOPES:
            cap = production_ledger(capabilities.load_declared(capabilities.REG)).get(cid) or {}
            index[cid] = consumer_act_counts(cid, inputs, cap, now)["acted_on"]
        else:
            if printed is None:
                declared = (
                    frozenset(capabilities.load_declared(capabilities.REG)) if page else frozenset()
                )
                printed = {}
                if not declared.isdisjoint(capability_ids):
                    acts = _printed_acts(db, now, declared)
                    # Unread is unmeasured for each of these rows, never the Brain's edges or a 0.
                    printed = dict.fromkeys(declared) if acts is None else acts
            index[cid] = (
                printed[cid]
                if cid in printed  # an id without a printed row has only the Brain's edges
                else int(outcome_counts(cid, own_edges_of(edges, cid))["acted_on"] or 0)
            )
    reason = f"value-chain monitor, {WINDOW_DAYS}d window, {db.name}"
    if COMPARATIVE_TILT_CAPABILITY in index and index[COMPARATIVE_TILT_CAPABILITY] is None:
        tilt_error = next(
            (
                err
                for err in inputs.get("errors", [])
                if err.startswith("comparative-tilt runs unavailable")
            ),
            None,
        )
        if tilt_error:
            reason = tilt_error
    return index, reason


def acted_on_window_index(
    db: Path, windows: dict[str, tuple[int, int]]
) -> tuple[dict[str, int | None] | None, str]:
    """Count the monitor's accepted, non-counterfactual acts inside fixed per-capability windows.

    Admission deadlines are relative to first invocation, so a rolling report window cannot
    establish them. Reuse the monitor's edge selection and classifier without expiring timely
    evidence or crediting acts after the deadline.
    """
    if not windows:
        return {}, "value-chain monitor, no invoked capabilities"
    inputs = _brain(
        db, min(start for start, _ in windows.values()), max(end for _, end in windows.values())
    )
    edges = inputs.get("edges")
    if edges is None:
        return None, (inputs.get("errors") or ["Brain evidence unavailable"])[0]
    index: dict[str, int | None] = {}
    for cid, (start, end) in windows.items():
        if cid == ROUTE_WEIGHTS_EXPORT_CAPABILITY:
            switches = inputs.get("policy_switches")
            bounded_switches = (
                None
                if switches is None
                else [s for s in switches if start <= int(s.get("switched_ts") or 0) <= end]
            )
            index[cid] = _route_weights_export_outcomes(bounded_switches)["acted_on"]
            continue
        if cid == COMPARATIVE_TILT_CAPABILITY:
            runs = inputs.get("comparative_tilt_runs")
            bounded_runs = (
                None if runs is None else [r for r in runs if start <= int(r.get("ts") or 0) <= end]
            )
            index[cid] = _comparative_tilt_counts(bounded_runs)["acted_on"]
            continue
        if cid == REVIEW_OUTCOMES_CAPABILITY:
            chain = _review_outcomes_counts(db, start, end)
            index[cid] = None if chain is None else chain["acted_on"]
            continue
        if cid == CORPUS_REVIEW_CAPABILITY:
            index[cid] = corpus_review_acted(end, since=start)
            continue
        if cid == RESEARCH_USAGE_GUARD_CAPABILITY:
            chain = _research_usage_guard_counts(db, start, end).get("situation_chain")
            index[cid] = None if not isinstance(chain, Mapping) else chain.get("acted_on")
            continue
        if cid == RUNTIME_AC_CAPABILITY:
            chain = _runtime_ac_population_from_db(db, start, end).get("situation_chain")
            index[cid] = None if not isinstance(chain, Mapping) else chain.get("acted_on")
            continue
        if cid == TESTGEN_CAPABILITY:
            chain = _testgen_population_from_db(db, start, end).get("situation_chain")
            index[cid] = None if not isinstance(chain, Mapping) else chain.get("acted_on")
            continue
        if cid == AGY_CAPABILITY:
            chain = _agy_population_from_db(db, start, end).get("situation_chain")
            index[cid] = None if not isinstance(chain, Mapping) else chain.get("acted_on")
            continue
        if cid == DELIBERATE_BREAK_CAPABILITY:
            try:
                pops = _deliberate_break_population(end, since=start)
            except (OSError, ValueError, KeyError, TypeError):
                index[cid] = None
            else:
                chain = pops.get("situation_chain")
                index[cid] = None if not isinstance(chain, Mapping) else chain.get("acted_on")
            continue
        if cid == SYNTHESIS_CAPABILITY:
            index[cid] = _situation_chain_acted_on(_synthesis_population(end, since=start))
            continue
        if cid in STALL_HOOK_CAPABILITIES:
            hooks = _closer_hook_populations(end, since=start)
            index[cid] = _situation_chain_acted_on(None if hooks is None else hooks.get(cid))
            continue
        if cid in LANE_ARM_CAPABILITIES:
            try:
                arms = _lane_arm_populations(end, since=start)
            except (OSError, ValueError, KeyError, TypeError):
                index[cid] = None
            else:
                index[cid] = _situation_chain_acted_on(arms.get(cid))
            continue
        own = own_edges_of(edges, cid)
        bounded = [e for e in (own or []) if start <= int(e.get("created_ts") or 0) <= end]
        index[cid] = int(outcome_counts(cid, bounded)["acted_on"] or 0)
    reason = "value-chain monitor, first-invocation deadline windows"
    if COMPARATIVE_TILT_CAPABILITY in index and index[COMPARATIVE_TILT_CAPABILITY] is None:
        tilt_error = next(
            (
                err
                for err in inputs.get("errors", [])
                if err.startswith("comparative-tilt runs unavailable")
            ),
            None,
        )
        if tilt_error:
            reason = tilt_error
    return index, reason


def supervisor_closure_acceptance(
    enabled_at: int, *, now: int | None = None, db: Path | None = None
) -> dict[str, Any]:
    """Read closure credit within 24 hours of an operator-supplied enablement time.

    This does not enable the actor or write evidence. A rolling monitor count alone
    cannot establish the deadline: both the action edge and its recorded outcome
    must fall inside the enablement window. Unread evidence remains unmeasured.
    """
    now = int(time.time()) if now is None else now
    if enabled_at <= 0 or enabled_at > now:
        raise ValueError("enablement time must be positive and no later than now")
    deadline = enabled_at + 86400
    end = min(now, deadline)
    inputs = _brain(db or feedback.DB_PATH, enabled_at, end)
    return _supervisor_closure_result(enabled_at, now, inputs)


def _supervisor_closure_result(enabled_at: int, now: int, inputs: dict) -> dict[str, Any]:
    deadline = enabled_at + 86400
    end = min(now, deadline)
    cid = "live-keepalive-supervisor"
    own = own_edges_of(inputs["edges"], cid)
    bounded = (
        None
        if own is None
        else [
            edge
            for edge in own
            if str(edge.get("target_run_id") or "").startswith("supervisor-close:")
            and enabled_at <= (edge.get("outcome_recorded_ts") or 0) <= end
        ]
    )
    count = outcome_counts(cid, bounded)["outcome"]
    if count is None:
        status = "unmeasured"
    elif count >= 1:
        status = "met"
    else:
        status = "pending" if now < deadline else "deadline_missed"
    return {
        "capability": cid,
        "enabled_at": enabled_at,
        "deadline": deadline,
        "generated_at": now,
        "outcome": count,
        "status": status,
        "errors": inputs["errors"],
    }


def _dispute_count(db: Path, now: int) -> int | None:
    """Persisted verifier disputes in the window, from the one definition of a dispute.

    `adjudicator_retro.disputes` opens the Brain read-only, so this never creates the database
    or initialises a schema. None when the read fails: unknown, not zero.
    """
    import adjudicator_retro  # imported here, as switch_review does, to avoid an import cycle

    try:
        return len(adjudicator_retro.disputes(db=db, now=now, days=WINDOW_DAYS))
    except (sqlite3.Error, OSError):
        return None


def _brain(db: Path, since: int, now: int) -> dict[str, Any]:
    """Accepted completion events and influence edges in the window, read-only.

    THE EDGE SAYS WHO, THE OUTCOME SAYS WHAT HAPPENED. An edge's `outcome_verdict`, `merged` and
    `durability` are a copy of its target's `outcomes` row, written only when propagation
    re-records the target (accepted edges only) or the triage grader grades a counterfactual
    edge once. `durability_sweep`'s truncated-recheck restore, `feedback.mark_transient_infra`
    and the data migrations write `outcomes` without refreshing it. MEASURED 2026-10-11 on a
    copy of the live Brain: role-triage's two counted outcomes were edges still reading
    PASS/durable on outcomes the 2026-10-04 relabels had cleared to `unattributed_delegation`,
    and they were the only `works` in the report. So each edge's copied columns are REPLACED by
    the outcome's, read now, and the raw fields `feedback`'s predicates read are added beside
    them: both verdicts, `merged`, `failure_class`, and the target's `runs.role_name`. An edge
    with no `outcomes` row has no outcome.
    """
    result: dict[str, Any] = {
        "completion_events": None,
        "edges": None,
        "policy_switches": None,
        "comparative_tilt_runs": None,
        "review_outcomes": None,
        "switch_questions": None,
        "learned_routed_runs": None,
        "scored_experiments": None,
        "populations": {
            cid: {k: None for k in BRAIN_POPULATION_COUNTS if k in spec}
            for cid, spec in BRAIN_POPULATIONS.items()
        }
        | {cid: _unread_brain_population(cid) for cid in BRAIN_READERS},
        "errors": [],
    }
    try:
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as con:
            con.row_factory = sqlite3.Row
            result["completion_events"] = [
                {**dict(r), "payload": json.loads(r["payload_json"])}
                for r in con.execute(
                    "SELECT * FROM completion_events WHERE created_ts BETWEEN ? AND ? "
                    "AND validation_status='accepted'",
                    (since, now),
                )
            ]
            edges = []
            for r in con.execute(
                "SELECT ie.*, o.adjudicated_verdict AS outcome_adjudicated, "
                "o.verifier_verdict AS outcome_verifier, o.durability AS outcome_durability, "
                "o.merged AS outcome_merged, o.failure_class AS outcome_failure_class, "
                "o.durability_checked_ts AS outcome_recorded_ts, "
                "r.role_name AS target_role_name, r.mode AS target_mode, "
                "r.pr_number AS target_pr_number, "
                "r.routing_metadata AS target_routing_metadata, "
                "source_ce.created_ts AS relay_decision_ts, "
                "CASE WHEN ce.producer='feedback.relay_pacing' "
                "AND ce.validation_status='accepted' AND ce.created_ts<=? "
                "AND ce.run_id=ie.target_run_id "
                "AND ce.capability_id=ie.capability_id "
                "AND ce.capability_version_id=ie.capability_version_id THEN "
                "json_extract(ce.payload_json,'$.relay_pacing.status') END AS relay_round_status, "
                "json_extract(ce.payload_json,'$.relay_pacing.exit_status') AS relay_round_exit_status "
                "FROM influence_edges ie "
                "LEFT JOIN outcomes o ON o.run_id = ie.target_run_id "
                "LEFT JOIN runs r ON r.run_id = ie.target_run_id "
                "LEFT JOIN completion_events ce ON ce.event_id = ie.target_event_id "
                "LEFT JOIN completion_events source_ce ON source_ce.event_id = ie.source_event_id "
                "WHERE ie.created_ts BETWEEN ? AND ?",
                (now, since, now),
            ):
                edge = dict(r)
                adjudicated = edge["adjudicated_verdict"] = edge.pop("outcome_adjudicated")
                verifier = edge["verifier_verdict"] = edge.pop("outcome_verifier")
                edge["outcome_verdict"] = str(adjudicated or verifier or "").upper() or None
                edge["durability"] = str(edge.pop("outcome_durability") or "").lower() or None
                edge["merged"] = edge.pop("outcome_merged")
                edge["failure_class"] = edge.pop("outcome_failure_class")
                edges.append(edge)
            result["edges"] = edges
            try:
                result["policy_switches"] = [
                    dict(r)
                    for r in con.execute(
                        "SELECT pr_ref, delegation_source, durability, switched_ts "
                        "FROM agent_switches "
                        "WHERE source='policy' AND switched_ts BETWEEN ? AND ?",
                        (since, now),
                    )
                ]
            except sqlite3.Error as exc:
                result["errors"].append(f"route-weights-export policy switches unavailable: {exc}")
            try:
                result["comparative_tilt_runs"] = [
                    dict(r)
                    for r in con.execute(
                        "SELECT r.run_id, r.ts, r.mode, r.task_type, r.agent, "
                        "r.routing_metadata, o.durability "
                        "FROM runs r "
                        "LEFT JOIN outcomes o ON o.run_id = r.run_id "
                        "WHERE r.mode = 'local' AND r.task_type = 'implement' "
                        "AND r.ts BETWEEN ? AND ?",
                        (since, now),
                    )
                ]
            except sqlite3.Error as exc:
                result["errors"].append(f"comparative-tilt runs unavailable: {exc}")
            result["populations"] = _brain_populations(con, since, now)
            try:
                result["learned_routed_runs"] = _learned_routed_runs(con, since, now)
            except sqlite3.Error as exc:
                result["errors"].append(f"feedback-store learned-routed runs unavailable: {exc}")
            try:
                result["scored_experiments"] = _scored_experiments(con, since, now)
            except sqlite3.Error as exc:
                result["errors"].append(f"research-scheduler scored experiments unavailable: {exc}")
            try:
                # switch-review's questions (2026-12-11): written by its raise, answered by the
                # owner, expired by feedback. Every status, in the window.
                result["switch_questions"] = [
                    dict(r)
                    for r in con.execute(
                        "SELECT question_id, ts, target, question, status, answer, answered_ts "
                        "FROM owner_questions WHERE substr(target, 1, 7) = 'switch:' "
                        "AND ts BETWEEN ? AND ?",
                        (since, now),
                    )
                ]
            except sqlite3.Error as exc:
                result["errors"].append(f"switch-review owner questions unavailable: {exc}")
            try:
                result["review_outcomes"] = review_outcomes.value_chain(con, since, now)
            except sqlite3.Error as exc:
                result["errors"].append(f"review-outcomes judge runs unavailable: {exc}")
    except (sqlite3.Error, OSError, ValueError) as exc:
        result["errors"].append(f"Brain evidence unavailable: {exc}")
    return result


def fleet_issues(
    gh_fn: Callable | None, since: int, now: int, repos: list[str]
) -> list[dict] | None:
    """Read all open issue pages plus every creation in the declared window.

    Recent creations sort newest first and stop only after crossing the window;
    older open issues come from a separate fully paginated connection. A partial
    connection, malformed body or failed read invalidates the whole population.
    """
    if gh_fn is None:
        return None

    def read_repo(repo: str) -> dict[tuple[str, int], dict] | None:
        """One repo's issues, or None when any of its reads fails; repos are independent."""
        issues: dict[tuple[str, int], dict] = {}
        owner, name = repo.split("/", 1)
        for population in ("recent", "open"):
            cursor = None
            seen: set[str] = set()
            while True:
                after = ",after:" + json.dumps(cursor) if cursor else ""
                states = ",states:OPEN" if population == "open" else ""
                query = (
                    "query {repository(owner:"
                    + json.dumps(owner)
                    + ",name:"
                    + json.dumps(name)
                    + "){issues(first:100,orderBy:{field:CREATED_AT,direction:DESC}"
                    + states
                    + after
                    + "){pageInfo{hasNextPage endCursor}nodes{number createdAt closedAt state body title labels(first:50){nodes{name}} author{login __typename}}}}}"
                )
                ok, raw, _err = gh_fn(["api", "graphql", "-f", "query=" + query])
                if not ok:
                    return None
                try:
                    data = json.loads(raw)
                    if data.get("errors"):
                        return None
                    connection = data["data"]["repository"]["issues"]
                    crossed = False
                    for issue in connection["nodes"]:
                        stamp = int(
                            datetime.fromisoformat(
                                issue["createdAt"].replace("Z", "+00:00")
                            ).timestamp()
                        )
                        if not isinstance(issue["body"], str):
                            return None
                        in_window = since <= stamp <= now
                        if population == "recent" and stamp < since:
                            crossed = True
                            break
                        if population == "open" or in_window:
                            issues[(repo, issue["number"])] = {
                                **issue,
                                "repository": repo,
                                "in_window": in_window,
                            }
                    page = connection["pageInfo"]
                    if crossed or not page["hasNextPage"]:
                        break
                    cursor = page["endCursor"]
                    if not cursor or cursor in seen:
                        return None
                    seen.add(cursor)
                except (KeyError, TypeError, ValueError):
                    return None
        return issues

    import github_api_observer

    merged: dict[tuple[str, int], dict] = {}
    # Merged in repo order: one repo's keys never collide with another's, so this is the dict the
    # serial loop built. A failed read anywhere still invalidates the whole population.
    for issues in github_api_observer.map_in_order(
        read_repo, repos, abort_if=lambda row: row is None
    ):
        if issues is None:
            return None
        merged.update(issues)
    return list(merged.values())


def collect_inputs(
    *,
    now: int,
    gh_fn: Any,  # the GitHub reader, or None
    repos: list[str],
    db: Path,
    agy_stores: bool = True,
) -> dict[str, Any]:
    """Everything `report` reads. Without `gh_fn` every column that needs GitHub is None: unmeasured.
    `agy_stores=False` leaves out the slow scan of the Antigravity stores, for a reader that does not
    want that row."""
    inputs = _brain(db, now - WINDOW_DAYS * 86400, now)
    inputs.setdefault("populations", {})
    inputs["delivery_db"] = db
    inputs["closer_core"] = _closer_core_rounds(now)
    if inputs["closer_core"] is None:
        inputs["errors"].append("closer-core round population unavailable")
    inputs["closer_core_outcomes"] = _closer_core_outcomes(db, now - WINDOW_DAYS * 86400, now)
    if inputs["closer_core_outcomes"] is None:
        inputs["errors"].append("closer-core Brain outcomes unavailable")
    inputs["local_loop_prs"] = _local_loop_prs(gh_fn, now - WINDOW_DAYS * 86400)
    if inputs["local_loop_prs"] is None:
        inputs["errors"].append("local-loop PR population unavailable (GitHub search failed)")
    inputs["local_loop"] = _local_loop_rounds(now - WINDOW_DAYS * 86400)
    if inputs["local_loop"] is None:
        inputs["errors"].append("local-loop state unread")
    inputs["local_loop_outcomes"] = (
        None
        if inputs["local_loop"] is None
        else _local_loop_outcomes(db, inputs["local_loop"]["done"])
    )
    if inputs["local_loop_outcomes"] is None:
        inputs["errors"].append("local-loop Brain outcomes unavailable")
    inputs["opener_core"] = _opener_core_rounds(now)
    if inputs["opener_core"] is None:
        inputs["errors"].append("opener-core round journal unread")
    handed = _closer_core_targets(now)
    if handed is None:
        inputs["errors"].append("opener-core hand-offs unread (closer-core round journal)")
    inputs["opener_core_handed"] = (
        None
        if inputs["opener_core"] is None or handed is None
        else sorted(set(inputs["opener_core"]["usable"]) & set(handed))
    )
    inputs["opener_core_outcomes"] = (
        None
        if inputs["opener_core_handed"] is None
        else _opener_core_outcomes(db, now - WINDOW_DAYS * 86400, now, inputs["opener_core_handed"])
    )
    if inputs["opener_core_handed"] is not None and inputs["opener_core_outcomes"] is None:
        inputs["errors"].append("opener-core Brain outcomes unavailable")
    try:
        breaks = _deliberate_break_population(now)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        breaks = {
            "demand": None,
            "usable": None,
            "actionable": None,
            "situation_chain": _chain_fields(None),
        }
        inputs["errors"].append(f"deliberate-break population unread: {type(exc).__name__}")
    inputs["populations"][DELIBERATE_BREAK_CAPABILITY] = breaks
    if agy_stores:
        inputs["populations"][AGY_CAPABILITY] = _agy_population_from_db(
            db, now - WINDOW_DAYS * 86400, now
        )
    hooks = _closer_hook_populations(now)
    if hooks is None:
        inputs["errors"].append("closer stall hook population unread (closer-core round journal)")
        hooks = {cid: {"demand": None, "usable": None} for cid in STALL_HOOK_CAPABILITIES}
        # unread is unmeasured, never another population's count
        for cid in STALL_HOOK_CAPABILITIES:
            hooks[cid]["situation_chain"] = {
                field: None
                for field in (
                    "invocation_count",
                    "acted_on",
                    *CLASS_FIELDS.values(),
                    "outcome_success",
                )
            }
    inputs["populations"] = {**(inputs.get("populations") or {}), **hooks}
    corpus = _corpus_review_population(now)
    inputs["populations"][CORPUS_REVIEW_CAPABILITY] = corpus
    if corpus["demand"] is None:
        inputs["errors"].append(
            "partitioned-review corpus population unread (research-program queue)"
        )
    if corpus["usable"] is None:
        inputs["errors"].append("partitioned-review trial record unread (corpus-trials)")
    inputs["sync_core"] = _sync_core_rounds(now)
    if inputs["sync_core"] is None:
        inputs["errors"].append("sync-core round journal unread")
    inputs["coverage_autopilot"] = _coverage_autopilot_rounds(now)
    if inputs["coverage_autopilot"] is None:
        inputs["errors"].append("coverage autopilot log or state unread")
    inputs["coverage_autopilot_outcomes"] = (
        None
        if inputs["coverage_autopilot"] is None
        else _coverage_autopilot_outcomes(
            db, now, inputs["coverage_autopilot"]["opened"], inputs["coverage_autopilot"]["usable"]
        )
    )
    if inputs["coverage_autopilot"] is not None and inputs["coverage_autopilot_outcomes"] is None:
        inputs["errors"].append("coverage autopilot Brain outcomes unavailable")
    capacity = _capacity_policy_population(db, now)
    if capacity["demand"] is None:
        inputs["errors"].append("capacity-policy population unread (opener-core round journal)")
    inputs["populations"][feedback.RELAY_PACING_CAPABILITY] = capacity
    inputs["populations"].update(_store_populations(db, now, _capacity_ledger_runs(now)))
    if inputs["populations"][FEEDBACK_STORE_CAPABILITY]["demand"] is None:
        inputs["errors"].append("dispatcher run population unread (capacity ledger)")
    inputs["populations"].update(_observer_usable(now))
    for cid, row in _artifact_populations(now).items():
        inputs["populations"][cid] = {**inputs["populations"].get(cid, {}), **row}
    for cid, row in _merged_pr_populations(now).items():
        inputs["populations"][cid] = {**inputs["populations"].get(cid, {}), **row}
        if row["demand"] is None:
            inputs["errors"].append(f"{cid} merged-PR population unread (fleet-shapes facts)")
    try:
        arms = _lane_arm_populations(
            now,
            pr_bodies=None if gh_fn is None else functools.partial(linked_pr_bodies, gh_fn),
        )
    except Exception as exc:  # noqa: BLE001 - an unread arm record is unmeasured, never zero
        inputs["errors"].append(f"lane-hook arm records unread ({type(exc).__name__})")
        arms = {
            cid: {"usable": None, "situation_chain": _chain_fields(None)}
            for cid in LANE_ARM_CAPABILITIES
        }
    for cid, row in arms.items():
        inputs["populations"][cid] = {**inputs["populations"].get(cid, {}), **row}
    inputs["populations"][SYNTHESIS_CAPABILITY] = _synthesis_population(now, db=db)
    if inputs["populations"][SYNTHESIS_CAPABILITY]["demand"] is None:
        inputs["errors"].append(
            f"synthesis-promotion experiment population unread ({EXPERIMENTS_ABSENT})"
        )
    abcd = _abcd_launches(now)
    inputs["populations"][ABCD_CAPABILITY] = {
        **inputs["populations"].get(ABCD_CAPABILITY, {}),
        "invocation_count": None if abcd is None else abcd[0],
        "invocation_scope": "experiments launched in the window (meta.json launched_ts)",
        "usable": None if abcd is None else abcd[1],
        "usable_scope": "launched experiments exp_abcd evaluated (eval-maps.json)",
        "usable_reason": "experiment directories unread",
    }
    if abcd is None:
        inputs["errors"].append(f"abcd-experiment launches unread ({EXPERIMENTS_ABSENT})")
    # GitHub is read only for repositories in this run's scope (`repos`; the weekly review passes the
    # fleet), as for docs-drift: out of scope, acted_on stays None (unmeasured) and is no error.
    inputs["adversarial_panels"] = adversarial_panel_count(now)
    if inputs["adversarial_panels"] is None:
        inputs["errors"].append("adversarial-review panel artifacts unread")
    followups = adversarial_followups(now)
    in_scope = followups is not None and all(repo in repos for repo, _issue in followups)
    inputs["adversarial_followups"] = adversarial_followup_chain(
        followups, gh_fn if in_scope else None, db
    )
    if (followups is None or in_scope) and inputs["adversarial_followups"]["acted_on"] is None:
        inputs["errors"].append(
            "adversarial-review follow-up chain unread (panel records, GitHub or the Brain)"
        )
    inputs["producer_implement_launches"] = _producer_implement_launches(now)
    if inputs["producer_implement_launches"] is None:
        inputs["errors"].append(
            f"experiment-producer launch population unread ({EXPERIMENTS_ABSENT})"
        )
    inputs["disputes"] = _dispute_count(db, now)
    if inputs["disputes"] is None:
        inputs["errors"].append("dispute population unavailable")
    # Read only when its first repo is in this run's GitHub scope, over the repos in scope (the weekly
    # review passes the fleet). Out of scope it stays None: unmeasured, never a zero.
    in_scope = gh_fn is not None and DOCS_DRIFT_REPO in repos
    inputs["docs_drift"] = (
        docs_drift_fleet(gh_fn, now - WINDOW_DAYS * 86400, now, repos) if in_scope else None
    )
    if in_scope and inputs["docs_drift"] is None:
        inputs["errors"].append(
            "docs-drift chain unread (Maint 87 runs or repair issues on GitHub)"
        )
    in_scope = gh_fn is not None and NEW_MODULE_REPO in repos
    inputs["new_modules"] = new_module_chain(gh_fn) if in_scope else None
    if in_scope and inputs["new_modules"] is None:
        inputs["errors"].append("new-module check chain unread (GitHub)")
    try:
        inputs["exploration_draws"], thompson_usable = _exploration_readings(db, now)
        inputs.setdefault("populations", {})[THOMPSON_CAPABILITY] = {
            "usable": thompson_usable,
            "usable_scope": "Thompson-chosen challenger runs with outcome evidence",
        }
        draws_error = "Brain read failed"
    except Exception as exc:  # noqa: BLE001 - an unreadable population is unmeasured, never zero
        inputs["exploration_draws"] = None
        inputs.setdefault("populations", {})[THOMPSON_CAPABILITY] = {"usable": None}
        draws_error = type(exc).__name__
    if inputs["exploration_draws"] is None:
        inputs["errors"].append(f"router exploration draws unread ({draws_error})")
    import campaign_trial  # imported here: it imports backlog, which this module need not load

    inputs["campaign_trial"] = campaign_trial.value_chain_counts(
        db, now=now, window_s=WINDOW_DAYS * 86400
    )
    if inputs["campaign_trial"] is None:
        inputs["errors"].append("codemod-campaign trial population unread (Brain)")
    if gh_fn is None:  # never the generic edges in their place: the row's own record is on GitHub
        for cid in (campaign_trial.CAPABILITY_ID, "offload"):
            inputs["populations"].setdefault(cid, {})["situation_chain"] = _campaign_chain(None)
    else:
        # The trial's own record past usable (2026-12-25): the generic edges credited it with repairs
        # that predate the trial, so acted_on (2) exceeded usable (1).
        try:
            batches = campaign_trial.batch_verdicts(db, now=now, since=now - WINDOW_DAYS * 86400)
        except Exception as exc:  # noqa: BLE001 - an unread batch is unmeasured, never zero
            batches = None
            inputs["errors"].append(f"codemod-campaign batches unread ({type(exc).__name__})")
        inputs.setdefault("populations", {}).setdefault(campaign_trial.CAPABILITY_ID, {})[
            "situation_chain"
        ] = _campaign_chain(batches)
    if gh_fn is not None:
        offload_use = _offload_use(db, now, gh_fn)
        inputs.setdefault("populations", {}).setdefault("offload", {})[
            "situation_chain"
        ] = offload_use
        if offload_use["acted_on"] is None:
            inputs["errors"].append("offload use unread (lane rounds or Brain)")
        elif offload_use["outcome_open"]:
            inputs["errors"].append(
                f"offload: {offload_use['outcome_open']} judged closures GitHub did not answer about"
            )
    cite_scope = gh_fn is not None and MONITOR_CITATION_REPO in repos
    inputs["monitor_citations"] = (
        monitor_citations(gh_fn, improvements_since(now), now) if cite_scope else None
    )
    if cite_scope and inputs["monitor_citations"] is None:
        inputs["errors"].append("value-chain-monitor citations unread (merged PRs on GitHub)")
    inputs["fleet_issues"] = fleet_issues(gh_fn, now - WINDOW_DAYS * 86400, now, repos)
    if inputs["fleet_issues"] is None:
        inputs["errors"].append("fleet issue population incomplete or inaccessible")
    try:
        import range_lane_rollout  # noqa: PLC0415 - heavy (router, dispatcher); read here only

        opener = range_lane_rollout.load_opener_payload(now=now, require_fresh=False)
        opener_targets = (
            range_lane_rollout.opener_range_targets(opener, now - WINDOW_DAYS * 86400, now)
            if opener.get("readable")
            else None
        )
    except Exception:  # noqa: BLE001 - an unreadable population is unmeasured, never zero
        opener_targets = None
    if opener_targets is None:
        inputs["errors"].append("range-lane opener population unread (opener-core targets)")
    inputs["populations"][RANGE_LANE_CAPABILITY] = _range_lane_population(
        db, now, inputs["campaign_trial"], opener_targets, inputs.get("edges")
    )
    return inputs


def _registered_before(cap: Mapping[str, Any], since: int) -> bool:
    """The capability's ledger history starts before `since`: it existed for the whole window."""
    stamps = [
        int(e["timestamp"])
        for e in cap.get("event_history", [])
        if isinstance(e.get("timestamp"), (int, float))
    ]
    return bool(stamps) and min(stamps) < since


def _fixture(event: dict) -> bool:
    meta = event.get("metadata") or {}
    return (
        meta.get("verdict_provenance") == "fixture_observed"
        or meta.get("evidence_provenance") == "fixture_observed"
        or meta.get("evidence_source") == "fixture_observed"
        or meta.get("evidence_weight") == 0
    )


# TEST EVENTS IN THE LIVE LEDGER (owner decision 2026-12-21, measurement-integrity program). Tests
# that ran before the suite isolated the ledger (tests/conftest.py, 2026-12-08) wrote their
# heartbeats into the machine's live ledger, and the monitor counted them as production: on
# 2026-12-21 abcd-experiment's whole row (4 invocations, 4 successes, 4 outcomes from
# `test_new_evaluation_reports_counts_with_open_or_held_gate`), research-usage-guard 4,
# runtime-ac-checks 2 (a merge_guard test's `o/r#5`), evidence-acquisition 1 (`test-manual`). An
# event carrying a test marker is excluded from every column and counted beside the row
# (`test_events_excluded`); the ledger itself is left untouched. Unmarked bursts are not excluded:
# nothing in the event says it is a test.
TEST_MARKER_REFS = frozenset({"new-evaluation", "experiment:new-evaluation", "test-manual"})
TEST_MARKER_REPOS = frozenset({"owner/repo", "o/r"})
_TEST_MARKER_TARGET = re.compile(r"^(?:o/r|owner/repo)#\d+$")
_TEST_MARKER_PATHS = ("/T/merge-guard-", "/pytest-of-")


def is_test_marked(event: Mapping[str, Any]) -> bool:
    """True when the event's own fields say a test wrote it."""
    ref = str(event.get("ref") or "")
    if ref in TEST_MARKER_REFS or _TEST_MARKER_TARGET.match(ref):
        return True
    meta = event.get("metadata") or {}
    if not isinstance(meta, Mapping):
        return False
    if meta.get("repo") in TEST_MARKER_REPOS:
        return True
    return any(
        isinstance(value, str) and any(marker in value for marker in _TEST_MARKER_PATHS)
        for value in meta.values()
    )


def production_ledger(ledger: Mapping[str, Any]) -> dict[str, Any]:
    """The ledger with test-marked events dropped from every row's history: ONE view, so the row,
    the acted-on index and the consumer readers cannot count different populations. The ledger on
    disk is never changed (owner decision, 2026-12-21: filter in the reader)."""
    out: dict[str, Any] = {}
    for cid, cap in ledger.items():
        history = (cap or {}).get("event_history") if isinstance(cap, Mapping) else None
        if not history:
            out[cid] = cap
            continue
        kept = [e for e in history if not is_test_marked(e)]
        out[cid] = cap if len(kept) == len(history) else {**cap, "event_history": kept}
    return out


def lane_arm_invocation(event: Mapping[str, Any]) -> bool:
    """A lane hook's INVOKE arm (lane_hooks._record_arm): the lane put the capability's text into the
    agent's brief, drawn by code at a lane decision point. It is recorded through capability_propensity
    under `ref="advice:<digest>"`, the ref the generic row drops as an advisor self-report (#471), so
    until 2026-12-13 no generic row counted one: deliberate-break-verifier missed 48 in 90 days,
    runtime-ac-checks 101, testgen-lane 6, role-triage 7. A hold arm is a `match`, never counted."""
    meta = event.get("metadata") or {}
    return (
        event.get("type") == "invocation"
        and bool(meta.get("lane_hook"))
        and meta.get("arm") == "invoke"
    )


class _LedgerCount(int):
    """The ledger's generic invocation count. Every reader that replaces it assigns a plain int or
    None, so `report()` can tell, without a list of rows to keep in step, whether a row's invocation
    column is the capability's own record or the generic heartbeat count (`invocation_source`)."""


# CHAIN CONSISTENCY (2026-12-21, the measurement-integrity program's M2). A count can only shrink
# along the chain: a downstream step above its upstream one means the two columns count different
# units (runs and days, edges and runs), and their ratio means nothing.
CONSISTENCY_CHAIN = ("invocation_count", "usable", "acted_on", "outcome", "outcome_success")


def chain_violations(row: Mapping[str, Any]) -> list[str]:
    """Each adjacent pair whose downstream count exceeds its upstream one, as `usable N > invocation M`."""
    out = []
    for up, down in zip(CONSISTENCY_CHAIN, CONSISTENCY_CHAIN[1:]):
        a, b = row.get(up), row.get(down)
        if isinstance(a, int) and isinstance(b, int) and b > a:
            out.append(f"{_STEP_NAME.get(down, down)} {b} > {_STEP_NAME.get(up, up)} {a}")
    # A second reader of the same population (`primary_count`, e.g. adversarial-review's panel
    # artifacts beside the Brain's panel runs) that disagrees with the column: two readers, two units.
    primary, invoked = row.get("primary_count"), row.get("invocation_count")
    if isinstance(primary, int) and isinstance(invoked, int) and primary != invoked:
        out.append(
            f"invocation {invoked} != {row.get('primary_scope') or 'primary count'} {primary}"
        )
    return out


def violation_columns(row: Mapping[str, Any]) -> list[str]:
    """The columns `chain_violations` compared to find this row inconsistent. A later run that could
    not read one of them says nothing about the finding, so `instrument_findings` holds it."""
    out: list[str] = []
    for up, down in zip(CONSISTENCY_CHAIN, CONSISTENCY_CHAIN[1:]):
        a, b = row.get(up), row.get(down)
        if isinstance(a, int) and isinstance(b, int) and b > a:
            out += [up, down]
    primary, invoked = row.get("primary_count"), row.get("invocation_count")
    if isinstance(primary, int) and isinstance(invoked, int) and primary != invoked:
        out += ["invocation_count", "primary_count"]
    return list(dict.fromkeys(out))


_STEP_NAME = {"invocation_count": "invocation", "outcome_success": "success"}


def integrity_of(row: Mapping[str, Any]) -> str:
    """`inconsistent` (a step above its upstream), `unverifiable` (invocation is the ledger's
    generic count, never cross-checked against an own record), or `consistent`."""
    if chain_violations(row):
        return "inconsistent"
    if row.get("invocation_source") != "own_record":
        return "unverifiable"
    return "consistent"


def adversarial_panel_count(now: int, state_dir: Path | None = None) -> int | None:
    """Panel artifacts recorded in the window: adversarial-review's PRIMARY count, read beside the
    Brain's panel runs so the two readers are compared every week. An absent folder is a measured
    zero (`adversarial` creates it with the first panel); an unlistable one, or a torn record, is None.
    """
    import adversarial

    folder = (state_dir or _state_dir()) / adversarial.PANEL_ARTIFACT_DIR
    if not folder.exists():
        return 0
    n = 0
    try:
        for path in folder.glob("*.json"):
            if path.name.endswith(".followup.json"):
                continue
            stamp = json.loads(path.read_text()).get("recorded_at")
            n += _in_window(_iso_ts(stamp), now)
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return n


def _iso_ts(value: Any) -> int | None:
    if isinstance(value, (int, float)):
        return int(value)
    if not isinstance(value, str) or not value:
        return None
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


# THE INTEGRITY SECTION (the measurement-integrity program's Phase 3, 2026-12-21). Once a week, beside
# the rows: how many rows' chains are inconsistent (a step above its upstream, or two readers that
# disagree), how many rest on the ledger's generic invocation count and so cannot be checked
# (unverifiable), and how many carry no integrity verdict at all (unclassified, a row built on a path
# that skipped `integrity_of`). FYI only: it asks the owner nothing and opens nothing by itself.
#
# Its one gate is capability_improvement's hold: an `inconsistent` row is never put to the owner as
# an improvement question. Latched-gate answers: (1) what decrements the blocking count is a repair
# of the row's reader: `instrument_findings` (instrument `value-chain-monitor`) files EVERY
# inconsistent row as one agent issue (owner decision 2026-12-22; until then only the rows the hold
# kept from the owner, so 9 of 12 had no drain); (2) that runs while the hold stands, since the hold
# stops only the owner question; (3) the issues and `drainable` read this section's own
# `inconsistent_rows` of the same weekly run; (4) drained, the header prints `integrity: 0
# inconsistent, ...; blocking 0, drainable 0` (tested), and an unread section is never printed as zeros.
INTEGRITY_KINDS = ("consistent", "inconsistent", "unverifiable")


def integrity_summary(
    rows: Sequence[Mapping[str, Any]], env: Mapping[str, str] | None = None
) -> dict:
    counts = dict.fromkeys((*INTEGRITY_KINDS, "unclassified"), 0)
    inconsistent = []
    for row in rows:
        kind = row.get("integrity")
        counts[kind if kind in INTEGRITY_KINDS else "unclassified"] += 1
        if kind == "inconsistent":
            inconsistent.append(
                {
                    "capability": row["capability"],
                    "violations": chain_violations(row),
                    "columns": violation_columns(row),
                }
            )
    import instrument_findings  # noqa: PLC0415 - the drain's owner

    drains = instrument_findings.enabled(env)
    return {
        **counts,
        "rows": len(rows),
        "inconsistent_rows": inconsistent,
        # Over EVERY row, before switch_review hides any from display: a hidden row's unread step
        # must hold its finding too. `primary_count` exists only on a row with a second reader, where
        # None is a failed read; a row without the key has no such column to read.
        "unread": {
            str(row["capability"]): unread
            for row in rows
            if (
                unread := [
                    c
                    for c in (*CONSISTENCY_CHAIN, "primary_count")
                    if row.get(c) is None and (c in row or c != "primary_count")
                ]
            )
        },
        "blocking": counts["inconsistent"],
        "drainable": len(inconsistent) if drains else 0,
        "drain": (
            "instrument_findings files one agent issue per inconsistent row, closed when it reads consistent"
            if drains
            else f"none: {instrument_findings.KILL_SWITCH}=0"
        ),
        "test_events_excluded": sum(int(row.get("test_events_excluded") or 0) for row in rows),
        "under_reached": [r["capability"] for r in rows if r.get("first_break") == "under_reached"],
    }


def format_integrity(summary: Mapping[str, Any]) -> list[str]:
    lines = [
        f"  integrity: {summary['inconsistent']} inconsistent, {summary['unverifiable']} "
        f"unverifiable, {summary['unclassified']} unclassified (of {summary['rows']} rows; "
        f"{summary['consistent']} consistent); blocking {summary['blocking']}, drainable "
        f"{summary['drainable']} ({summary['drain']})",
        f"    test events excluded from every column: {summary['test_events_excluded']}; "
        f"under_reached: {len(summary['under_reached'])}"
        + (f" ({', '.join(summary['under_reached'])})" if summary["under_reached"] else ""),
    ]
    lines += [
        f"    inconsistent: {item['capability']}: {'; '.join(item['violations'])}"
        for item in summary["inconsistent_rows"]
    ]
    lines.append(
        "    unverifiable = invocation is the ledger's generic heartbeat count, with no own record "
        "to check it against; such a row is never graded under_reached"
    )
    return lines


def report(
    *,
    now: int | None = None,
    path: Path | None = None,
    env: Mapping[str, str] | None = None,
    inputs: dict[str, Any] | None = None,
    include_expired: bool = False,
) -> dict:
    """`include_expired` also measures rows retired BY THEIR EXPIRY (marked `retired_by_expiry`): the
    evidence that can bring a timed-out row back must stay readable after the timeout
    (capabilities.auto_renew_on_outcomes)."""
    now = int(time.time()) if now is None else now
    inputs = inputs or {}
    env = os.environ if env is None else env
    raw_ledger = capabilities.load_declared(path or capabilities.REG)
    # Every reader below sees the ledger WITHOUT test-marked events (`production_ledger`); only the
    # printed count of what was left out reads the raw history.
    ledger = production_ledger(raw_ledger)
    inputs = {**inputs, "populations": _ledger_populations(ledger, inputs, now)}
    if SWITCH_REVIEW_CAPABILITY in inputs["populations"]:
        _switch_review_chain(
            inputs["populations"][SWITCH_REVIEW_CAPABILITY], inputs.get("switch_questions"), now
        )
    rows = []
    for cid, cap in sorted(ledger.items()):
        retired_by_expiry = (
            include_expired
            and cap.get("status") == "retired"
            and capabilities.expiry_retirement(cap) is not None
        )
        if cap.get("status") in capabilities.NOT_LIVE_STATES and not retired_by_expiry:
            continue
        windowed = [
            e
            for e in (raw_ledger.get(cid) or {}).get("event_history", [])
            if now - WINDOW_DAYS * 86400 <= int(e.get("timestamp") or 0) <= now and not _fixture(e)
        ]
        events = [e for e in windowed if not is_test_marked(e)]
        test_events = sum(
            e.get("type") in ("invocation", "success", "outcome") for e in windowed
        ) - sum(e.get("type") in ("invocation", "success", "outcome") for e in events)
        production = [
            e
            for e in events
            if not e.get("metadata", {}).get("experiment_id")
            and (not str(e.get("ref") or "").startswith("advice:") or lane_arm_invocation(e))
        ]
        success_count = sum(e.get("type") == "success" for e in production)
        # A legacy success proves usability, but an empty count needs a declared signal.
        usable = success_count if cap.get("usable_signal") == "success" or success_count else None
        usable_reason = "no usable_signal='success' declaration or eligible success heartbeats"
        offers = sum(
            e.get("type") == "match"
            and e.get("metadata", {}).get("source") == "capability_advisor"
            and not e.get("metadata", {}).get("fact_missing")
            for e in events
        )
        own_edges = own_edges_of(inputs.get("edges"), cid)
        if cid == RANGE_LANE_CAPABILITY:
            own_edges = range_lane_edges(
                inputs.get("edges"),
                ((inputs.get("populations") or {}).get(cid) or {}).get("launch_run_ids"),
            )
        row_inputs = dict(inputs)
        if cid not in SITUATION_QUERIES and cid not in inputs.get("precondition_probes", {}):
            probes = [
                e["metadata"]
                for e in events
                if e.get("metadata", {}).get("source") == "capability_advisor"
            ]
            if probes:
                row_inputs["precondition_probes"] = {
                    **inputs.get("precondition_probes", {}),
                    cid: probes,
                }
        counts = {
            "capability": cid,
            "situation_count": situation_count(cid, row_inputs),
            "offered": offers,
            "invocation_count": _LedgerCount(
                sum(e.get("type") == "invocation" for e in production)
            ),
            "usable": usable,
            # Every class set aside from `outcome` has its own count beside it.
            **outcome_counts(cid, own_edges),
        }
        if cid == "closer-core":
            rounds = inputs.get("closer_core") or {}
            counts["invocation_count"] = rounds.get("invocation_count")
            counts["usable"] = rounds.get("usable")
            usable_reason = "closer-core round population unavailable"
            counts.update(
                inputs.get("closer_core_outcomes")
                or {
                    field: None for field in ("acted_on", *CLASS_FIELDS.values(), "outcome_success")
                }
            )
            counts["success_scope"] = "durable issue closures (PASS)"
        if cid == "local-loop":
            loop = inputs.get("local_loop")
            counts["invocation_count"] = None if loop is None else len(loop["invoked"])
            counts["usable"] = None if loop is None else len(loop["done"])
            usable_reason = "local-loop state unread"
            counts.update(
                inputs.get("local_loop_outcomes")
                or {
                    field: None for field in ("acted_on", *CLASS_FIELDS.values(), "outcome_success")
                }
            )
            counts["success_scope"] = "loop-finished PRs merged and judged durable (PASS)"
        if cid == "opener-core":
            opener = inputs.get("opener_core")
            counts["invocation_count"] = None if opener is None else len(opener["invoked"])
            counts["usable"] = None if opener is None else len(opener["usable"])
            usable_reason = "opener-core round journal unread"
            counts.update(
                inputs.get("opener_core_outcomes")
                or {
                    field: None for field in ("acted_on", *CLASS_FIELDS.values(), "outcome_success")
                }
            )
            counts["success_scope"] = (
                "started issues whose PR the closer lane took and closed durably (PASS)"
            )
        if cid == "sync-core":
            sync = inputs.get("sync_core")
            fields = ("invocation_count", "usable", "acted_on", *CLASS_FIELDS.values())
            counts.update({field: None if sync is None else sync.get(field, 0) for field in fields})
            usable_reason = "sync-core round journal unread"
            counts["outcome_success"] = None if sync is None else sync["outcome_success"]
            counts["success_scope"] = "acted-on sync PRs merged with blobs verified on main" + (
                ""
                if sync is None
                else f"; +{sync['delivered_unacted']} merged with no sync-core action, not counted"
            )
        if cid == COVERAGE_AUTOPILOT_CAPABILITY:
            rounds = inputs.get("coverage_autopilot")
            counts["invocation_count"] = None if rounds is None else len(rounds["opened"])
            counts["usable"] = None if rounds is None else len(rounds["usable"])
            usable_reason = "coverage autopilot log or state unread"
            counts.update(
                inputs.get("coverage_autopilot_outcomes")
                or {
                    field: None for field in ("acted_on", *CLASS_FIELDS.values(), "outcome_success")
                }
            )
            counts["units_covered"] = None if rounds is None else rounds["units_covered"]
            counts["success_scope"] = (
                "autopilot rounds whose testgen run merged and was judged durable (PASS)"
                + (
                    ""
                    if rounds is None
                    else f"; merged round PRs covered {rounds['units_covered']} units over "
                    f"{rounds['rounds_measured']} measured rounds"
                )
            )
        if cid == CODEMOD_CAMPAIGN_CAPABILITY:
            # The paired trial's own counts: detected campaigns (offered to the trial) and
            # dispatched campaigns (invocations), plus detector liveness (`screen_runs`).
            trial = inputs.get("campaign_trial")
            counts["offered"] = None if trial is None else trial["detected"]
            counts["invocation_count"] = None if trial is None else trial["dispatched"]
            counts["screen_runs"] = None if trial is None else trial.get("screen_runs")
            # Usable: a range-arm member whose launched run pushed a branch (2026-12-13). The
            # campaign's result is a per-repo PR; a launch alone is not yet a result.
            counts["usable"] = None if trial is None else trial.get("pushed")
            counts["usable_scope"] = "range-arm members whose launched run pushed a branch"
            usable_reason = "codemod-campaign trial launch record or run_pushes unread (Brain)"
            split = _codemod_campaigns(inputs)
            if split is not None and split[1]:
                import campaign_trial

                counts["demand_before_surface"] = split[1]
                counts["surface_live"] = time.strftime(
                    "%Y-%m-%d", time.gmtime(campaign_trial.TRIAL_START_TS)
                )
            if (
                trial is not None
                and trial.get("screen_runs") == 0
                and trial.get("detected", 0) == 0
            ):
                counts["detector_blocker"] = "no_screen"
        if cid in ISSUE_PREPARER_SITUATIONS:
            reach = _issue_preparer_split(cid, inputs)
            if reach is not None and reach[2]:
                counts["demand_never_started"] = reach[2]
            if reach is not None and reach[1]:
                counts["demand_before_surface"] = reach[1]
                counts["demand_before_surface_basis"] = "closed"
                counts["surface_live"] = time.strftime(
                    "%Y-%m-%d", time.gmtime(ISSUE_PREPARER_SURFACE_LIVE[cid])
                )
        if cid == FEATURE_SCAN_CAPABILITY:
            counts.update(_feature_scan_counts(inputs.get("new_modules")))
            counts.update(_registration_gap(ledger, now))
            usable_reason = "new-module check chain unread (GitHub)"
        if cid == DOCS_DRIFT_CAPABILITY:
            # Invocations stay the ledger's (Maint 87 runs ingested from GitHub); the rest of the
            # chain is the repair issues' own, read from GitHub (docs_drift_chain).
            chain = inputs.get("docs_drift")
            counts["usable"] = None if chain is None else chain["filed"]
            usable_reason = "docs-drift chain unread (GitHub)"
            fields = ("acted_on", *CLASS_FIELDS.values(), "outcome_success")
            counts.update({f: None if chain is None else chain.get(f, 0) for f in fields})
            counts["success_scope"] = "Maint 87 repair issues closed by a merged linked PR"
        if cid == ADVERSARIAL_CAPABILITY and "adversarial_followups" in inputs:
            chain = inputs["adversarial_followups"]
            if "adversarial_panels" in inputs:
                counts["primary_count"] = inputs["adversarial_panels"]
                counts["primary_scope"] = "panel artifacts"
            # The generic counts this replaces stay beside the row, as the invocation column's do.
            generic_acted, generic_success = counts.get("acted_on"), counts.get("outcome_success")
            counts.update(chain)
            counts["acted_on_scope"] = (
                f"follow-ups of BLOCKED panels closed by a merged fix PR, of "
                f"{chain['followups_filed']} filed; generic acted_on {generic_acted}, not counted"
            )
            counts["success_scope"] = (
                "fix PRs judged durable"
                + (
                    f"; {chain['outcome_unrecorded']} fixes with no Brain run, not judged"
                    if chain.get("outcome_unrecorded")
                    else ""
                )
                + f"; generic success {generic_success}, not counted"
            )
        if cid == ROUTE_WEIGHTS_EXPORT_CAPABILITY:
            # Route-weights-export's own records are invocation and success events in the ledger.
            # demand (situations), acted_on, outcome, and outcome_success have no own records
            # from the capability itself, so leave as None. The previous reader used
            # policy_switches (Brain records of downstream policy actions), which counted PRs,
            # a different unit from the ledger's run-based invocation/usable counts, causing
            # acted_on 142 > usable 64. Removing the custom reader fixes the unit mismatch:
            # invocation (runs) -> usable (successful runs) are both from its own ledger records.
            counts["demand"] = None
            counts["acted_on"] = None
            counts["outcome"] = None
            counts["outcome_success"] = None
        if cid in CONSUMER_ACT_SCOPES:
            counts.update(consumer_act_counts(cid, inputs, cap, now))
            counts["acted_on_scope"] = CONSUMER_ACT_SCOPES[cid]
            counts["success_scope"] = CONSUMER_SUCCESS_SCOPES[cid]
        if cid == COMPARATIVE_TILT_CAPABILITY:
            tilt = _comparative_tilt_counts(inputs.get("comparative_tilt_runs"))
            counts["invocation_count"] = tilt["invocation_count"]
            counts["usable"] = tilt["usable"]
            usable_reason = "comparative-tilt runs unread from Brain"
            counts.update(
                {
                    field: tilt[field]
                    for field in ("acted_on", *CLASS_FIELDS.values(), "outcome_success")
                }
            )
            counts["success_scope"] = (
                "router-chosen local implement starts drawn with the tilt, merged and judged durable"
            )
        if cid == REVIEW_OUTCOMES_CAPABILITY:
            chain = inputs.get("review_outcomes")
            fields = (
                "invocation_count",
                "usable",
                "acted_on",
                *CLASS_FIELDS.values(),
                "outcome_success",
                "outcome_ungraded",
            )
            counts.update({f: None if chain is None else chain.get(f, 0) for f in fields})
            usable_reason = "lane-judge runs unread from Brain"
            counts["success_scope"] = (
                "judge runs picked from graded review weights, then graded PASS"
            )
        population = (inputs.get("populations") or {}).get(cid)
        if cid == PROPENSITY_CAPABILITY and population is not None:
            counts.update(population["consult_outcomes"])
        if population is not None and "invocation_count" in population:
            # The executed path's own per-run record replaces the ledger's invocation events
            # (repo-playbook, 2026-12-12); the ledger count stays beside it, not counted.
            ledger_invocations = counts["invocation_count"]
            counts["invocation_count"] = population["invocation_count"]
            counts["invocation_scope"] = (
                f"{population.get('invocation_scope') or 'from the population record'}; "
                f"ledger invocation events {ledger_invocations}, not counted"
            )
        if population is not None and "usable" in population:
            generic_usable = counts["usable"]
            counts["usable"] = population["usable"]
            usable_reason = population.get("usable_reason") or "usable population unread"
            if population.get("usable_scope"):
                counts["usable_scope"] = population["usable_scope"]
            if cid == ABCD_CAPABILITY:  # the replaced generic count stays beside the row
                counts["usable_scope"] = (
                    f"{counts.get('usable_scope') or 'from the population record'}; "
                    f"generic usable {generic_usable}, not counted"
                )
        if population is not None and "actionable" in population:
            counts["actionable"] = population["actionable"]
        chain = (population or {}).get("situation_chain")
        if isinstance(chain, Mapping):
            # The whole row in its population's situation; what the generic counts held beside it.
            counts["scope_note"] = (
                f"ledger invocations on all surfaces {counts['invocation_count']}, Brain acted_on "
                f"{counts['acted_on']} and success {counts['outcome_success']} from other consumers, "
                "not counted here"
            )
            counts.update(chain)
        if population and population.get("demand_unknown"):
            counts["demand_unknown"] = population["demand_unknown"]
        for field in (
            "demand_scope",
            "demand_unknown_label",
            "demand_before_surface",
            "demand_before_surface_basis",
            "surface_live",
        ):
            if population and population.get(field):
                counts[field] = population[field]
        if population and isinstance(population.get("judge_history"), Mapping):
            counts["judge_history"] = dict(
                population["judge_history"]
            )  # FYI beside the row, never counted
        if population and isinstance(population.get("d4_history"), Mapping):
            counts["d4_history"] = dict(population["d4_history"])  # FYI, never counted
        if counts["usable"] is None:
            counts["usable_reason"] = usable_reason
        if test_events:
            counts["test_events_excluded"] = test_events
        dependencies = set(INPUT_FLAGS.get(cid, ())) | set(cap.get("input_flags", []))

        # Declared defaults can be grouped by caller (module/orchestrate/commands).
        # They identify dependencies; only an observed disabled environment value
        # below establishes input_off, so missing inputs remain unknown.
        def default_off_flags(defaults: Mapping[str, Any]) -> set[str]:
            flags: set[str] = set()
            for flag, value in defaults.items():
                if isinstance(value, Mapping):
                    flags.update(default_off_flags(value))
                elif flag.startswith("ORCH_") and str(value).lower() in {"0", "false"}:
                    flags.add(flag)
            return flags

        dependencies.update(default_off_flags(cap.get("flags_defaults", {})))
        off = [flag for flag in sorted(dependencies) if _flag_is_off(flag, env.get(flag))]
        counts["input_off"] = ["input_off:" + flag for flag in off]
        inv = counts["invocation_count"]
        if isinstance(inv, _LedgerCount):
            counts["invocation_source"] = "ledger"
            counts["invocation_count"] = 0 + inv  # plain int, not the ledger sentinel type
        else:
            counts["invocation_source"] = "own_record"
        counts["integrity"] = integrity_of(counts)
        counts["coverage_basis"] = (
            "since_live"
            if counts.get("surface_live")
            else "window" if _registered_before(cap, now - WINDOW_DAYS * 86400) else None
        )
        counts["first_break"] = first_break(counts)
        if retired_by_expiry:
            counts["retired_by_expiry"] = True
        rows.append(counts)
    # The monitor's own row (2026-12-10). Its situation is every live capability row it must grade,
    # counted from the ledger it reads; usable is a row it could grade (a first break, not
    # `unmeasured`), itself excluded. Measured after the other rows, from this report's own grading.
    for row in rows:
        population = (inputs.get("populations") or {}).get(row["capability"]) or {}
        if row["capability"] in OBSERVER_ARTIFACTS and "demand" not in population:
            # Every live row, the observer's own included; a row its artifact judged that has since
            # left the live set is not counted (usable never exceeds the population).
            row["situation_count"] = len(rows)
            usable = row.get("usable")
            if isinstance(usable, int):
                row["usable"] = min(usable, len(rows))
            row["integrity"] = integrity_of(row)
            row["first_break"] = first_break(row)
    own = next((r for r in rows if r["capability"] == CAPABILITY_ID), None)
    if own is not None:
        others = [r for r in rows if r is not own]
        own["situation_count"] = len(others)
        own["usable"] = sum(r["first_break"] is not None for r in others)
        own["usable_scope"] = "live capability rows graded to a first break"
        own.pop("usable_reason", None)
        if "monitor_citations" in inputs:
            graded = monitor_citation_chain(
                inputs["monitor_citations"],
                others,
                tests_passed(ledger, improvements_since(now), now),
                now - WINDOW_DAYS * 86400,
            )
            own.update(graded)
            names: list[str] = sorted(graded.get("improved") or {})
            own["success_scope"] = (
                "capabilities changed and then better: a merged PR that quoted a row and touched no "
                "instrument, whose row's break has since moved later, or a held test passed; improved:"
                f" {', '.join(names) or 'none'}"
                + (
                    f"; {own['citations_unread']} with files unread, not counted"
                    if own.get("citations_unread")
                    else ""
                )
            )
        own["integrity"] = integrity_of(own)
        own["first_break"] = first_break(own)
    return {
        "generated_at": now,
        "window_days": WINDOW_DAYS,
        "total": len(rows),
        "rows": rows,
        "integrity": integrity_summary(rows, env),
        "errors": inputs.get("errors", []),
        # The whole read failed (a locked Brain): these rows are ledger fallbacks, never verdicts.
        "inputs_unread": bool(inputs.get("collection_failed")),
        "population": "all live ledger rows; fleet issue creations in 90 days, current open issues, persisted verifier disagreements; independent probes/rail inputs when supplied; acted-on edges' outcomes read from `outcomes` at report time",
    }


def format_lines(section: dict) -> list[str]:
    lines = ["## Capability value chain", ""]
    if isinstance(section.get("integrity"), Mapping):
        lines += format_integrity(section["integrity"]) + [""]
    for row in section["rows"]:
        demand = (
            "demand unmeasured"
            if row["situation_count"] is None
            else f"demand {row['situation_count']}"
            + (f" ({row['demand_scope']})" if row.get("demand_scope") else "")
            + (
                f" (at least; {row['demand_unknown']} "
                f"{row.get('demand_unknown_label') or 'unread'})"
                if row.get("demand_unknown")
                else ""
            )
            + (
                f" (+{row['demand_before_surface']} "
                f"{row.get('demand_before_surface_basis') or 'filed'} before its surface went live "
                f"{row['surface_live']}, never offerable)"
                if row.get("demand_before_surface")
                else ""
            )
            + (
                f" (+{row['demand_never_started']} paused or machine-written issues, never started)"
                if row.get("demand_never_started")
                else ""
            )
        )
        first = row["first_break"] or (
            f"unmeasured ({UNMEASURED_REASONS[row['capability']]})"
            if row["capability"] in UNMEASURED_REASONS
            else "unmeasured"
        )
        success_scope = f" ({row['success_scope']})" if row.get("success_scope") else ""
        usable = row["usable"]
        if usable is None:
            reason = row.get("usable_reason")
            usable = f"unmeasured ({reason})" if reason else "unmeasured"
        elif row.get("usable_scope"):
            usable = f"{usable} ({row['usable_scope']})"

        def aside(step: str) -> str:
            parts = [
                f"+{row[f]} {label}" for s, f, label, _ in SET_ASIDE if s == step and row.get(f)
            ]
            return f" ({', '.join(parts)})" if parts else ""

        blocker = f"; blocker {row['detector_blocker']}" if row.get("detector_blocker") else ""
        invocation = row["invocation_count"]
        if row.get("invocation_scope"):
            invocation = f"{invocation} ({row['invocation_scope']})"
        if "primary_count" in row:
            primary = row["primary_count"]
            invocation = (
                f"{invocation} [{row.get('primary_scope') or 'primary count'} "
                f"{'unread' if primary is None else primary}]"
            )
        lines.append(
            f"  {row['capability']}: {demand}; invocation {invocation}; usable {usable}; "
            f"acted_on {row['acted_on']}{aside('acted_on')}"
            + (f" ({row['acted_on_scope']})" if row.get("acted_on_scope") else "")
            + "; "
            f"outcome {row['outcome']}{aside('outcome')}; success {row.get('outcome_success')}{success_scope}; "
            f"first_break {first}"
            + ("; " + ", ".join(row["input_off"]) if row["input_off"] else "")
            + blocker
            + (f" ({row['scope_note']})" if row.get("scope_note") else "")
            + (
                f"; test events excluded {row['test_events_excluded']}"
                if row.get("test_events_excluded")
                else ""
            )
        )
        if isinstance(row.get("judge_history"), Mapping):
            lines.append(f"    {format_judge_history(row['judge_history'])}")
        if isinstance(row.get("d4_history"), Mapping):
            lines.append(f"    {format_d4_history(row['d4_history'])}")
    # One legend line per label that appears, so a count is never printed without its meaning.
    lines.extend(
        f"  `{label}`: {meaning}"
        for _, f, label, meaning in SET_ASIDE
        if any(row.get(f) for row in section["rows"])
    )
    lines.extend(f"  evidence UNKNOWN: {e}" for e in section.get("errors", []))
    return lines + [""]


def _synthesis_promotion_usable_fixture() -> bool:
    """Synthesis usability from ledger events and from readable promotion records."""
    capability = "synthesis-promotion"
    now = 1791183600
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "capabilities.json"
        _register_capability(capability, {"status": "wired"}, path)
        _capability_heartbeat(capability, "invocation", timestamp=now, path=path)
        row = next(
            r
            for r in report(now=now, path=path, env={}, inputs={})["rows"]
            if r["capability"] == capability
        )
        assert (row["invocation_count"], row["usable"]) == (1, 0), row
        _capability_heartbeat(capability, "success", timestamp=now, path=path)
        row = next(
            r
            for r in report(now=now, path=path, env={}, inputs={})["rows"]
            if r["capability"] == capability
        )
        assert row["usable"] == 1, row

        exp = Path(tmp) / "experiment"
        exp.mkdir()
        (exp / "meta.json").write_text(json.dumps({"launched_ts": now}))
        (exp / "eval-maps.json").write_text("{}")
        state_path = exp / f"{capability}.json"
        state_path.write_text(json.dumps({"delivery_phase": "candidate_ready"}))
        measured = _synthesis_population(now, Path(tmp))
        assert (measured["demand"], measured["situation_chain"]["invocation_count"]) == (1, 1)
        assert measured["usable"] == 1
        state_path.unlink()
        state_path.symlink_to(state_path.name)
        unread = _synthesis_population(now, Path(tmp))
        assert unread["demand"] == 1
        assert unread["situation_chain"]["invocation_count"] is None
        assert unread["usable"] is None
    return True


def _coverage_autopilot_fixture() -> bool:
    """coverage-testgen-trigger over autopilot log and state lines: a repo read below target with no
    round is a situation, a round never dispatched is not usable, a traceback line and an
    out-of-window round are nothing, and an unread log is unmeasured while an empty one is zero."""
    now = int(datetime(2026, 12, 6, tzinfo=timezone.utc).timestamp())

    def at(seconds_ago: int) -> str:
        return datetime.fromtimestamp(now - seconds_ago, timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%S%z"
        )

    lines = [
        f"{at(WINDOW_DAYS * 86400 + 60)} [Old] opened issue #1: https://github.com/o/Old/issues/1",
        f"{at(900)} fleet watch: [Ready] episode opened (below); main reads 89.1%",
        f"{at(800)} [Alpha] opened issue #10 (lane B, 2 target(s), 60 units): "
        "https://github.com/o/Alpha/issues/10",
        f'{at(790)} [Alpha] dispatched o/Alpha#10: {{"pid": 1, "run_id": "o__Alpha_10-co',
        '  File "<string>", line 1, in <module>',
        f"{at(700)} [Beta] opened issue #20: https://github.com/o/Beta/issues/20",
        f"{at(600)} [Alpha#B] round 1 outcome: 1 merged PR(s) covered 50 of 60 chunk units",
        f"{at(590)} [Beta] round 2 outcome: 0 merged PR(s) covered 0 of 9 chunk units",
        f"{at(500)} [Alpha] at target: 90.5% (three consecutive heads) -- no further round",
    ]
    with tempfile.TemporaryDirectory() as tmp:
        log, state = Path(tmp) / COVERAGE_AUTOPILOT_LOG, Path(tmp) / COVERAGE_AUTOPILOT_STATE
        log.write_text("\n".join(lines) + "\n")
        state.write_text(json.dumps({"fleet_watch": {"repos": {"o/Delta": {"below_since": 1.0}}}}))
        got = _coverage_autopilot_rounds(now, log, state)
        assert got == {
            "demand": 3,  # Ready (reading), Alpha (back at target), Delta (below now)
            "opened": {"o/Alpha#10": now - 800, "o/Beta#20": now - 700},
            "usable": ["o/Alpha#10"],
            "units_covered": 50,
            "rounds_measured": 1,
        }, got
        assert situation_count(COVERAGE_AUTOPILOT_CAPABILITY, {"coverage_autopilot": got}) == 3
        log.write_text("")
        empty = _coverage_autopilot_rounds(now, log, state)
        assert empty is not None and (empty["demand"], len(empty["opened"])) == (1, 0), empty
        assert _coverage_autopilot_rounds(now, Path(tmp) / "missing.log", state) is None
    assert situation_count(COVERAGE_AUTOPILOT_CAPABILITY, {"coverage_autopilot": None}) is None
    return True


def _confirmed_launch_fixture() -> bool:
    """Range-lane edges alone are not launches; trial launch ids or post-spawn Brain rows are."""
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "fixture.db"
        with sqlite3.connect(db) as con:
            con.executescript(
                "CREATE TABLE runs(run_id TEXT PRIMARY KEY);"
                "CREATE TABLE run_pushes(run_id TEXT, status TEXT, branches_json TEXT);"
                "CREATE TABLE completion_events("
                "run_id TEXT, producer TEXT, event_type TEXT, phase TEXT);"
                "CREATE TABLE costs(run_id TEXT);"
                "CREATE TABLE execution_traces(run_id TEXT);"
                "CREATE TABLE execution_attempts("
                "run_id TEXT, status TEXT, fallback_reason TEXT);"
                "CREATE TABLE outcomes(run_id TEXT);"
                "INSERT INTO runs VALUES ('edge-only');"
                "INSERT INTO runs VALUES ('completed-only');"
                "INSERT INTO execution_attempts VALUES ('edge-only', 'started', NULL);"
                "INSERT INTO execution_attempts VALUES ("
                "'edge-only', 'failed', 'profile_process_start_failed');"
                "INSERT INTO outcomes VALUES ('edge-only');"
            )
        assert _confirmed_launch_run_ids(db, ["edge-only"], trial_launch_ids=set()) == []
        with sqlite3.connect(db) as con:
            con.execute("INSERT INTO costs VALUES ('edge-only')")
            con.execute(
                "INSERT INTO completion_events VALUES ("
                "'completed-only', 'ledger_reconcile', 'completion', 'execution')"
            )
        assert _confirmed_launch_run_ids(
            db, ["edge-only", "completed-only"], trial_launch_ids=set()
        ) == ["completed-only", "edge-only"]
        assert _confirmed_launch_run_ids(db, ["trial-named"], trial_launch_ids={"trial-named"}) == [
            "trial-named"
        ]
        assert (
            _confirmed_launch_run_ids(
                Path(td) / "missing.db", ["edge-only"], trial_launch_ids=set()
            )
            is None
        )
    return True


def _issue_preparer_surface_fixture() -> bool:
    """An epic-sized issue closed before the opener:start hook went live is never demand; one closed
    after it, one still open and one whose close time is unreadable are (2026-12-20)."""
    live = ISSUE_PREPARER_SURFACE_LIVE["epic-decomposition"]
    tasks = "\n".join(f"- [ ] step {n}" for n in range(12))

    def epic(closed: str | None) -> dict[str, Any]:
        return {"title": "t", "body": f"## Tasks\n{tasks}\n", "closedAt": closed, "in_window": True}

    def iso(ts: int) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))

    issues = [epic(iso(live - 60)), epic(iso(live + 60)), epic(None), epic("unreadable")]
    inputs = {"fleet_issues": issues}
    assert _issue_preparer_split("epic-decomposition", inputs) == (3, 1, 0)
    assert situation_count("epic-decomposition", inputs) == 3
    assert _issue_preparer_split("epic-decomposition", {"fleet_issues": None}) is None
    return True


def _research_usage_guard_fixture() -> bool:
    """research-usage-guard: each decision kind in-window, ts=0 backfills and stale rows excluded."""
    import research_usage_guard  # noqa: PLC0415

    now = 1_800_000_000
    since = now - WINDOW_DAYS * 86400
    in_window = now - 3600
    old = now - (WINDOW_DAYS + 5) * 86400
    rows = [
        ("opp-admitted-done", in_window, "admitted", "completed"),
        ("opp-admitted-fail", in_window, "admitted", "failed"),
        ("opp-admitted-open", in_window, "admitted", "dispatching"),
        ("opp-dup", in_window, "duplicate", "duplicate"),
        ("opp-deferred", in_window, "deferred", "deferred"),
        ("opp-anomaly", in_window, "blocked_by_anomaly", "blocked_by_anomaly"),
        ("opp-limit", in_window, "blocked_by_limit", "blocked_by_limit"),
        ("opp-admitted-unknown", in_window, "admitted", "unknown"),
        (
            "opp-missing-spec",
            in_window,
            "missing-spec-objective-only",
            "missing-spec-objective-only",
        ),
        ("opp-stale", old, "admitted", "completed"),
        ("opp-backfill", 0, "admitted", "missing-spec-objective-only"),
    ]
    with sqlite3.connect(":memory:") as con:
        research_usage_guard.ensure_schema(con)
        for opp_id, ts, decision, terminal in rows:
            con.execute(
                "INSERT INTO research_usage_opportunities "
                "(opportunity_id,ts,exp_id,repo,subject,signature,decision,"
                "estimated_prompt_bytes,estimated_prompt_tokens,evaluator_count,"
                "is_manual,is_missing_spec,terminal_outcome) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    opp_id,
                    ts,
                    "exp",
                    "owner/repo",
                    "subj",
                    opp_id,
                    decision,
                    0,
                    0,
                    0,
                    0,
                    int(ts == 0),
                    terminal,
                ),
            )
        con.commit()
        got = _research_usage_guard_population(con, since, now)
        assert got["demand"] == 5 and got["usable"] == 5, got
        chain = got["situation_chain"]
        assert (
            chain["acted_on"],
            chain["outcome"],
            chain["outcome_open"],
            chain["outcome_no_merge"],
            chain["outcome_success"],
        ) == (5, 4, 0, 1, 4), chain
        for field in CLASS_FIELDS.values():
            if field not in ("outcome", "outcome_open", "outcome_no_merge"):
                assert chain[field] == 0, (field, chain)
        for opp_id, want in (
            ("opp-admitted-unknown", (0, 0, 0, 0, 0, 0, 0)),
            ("opp-missing-spec", (1, 1, 1, 1, 0, 0, 1)),
            ("opp-admitted-open", (0, 0, 0, 0, 0, 0, 0)),
            ("opp-deferred", (1, 1, 1, 0, 0, 1, 0)),
        ):
            con.execute(
                "UPDATE research_usage_opportunities SET ts = CASE opportunity_id "
                "WHEN ? THEN ? ELSE 0 END",
                (opp_id, in_window),
            )
            one = _research_usage_guard_population(con, since, now)
            c = one["situation_chain"]
            got_one = (
                one["demand"],
                one["usable"],
                c["acted_on"],
                c["outcome"],
                c["outcome_open"],
                c["outcome_no_merge"],
                c["outcome_success"],
            )
            assert got_one == want, (opp_id, one)
        con.rollback()
        assert _brain_populations(con, since, now)[RESEARCH_USAGE_GUARD_CAPABILITY] == got
        assert (
            situation_count(
                RESEARCH_USAGE_GUARD_CAPABILITY,
                {"populations": {RESEARCH_USAGE_GUARD_CAPABILITY: got}},
            )
            == 5
        )
        unreadable = sqlite3.connect(":memory:")
        unread = _research_usage_guard_unreadable()
        assert _research_usage_guard_population(unreadable, since, now) == unread
        for field in ("demand", "usable"):
            assert unread[field] is None
        for field in ("acted_on", *CLASS_FIELDS.values(), "outcome_success"):
            assert unread["situation_chain"][field] is None
        broken = sqlite3.connect(":memory:")
        broken.execute("CREATE TABLE research_usage_opportunities (ts INTEGER)")
        broken.execute("INSERT INTO research_usage_opportunities VALUES (1)")
        assert _research_usage_guard_population(broken, since, now) == unread
        assert _unread_brain_population(RESEARCH_USAGE_GUARD_CAPABILITY) == unread
    return True


def _research_usage_guard_brain_reader_wiring_fixture() -> bool:
    """Without BRAIN_READERS wiring, _brain_populations must not measure this capability."""
    import research_usage_guard  # noqa: PLC0415

    now = 1_800_000_000
    since = now - WINDOW_DAYS * 86400
    in_window = now - 3600
    with sqlite3.connect(":memory:") as con:
        research_usage_guard.ensure_schema(con)
        for opp_id, decision in (("w-one", "deferred"), ("w-two", "duplicate")):
            con.execute(
                "INSERT INTO research_usage_opportunities "
                "(opportunity_id,ts,exp_id,repo,subject,signature,decision,"
                "estimated_prompt_bytes,estimated_prompt_tokens,evaluator_count,"
                "is_manual,is_missing_spec,terminal_outcome) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    opp_id,
                    in_window,
                    "exp",
                    "owner/repo",
                    "subj",
                    opp_id,
                    decision,
                    0,
                    0,
                    0,
                    0,
                    0,
                    decision,
                ),
            )
        con.commit()
        assert _brain_populations(con, since, now)[RESEARCH_USAGE_GUARD_CAPABILITY]["demand"] == 2
        saved = BRAIN_READERS.pop(RESEARCH_USAGE_GUARD_CAPABILITY)
        try:
            populations = _brain_populations(con, since, now)
            assert RESEARCH_USAGE_GUARD_CAPABILITY not in populations
        finally:
            BRAIN_READERS[RESEARCH_USAGE_GUARD_CAPABILITY] = saved
        assert _brain_populations(con, since, now)[RESEARCH_USAGE_GUARD_CAPABILITY]["demand"] == 2
    return True


def _propensity_value_chain_fixture() -> None:
    """The ranking's row as it read while live: retired on 2026-12-23, its reader is kept for a restore."""
    from unittest.mock import patch

    declared = {
        k: v for k, v in capabilities.DECLARED_RETIREMENTS.items() if k != PROPENSITY_CAPABILITY
    }
    with patch.dict(capabilities.DECLARED_RETIREMENTS, declared, clear=True):
        _propensity_value_chain_fixture_live()


def _propensity_value_chain_fixture_live() -> None:
    from unittest.mock import patch

    import capability_advisor
    import capability_propensity

    now = 1_800_000_000
    first, second = "first", "second"
    surface = "propensity-fixture"
    fields = ("situation_count", "usable", "acted_on", "outcome", "outcome_success")
    with tempfile.TemporaryDirectory() as td:
        ledger = Path(td) / "capabilities.json"
        db = Path(td) / "brain.db"
        ids = (PROPENSITY_CAPABILITY, first, second)
        capabilities.save({cid: capabilities._blank_capability(cid) for cid in ids}, ledger)

        def read(db_path: Path) -> dict:
            section = report(now=now, path=ledger, inputs={"delivery_db": db_path})
            return next(
                row for row in section["rows"] if row["capability"] == PROPENSITY_CAPABILITY
            )

        with patch.object(capabilities, "_now", return_value=now - 60):
            # A legacy offer lacks both observed orders, even when asked about a real capability.
            capability_advisor._record_matches(
                {"task": "legacy", "capabilities": [{"capability_id": first}]}, path=ledger
            )
        old = read(db)
        assert all(old[field] is None for field in fields), old

        bindings = {surface: {first: "reason", second: "reason"}, "single": {first: "reason"}}
        with (
            patch.object(capabilities, "_now", return_value=now - 30),
            patch.dict(capability_advisor.SURFACE_BINDINGS, bindings),
            patch.object(
                capability_propensity, "rank", side_effect=lambda entries, **_: entries[::-1]
            ),
        ):
            capability_advisor.advise("zzqx one", surface="single", path=ledger)
            zero = read(db)
            offers = [
                capability_advisor.advise(task, surface=surface, path=ledger)["experiment_id"]
                for task in ("add tests for retries", "zzqx broken", "zzqx wrong", "zzqx pending")
            ]
            # Repeating the same advice does not add another consult record.
            capability_advisor.advise("add tests for retries", surface=surface, path=ledger)

        with (
            patch.object(capabilities, "_now", return_value=now - 30),
            patch.dict(capability_advisor.SURFACE_BINDINGS, bindings),
            patch.object(capability_propensity, "rank", side_effect=lambda entries, **_: entries),
        ):
            unchanged = capability_advisor.advise("zzqx unchanged", surface=surface, path=ledger)

        no_triggers = read(db)
        with patch.object(capabilities, "_now", return_value=now - 10):
            # Trigger on unchanged order (`o/r#1`, durable PASS) must not count as acted_on,
            # outcome, or outcome_success because ranking did not change the top candidate.
            for ref, cid, target in zip(
                offers + [unchanged["experiment_id"]],
                (second, second, first, second, first),
                ("o/r#1", "o/r#2", "o/r#1", "o/r#3", "o/r#1"),
                strict=True,
            ):
                assert capability_propensity.record_trigger(
                    cid, ref, deliverable=target, path=ledger
                )

        with closing(sqlite3.connect(db)) as con, con:
            con.executescript(
                "CREATE TABLE runs(run_id, target, ts);"
                "CREATE TABLE outcomes(run_id, adjudicated_verdict, verifier_verdict, "
                "durability, merged, failure_class);"
                "INSERT INTO runs VALUES ('a','O/R#1',1), ('b','o/r#2',2), ('p','o/r#3',3);"
                "INSERT INTO outcomes VALUES ('a','PASS',NULL,'durable',1,NULL), "
                "('b','PASS',NULL,'broke_later',1,NULL), ('p','PASS',NULL,'pending',1,NULL);"
            )
        row = read(db)
        assert row["situation_count"] == 5, row
        usable = row["usable"]
        assert usable == 4, f"propensity changed-top consults: expected 4, got {usable}"
        assert all(zero[field] == 0 for field in fields), zero
        assert no_triggers["situation_count"] == 5 and no_triggers["acted_on"] == 0, no_triggers
        assert (row["acted_on"], row["outcome"], row["outcome_success"]) == (3, 2, 1), row
        assert any(
            "capability-propensity:" in line and "usable 4" in line and "acted_on 3" in line
            for line in format_lines({"rows": [row]})
        ), row
        unread = read(db.with_name("missing.db"))
        assert unread["acted_on"] == 3 and unread["outcome"] is unread["outcome_success"] is None

        # A non-PR trigger lacking a deliverable must not poison joined PR outcomes to None,
        # while a population whose only acted-on trigger lacks a deliverable stays unknown (None).
        with (
            patch.object(capabilities, "_now", return_value=now - 20),
            patch.dict(capability_advisor.SURFACE_BINDINGS, bindings),
            patch.object(
                capability_propensity, "rank", side_effect=lambda entries, **_: entries[::-1]
            ),
        ):
            non_pr = capability_advisor.advise("zzqx non-pr", surface=surface, path=ledger)[
                "experiment_id"
            ]
        with patch.object(capabilities, "_now", return_value=now - 5):
            assert capability_propensity.record_trigger(second, non_pr, path=ledger)
        mixed = read(db)
        assert (
            mixed["situation_count"],
            mixed["usable"],
            mixed["acted_on"],
            mixed["outcome"],
            mixed["outcome_success"],
        ) == (6, 5, 4, 2, 1), mixed

        no_deliv_ledger = Path(td) / "no_deliv.json"
        capabilities.save(
            {cid: capabilities._blank_capability(cid) for cid in ids}, no_deliv_ledger
        )
        with (
            patch.object(capabilities, "_now", return_value=now - 20),
            patch.dict(capability_advisor.SURFACE_BINDINGS, bindings),
            patch.object(
                capability_propensity, "rank", side_effect=lambda entries, **_: entries[::-1]
            ),
        ):
            only_non_pr = capability_advisor.advise(
                "zzqx only-non-pr", surface=surface, path=no_deliv_ledger
            )["experiment_id"]
        with patch.object(capabilities, "_now", return_value=now - 5):
            assert capability_propensity.record_trigger(second, only_non_pr, path=no_deliv_ledger)
        only_row = next(
            r
            for r in report(now=now, path=no_deliv_ledger, inputs={"delivery_db": db})["rows"]
            if r["capability"] == PROPENSITY_CAPABILITY
        )
        assert (
            only_row["situation_count"],
            only_row["usable"],
            only_row["acted_on"],
            only_row["outcome"],
            only_row["outcome_success"],
        ) == (1, 1, 1, None, None), only_row


def recurrence_fixture() -> bool:
    assert _research_usage_guard_fixture()
    assert _research_usage_guard_brain_reader_wiring_fixture()
    _propensity_value_chain_fixture()
    assert _confirmed_launch_fixture()
    assert situation_count("closer-core", {"closer_core": {"demand": 3}}) == 3
    assert situation_count("closer-core", {}) is None
    # local-loop: GitHub's labelled PRs, plus a handed-off PR the loop ran (label removed); unread is None
    loop = {"invoked": ["o/r#1", "o/r#3"], "done": ["o/r#1"]}
    assert (
        situation_count("local-loop", {"local_loop_prs": ["o/r#1", "o/r#2"], "local_loop": loop})
        == 3
    )
    assert situation_count("local-loop", {"local_loop_prs": [], "local_loop": None}) == 0
    assert situation_count("local-loop", {"local_loop": loop}) is None
    closed_unmerged: dict[str, Any] = {
        "run_id": "keepalive:o/r#1:vibe",
        "adjudicated_verdict": "PASS",
        "verifier_verdict": None,
        "durability": "abandoned",
        "merged": 0,
        "failure_class": None,
    }
    counted = _classified_outcomes([closed_unmerged])
    assert (counted["acted_on"], counted["outcome"], counted["outcome_success"]) == (1, 1, 0)
    # opener-core / sync-core: an unread journal is None, a read one with nothing in it is a real zero
    assert situation_count("opener-core", {}) is None
    assert situation_count("opener-core", {"opener_core": {"demand": [], "invoked": []}}) == 0
    assert situation_count("opener-core", {"opener_core": {"demand": ["o/r#1", "o/r#2"]}}) == 2
    assert situation_count("sync-core", {"sync_core": None}) is None
    assert situation_count("sync-core", {"sync_core": {"demand": 0}}) == 0
    assert _coverage_autopilot_fixture()
    assert _issue_preparer_surface_fixture()
    # comparative-tilt: unread Brain is None; tilted local implement runs count through durable
    assert situation_count(COMPARATIVE_TILT_CAPABILITY, {}) is None
    tilt_fixture = _comparative_tilt_counts(
        [
            {
                "mode": "local",
                "task_type": "implement",
                "agent": "gemini",
                "routing_metadata": json.dumps(
                    {
                        "route_decision": {
                            "chosen": "gemini",
                            "comparative_tilt": {
                                "floor": 0.25,
                                "shares": {"gemini": 1.0},
                                "tier": [{"agent": "gemini", "base": 0.5, "tilted": 0.625}],
                            },
                        }
                    }
                ),
                "durability": "durable",
            },
            {
                "mode": "local",
                "task_type": "implement",
                "agent": "codex",
                "routing_metadata": json.dumps({"route_decision": {"chosen": "codex"}}),
                "durability": "durable",
            },
            {
                "mode": "local",
                "task_type": "implement",
                "agent": "codex",
                "routing_metadata": json.dumps({"caller_pinned": True}),
                "durability": "durable",
            },
        ]
    )
    assert (
        tilt_fixture["demand"],
        tilt_fixture["invocation_count"],
        tilt_fixture["usable"],
        tilt_fixture["acted_on"],
        tilt_fixture["outcome"],
        tilt_fixture["outcome_success"],
    ) == (2, 1, 1, 1, 1, 1)
    assert (
        situation_count(
            "generic-probe",
            {
                "precondition_probes": {
                    "generic-probe": [
                        {"precondition_met": False},
                        {"precondition_met": None},
                    ]
                }
            },
        )
        is None
    )
    row = {
        "situation_count": None,
        "offered": 0,
        "invocation_count": 0,
        "usable": 0,
        "acted_on": 0,
        "outcome": 0,
    }
    assert first_break(row) is None
    row["situation_count"] = 3
    assert first_break(row) == "not_offered"
    row.update(offered=1, invocation_count=1, usable=1, acted_on=1)
    assert first_break(row) == "no_outcome"
    # Each class an accepted edge can be in has its own field; only a terminal one is the step,
    # and only a durable success among them makes the chain `works`.
    done = {"accepted": 1, "adjudicated_verdict": "PASS", "merged": 1, "durability": "durable"}
    row.update(outcome_counts("cap", [done]))
    assert (row["outcome"], row["outcome_success"], first_break(row)) == (1, 1, "works"), row
    row.update(outcome_counts("cap", [{**done, "adjudicated_verdict": "FAIL"}]))
    assert (row["outcome"], row["outcome_success"], first_break(row)) == (1, 0, "no_success"), row
    for failure_class in feedback.LEARNING_EXCLUDED_FAILURE_CLASSES:
        counts = outcome_counts("cap", [{**done, "failure_class": failure_class}])
        assert (counts["outcome"], counts["outcome_excluded"]) == (0, 1), counts
        row.update(counts)
        assert first_break(row) == "outcome_excluded"
    # An edge onto a role run is an association, whatever its target holds: never acted on.
    counts = outcome_counts("cap", [{**done, "target_role_name": "triage"}])
    assert (counts["acted_on"], counts["acted_on_associations"], counts["outcome"]) == (0, 1, 0)
    row.update(counts)
    assert first_break(row) == "not_acted_on"
    # An edge onto an experiment member run has no outcome path: never acted on, whatever it holds.
    _member = '{"experiment_identity_version": 2, "experiment_member_id": "a--m"}'
    counts = outcome_counts("cap", [{**done, "target_routing_metadata": _member}])
    assert (counts["acted_on"], counts["acted_on_member_runs"], counts["outcome"]) == (0, 1, 0)
    row.update(counts)
    assert first_break(row) == "not_acted_on"
    row.update(outcome_counts("cap", [{"accepted": 1}]))  # acted on, nothing recorded yet
    assert first_break(row) == "no_outcome"
    assert all(v is None for v in outcome_counts("cap", None).values())
    # Exercise the same deadline/prefix reducer as the read-only Brain API.
    enabled = 100
    deadline = enabled + 86400
    closure = {
        **done,
        "capability_id": "live-keepalive-supervisor",
        "target_run_id": "supervisor-close:fixture",
        "outcome_recorded_ts": deadline,
    }
    inputs = {"edges": [closure], "errors": []}
    assert _supervisor_closure_result(enabled, deadline, inputs)["status"] == "met"
    assert _supervisor_closure_result(enabled, deadline + 1, inputs)["status"] == "met"
    for excluded in (
        {**closure, "target_run_id": "ordinary:fixture"},
        {**closure, "outcome_recorded_ts": enabled - 1},
        {**closure, "outcome_recorded_ts": deadline + 1},
    ):
        inputs = {"edges": [excluded], "errors": []}
        assert _supervisor_closure_result(enabled, deadline - 1, inputs)["status"] == "pending"
        assert _supervisor_closure_result(enabled, deadline, inputs)["status"] == "deadline_missed"
    unknown = _supervisor_closure_result(enabled, deadline, {"edges": None, "errors": ["unread"]})
    assert unknown["status"] == "unmeasured" and unknown["errors"] == ["unread"]
    assert _synthesis_promotion_usable_fixture()
    assert _review_outcomes_fixture()
    return True


def _review_outcomes_fixture() -> bool:
    """review-outcomes: a judge pick counts as acted on only when drawn from graded review weights."""
    ro = review_outcomes
    caller = ro._caller(ro.closer_state())
    relearn = ro.PASS_SINCE + 100

    def meta(bucket: str, n_obs: int) -> str:
        return json.dumps({"route_decision": {"learned_bucket": bucket, "learned_n_obs": n_obs}})

    with sqlite3.connect(":memory:") as con:
        con.executescript(
            "CREATE TABLE runs(run_id, ts, task_type, target, routing_metadata);"
            "CREATE TABLE review_decisions(run_id, producer, decision);"
            "CREATE TABLE outcomes(run_id, notes, adjudicated_verdict, failure_class);"
            "CREATE TABLE route_weights(ts);"
        )
        # Before any relearn carried grades, nothing is acted on and the pass reads 0.
        assert ro.graded_weights_since(con) is None
        con.execute("INSERT INTO route_weights VALUES (?)", (relearn,))
        rows = [
            ("a", relearn - 1, meta("review", 5), "close", "PASS"),  # before the relearn
            ("b", relearn + 1, meta("review", 5), "close", "PASS"),  # acted on, graded PASS
            ("c", relearn + 2, meta("review", 5), "close", None),  # acted on, awaiting the sweep
            ("d", relearn + 3, meta("review", 0), "close", "PASS"),  # chosen agent had no grades
            ("e", relearn + 4, meta("role:adjudicator", 5), "repair", None),  # wrong bucket
            ("f", relearn + 5, meta("review", 5), "repair", None),  # acted on, no rule
        ]
        for run_id, ts, routing, decision, verdict in rows:
            con.execute(
                "INSERT INTO runs VALUES (?,?,?,?,?)", (run_id, ts, "review", caller, routing)
            )
            con.execute(
                "INSERT INTO review_decisions VALUES (?,?,?)", (run_id, ro.PRODUCER, decision)
            )
            if verdict:
                con.execute(
                    "INSERT INTO outcomes(run_id, notes, adjudicated_verdict) VALUES (?,?,?)",
                    (run_id, ro.NOTE_PREFIX, verdict),
                )
        # A run no rule grades carries the module's NO_OUTCOME_RULE row (2026-12-16): still ungraded.
        con.execute(
            "INSERT INTO outcomes VALUES (?,?,?,?)",
            ("f", ro.NOTE_PREFIX + "no_rule_for:repair", None, feedback.NO_OUTCOME_RULE),
        )
        chain = ro.value_chain(con, 0, relearn + 10)
        assert (chain["demand"], chain["invocation_count"], chain["usable"]) == (6, 6, 3), chain
        assert (chain["acted_on"], chain["outcome"], chain["outcome_success"]) == (3, 1, 1), chain
        assert (chain["outcome_awaiting_sweep"], chain["outcome_ungraded"]) == (1, 1), chain
        assert ro.acted_pass(con, relearn + 10)["value"] == 3
    assert situation_count(REVIEW_OUTCOMES_CAPABILITY, {"review_outcomes": chain}) == 6
    assert situation_count(REVIEW_OUTCOMES_CAPABILITY, {}) is None
    return True


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument(
        "--supervisor-enabled-at",
        type=int,
        help="read-only closure acceptance check; enablement time as Unix seconds",
    )
    args = ap.parse_args(argv)
    if args.supervisor_enabled_at is not None:
        if args.selftest:
            ap.error("--selftest cannot be combined with --supervisor-enabled-at")
        try:
            acceptance = supervisor_closure_acceptance(args.supervisor_enabled_at)
        except ValueError as exc:
            ap.error(str(exc))
        print(json.dumps(acceptance, indent=2))
        return 0 if acceptance["status"] == "met" else 1
    if args.selftest:
        recurrence_fixture()
        print("value_chain_monitor selftest PASS")
    else:
        print(json.dumps(report(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
