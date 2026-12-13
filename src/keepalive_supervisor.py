#!/usr/bin/env python3
"""keepalive_supervisor.py - staged, single-authority keepalive supervisor planner.

The planner identifies already-escalated keepalive PRs for supervised recovery.
The separate ORCH_SUPERVISOR_CLOSE=1 path can close post-merge source issues
against trusted verifier PASS or exact-merge acceptance gates plus green CI.
It never kills processes, releases claims, relabels PRs or applies redirect plans.

Single-authority rule: eligible targets must be open keepalive PRs that already
carry human-escalation evidence: a `needs-human` or `agent:needs-attention` label,
or the keepalive-state `attention.disposition` marker that keepalive_shadow already
reads as escalation. Either route proves keepalive has given the PR up. While
keepalive is still actively controlling the PR, this module refuses live action.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import keepalive_shadow
import redirect_shadow

ESCALATION_LABELS = {"needs-human", "agent:needs-attention"}
ESCALATION_LABEL_ORDER = ["needs-human", "agent:needs-attention"]
CLOSURE_HOLD_LABELS = {
    "agents:auto-pilot-pause",
    "agents:paused",
    "agent:paused",
    "do-not-merge",
    # Owned by the feature goals ledger (feature_goals.GOAL_DRIFT_LABEL), which closes it on
    # measured recovery; a closer must never close it as delivered by a PR that only mentions it.
    "goal-drift",
    "hold",
    # Owned by instrument_findings.py, which closes it when the observer stops reporting the
    # finding and reopens it when a later run still reports it (same rule as goal-drift).
    "instrument-finding",
    "needs-human",
    "tracker:durable",
}
KEEPALIVE_LABEL = "agents:keepalive"
PROPOSAL_ACTIONS = {"inspect", "redirect", "decompose"}
DEFAULT_AC = (
    "Post-escalation keepalive recovery only: inspect the PR after keepalive has escalated, "
    "preserve the original PR acceptance criteria, and do not act if the escalation label is gone."
)
DEFAULT_STAGE2_REPORT_DIR = Path.home() / ".codex" / "orchestrator" / "keepalive-supervisor-stage2"
DEFAULT_HISTORICAL_LIMIT = 10
CLOSE_FLAG = "ORCH_SUPERVISOR_CLOSE"
CLOSE_LIMIT = 3
DISCOVERY_LIMIT = 30


def _closure_gh(args: list[str], *, pages: bool = False) -> Any:
    command = ["gh", *args]
    if pages:
        command += ["--paginate", "--slurp"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
    if result.returncode:
        raise RuntimeError((result.stderr or "GitHub read failed")[-500:])
    return json.loads(result.stdout)


def _closure_pr(target: str) -> dict:
    """Read the complete comment history and explicit same-repository closing edges."""
    repo, number = _repo_num(target)
    owner, name = repo.split("/")
    query = (
        'query {repository(owner:"' + owner + '",name:"' + name + '") {'
        "pullRequest(number:" + str(int(number)) + ") {number state headRefOid headRefName "
        "mergeCommit{oid} labels(first:100){nodes{name} pageInfo{hasNextPage}} "
        "closingIssuesReferences(first:100){nodes{number repository{nameWithOwner}} "
        "pageInfo{hasNextPage}}}}}"
    )
    pr = _closure_gh(["api", "graphql", "-f", "query=" + query])["data"]["repository"][
        "pullRequest"
    ]
    if not isinstance(pr, dict) or any(
        pr[key]["pageInfo"]["hasNextPage"] for key in ("labels", "closingIssuesReferences")
    ):
        raise ValueError("incomplete PR identity or closing references")
    comments = _closure_gh(
        ["api", f"repos/{repo}/issues/{number}/comments?per_page=100"], pages=True
    )
    pr["comments"] = {
        "nodes": [
            {"body": row["body"], "url": row["html_url"], "author": {"login": row["user"]["login"]}}
            for page in comments
            for row in page
        ]
    }
    return pr


def _closure_verdict(repo: str, pr: dict) -> str:
    import verifier_evidence

    # Incomplete/malformed verifier evidence is never converted into absence. Legacy
    # verifier concerns also veto closure; ordinary code-review comments do not.
    for row in reversed(pr["comments"]["nodes"]):
        if row["author"]["login"] not in verifier_evidence.TRUSTED_AUTHORS:
            continue
        body = row["body"]
        decision = verifier_evidence.decision_from_pr(repo, {**pr, "comments": {"nodes": [row]}})
        if decision:
            if decision["verdict"] == "PASS":
                return "PASS"
            # The corpus normalizes provider findings to NON_PASS. Keep the
            # specific finding for counted operator diagnostics without changing
            # its veto on the deterministic fallback.
            for verdict in ("FAIL", "CONCERNS", "NON_PASS"):
                if verdict in decision["provider_verdicts"]:
                    return verdict
            return "NON_PASS"  # Includes a failed CI verdict with PASS providers.
        if verifier_evidence.MARKER in body:
            return "UNKNOWN"
        if re.search(r"verif(?:ier|ication)", body, re.I):
            finding = re.search(r"\b(?:CONCERNS|FAIL|ERROR|NON_PASS)\b", body)
            if finding:
                return finding.group()
    return "MISSING"


def _closure_ci_green(repo: str, sha: str) -> bool:
    status = _closure_gh(["api", f"repos/{repo}/commits/{sha}/status"])
    pages = _closure_gh(
        ["api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100&filter=latest"], pages=True
    )
    checks = [row for page in pages for row in page["check_runs"]]
    return (
        bool(status.get("total_count") or checks)
        and (not status.get("total_count") or status.get("state") == "success")
        and all(
            row["status"] == "completed" and row["conclusion"] in {"success", "neutral", "skipped"}
            for row in checks
        )
    )


def _closure_gate(target: str, issue: dict, sha: str, *, unmerged_head: bool = False) -> dict:
    """Run the issue's acceptance commands on exactly `sha`.

    A deliberate break is measured against the code before the delivery. For a merged squash commit that
    is its parent (`recheck_merged`'s default `HEAD^`). For an UNMERGED PR head (`unmerged_head=True`, the
    local loop) it is the merge base with main: the head's parent is the PR's own previous commit, which
    already carries the fix, so every candidate test "passes against the base" and the break reads
    `hollow_break` on every round however good the test is (stranske/Pension-Data#1033 and
    Manager-Database#1921, 2026-11-16: 5 rounds each on a 9- and 11-commit PR, measured against `HEAD^`).
    """
    import provision
    import runtime_ac
    import runtime_ac_gate

    # Author only the Acceptance Criteria, not incidental test references in Tasks.
    body = issue.get("body") or ""
    match = re.search(r"(?ims)^#{1,6}\s+Acceptance Criteria\s*\n(.*?)(?=^#{1,6}\s|\Z)", body)
    if not match:
        return {"result": "UNRUNNABLE", "reason": "no gate commands"}
    spec = runtime_ac.author_issue_spec(
        issue["target"], "## Acceptance Criteria\n" + match[1], target=target
    )
    checks = [check for ac in spec["acceptance_criteria"] for check in ac["checks"]]
    if not any(check.get("type") == "command" for check in checks):
        return {"result": "UNRUNNABLE", "reason": "no gate commands"}
    with provision.temporary_exact_head_worktree(target, sha) as worktree:
        actual = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if actual.returncode or actual.stdout.strip() != sha:
            raise RuntimeError("acceptance checkout does not match merge commit")
        if unmerged_head:
            return runtime_ac_gate.recheck_merged(
                spec, worktree, base_ref=runtime_ac_gate._merge_base(worktree)
            )
        return runtime_ac_gate.recheck_merged(spec, worktree)


def _closure_holds() -> set[str]:
    import backlog

    if backlog.scoped_blocker_source() not in {"ok", "absent"}:
        raise RuntimeError("scoped hold state unavailable")
    return {value.lower() for value in backlog.load_scoped_blockers()}


def _closure_require_lineage() -> None:
    import capabilities

    ledger = capabilities.load_declared(capabilities.REG)
    if not (ledger.get("live-keepalive-supervisor") or {}).get("capability_version_id"):
        raise RuntimeError("live-keepalive-supervisor lineage unavailable")


def _closure_run_id(issue: str, sha: str) -> str:
    return "supervisor-close:" + hashlib.sha256(f"{issue.lower()}@{sha}".encode()).hexdigest()


def _closure_operation_write(path: Path, operation: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    with temporary.open("w") as stream:
        json.dump(operation, stream)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def _closure_reconcile(path: Path, operation: dict, *, gh, record) -> None:
    repo, number = _repo_num(operation["issue"])
    comments = gh(["api", f"repos/{repo}/issues/{number}/comments", "--paginate", "--slurp"])
    marker = operation["marker"]
    if not any(marker in comment["body"] for page in comments for comment in page):
        body = f"{marker}\nConfirmed supervisor closure: {operation['rule']}; merge `{operation['merge_sha']}`."
        gh(["api", f"repos/{repo}/issues/{number}/comments", "-f", "body=" + body])
    record(operation["issue"], operation["merge_sha"], operation["rule"])
    _closure_operation_write(path, {**operation, "phase": "settled"})


def _closure_record(issue: str, sha: str, rule: str) -> None:
    import feedback

    _closure_require_lineage()
    run_id = _closure_run_id(issue, sha)
    feedback.record_run(
        run_id,
        issue,
        "issue_closure",
        "orchestrator",
        mode="deterministic",
        source="orchestrator_local",
        capability_ids=["live-keepalive-supervisor"],
        rationale=f"Confirmed source issue closed by {rule} at merge {sha}",
    )
    feedback.record_outcome(
        run_id,
        adjudicated_verdict="PASS",
        durability="durable",
        notes=f"Supervisor closure action confirmed; rule={rule}; merge={sha}. Not a new implementation verdict.",
    )


def _close_verified_issue(
    target,
    repo,
    number,
    pr,
    sha,
    verdict,
    edge,
    *,
    gh,
    pr_read,
    ci_green,
    gate,
    record,
    holds,
    root,
    lineage,
) -> dict:
    issue_target = f"{repo}#{edge['number']}"
    row = {"target": issue_target, "pr": target, "merge_sha": sha, "closed": False}
    issue = gh(["api", f"repos/{repo}/issues/{edge['number']}"])
    if issue.get("number") != edge["number"] or not issue.get("updated_at") or "body" not in issue:
        raise ValueError("incomplete source issue identity")
    issue["target"] = issue_target
    marker = f"<!-- supervisor-close/v1 {issue_target.lower()}@{sha} -->"
    prior = any(marker in c["body"] for c in pr["comments"]["nodes"])
    run_id = _closure_run_id(issue_target, sha)
    operation_path = root / "supervisor-close-operations" / (run_id.split(":")[1] + ".json")
    if operation_path.exists():
        operation = json.loads(operation_path.read_text())
        if any(
            operation.get(k) != v
            for k, v in {
                "issue": issue_target,
                "pr": target,
                "merge_sha": sha,
                "run_id": run_id,
                "marker": marker,
            }.items()
        ):
            raise ValueError("closure operation identity mismatch")
        if operation.get("phase") not in {"prepared", "confirmed", "settled"}:
            raise ValueError("invalid closure operation phase")
        if operation["phase"] == "confirmed":
            try:
                lineage()
                _closure_reconcile(operation_path, operation, gh=gh, record=record)
                row["reason"] = "confirmed closure receipt reconciled"
            except Exception as exc:
                row.update(reason="confirmed closure receipt pending", outcome_error=str(exc))
            return row
        row["reason"] = (
            "ambiguous closure pending"
            if operation["phase"] == "prepared"
            else "closure already settled"
        )
        return row
    if issue.get("state") != "open":
        row["reason"] = "issue already closed"
    elif (
        repo.lower() in holds()
        or issue_target.lower() in holds()
        or any(
            label["name"] in CLOSURE_HOLD_LABELS
            for label in [*issue.get("labels", []), *pr["labels"]["nodes"]]
        )
    ):
        row["reason"] = "source issue held"
    elif verdict not in {"PASS", "MISSING"}:
        row["reason"] = f"verdict={verdict}"
    else:
        rule = "verifier PASS" if verdict == "PASS" else "merge-SHA acceptance gates and green CI"
        if verdict != "PASS":
            if not ci_green(repo, sha):
                row["reason"] = "ci not green"
                return row
            observation = gate(target, issue, sha)
            if observation.get("result") != "PASS":
                row["reason"] = observation.get("reason") or "acceptance gate not PASS"
                return row
        # Tests can take minutes. Recheck identities, findings and holds immediately
        # before mutation; any issue edit requires a fresh evaluation next tick.
        fresh = pr_read(target)
        current = gh(["api", f"repos/{repo}/issues/{edge['number']}"])
        fresh_verdict = _closure_verdict(repo, fresh)
        if (
            fresh.get("state") != "MERGED"
            or fresh.get("headRefOid") != pr.get("headRefOid")
            or fresh.get("mergeCommit") != pr.get("mergeCommit")
            or edge not in fresh["closingIssuesReferences"]["nodes"]
            or current.get("state") != "open"
            or current.get("updated_at") != issue.get("updated_at")
            or fresh_verdict not in {"PASS", "MISSING"}
            or (verdict == "PASS" and fresh_verdict != "PASS")
            or repo.lower() in holds()
            or issue_target.lower() in holds()
            or any(
                label["name"] in CLOSURE_HOLD_LABELS
                for label in [*current.get("labels", []), *fresh["labels"]["nodes"]]
            )
            or (verdict != "PASS" and not ci_green(repo, sha))
        ):
            row["reason"] = "evidence changed before closure"
            return row
        # After the final compare, put the identity/rule on both delivery surfaces.
        lineage()
        # Markers avoid repeating already-posted comments after a partial API failure.
        if not prior:
            body = f"{marker}\nSupervisor closes {issue_target}: {rule}; exact merge `{sha}`."
            gh(["api", f"repos/{repo}/issues/{number}/comments", "-f", "body=" + body])
        operation = dict(
            issue=issue_target,
            pr=target,
            merge_sha=sha,
            rule=rule,
            run_id=run_id,
            marker=marker,
            phase="prepared",
        )
        _closure_operation_write(operation_path, operation)
        confirmed = gh(
            [
                "api",
                f"repos/{repo}/issues/{edge['number']}",
                "--method",
                "PATCH",
                "-f",
                "state=closed",
            ]
        )
        if confirmed.get("state") != "closed" or confirmed.get("number") != edge["number"]:
            raise RuntimeError("issue closure not confirmed")
        row.update(closed=True, reason=rule)
        try:
            operation["phase"] = "confirmed"
            operation["confirmed_at"] = time.time()
            _closure_operation_write(operation_path, operation)
            _closure_reconcile(operation_path, operation, gh=gh, record=record)
        except Exception as exc:
            # The external action happened. Preserve its count/budget even if the
            # Brain is unavailable; never fabricate a replacement learning receipt.
            row["outcome_error"] = str(exc)
    return row


def _close_verified_target(
    target: str, *, gh, pr_read, ci_green, gate, record, holds, budget: int, root, lineage
) -> list[dict]:
    repo, number = _repo_num(target)
    pr = pr_read(target)
    sha = (pr.get("mergeCommit") or {}).get("oid", "")
    labels = {row["name"] for row in pr["labels"]["nodes"]}
    agent_pr = bool(
        labels & {"agent:" + name for name in ("codex", "claude", "cursor", "gemini", "muse")}
    ) or bool(
        re.match(
            r"(?:codex|claude|claude-code|cursor|gemini|muse|orch|orchestrator)/issue-\d",
            pr["headRefName"],
        )
    )
    if pr["state"] != "MERGED" or not re.fullmatch(r"[0-9a-f]{40}", sha) or not agent_pr:
        return [{"target": target, "reason": "not a merged agent PR"}]
    verdict = _closure_verdict(repo, pr)
    results: list[dict] = []
    for edge in pr["closingIssuesReferences"]["nodes"]:
        if sum(bool(row.get("closed")) for row in results) >= budget:
            break
        if edge["repository"]["nameWithOwner"].lower() != repo.lower():
            continue
        try:
            row = _close_verified_issue(
                target,
                repo,
                number,
                pr,
                sha,
                verdict,
                edge,
                gh=gh,
                pr_read=pr_read,
                ci_green=ci_green,
                gate=gate,
                record=record,
                holds=holds,
                root=root,
                lineage=lineage,
            )
        except Exception as exc:
            row = {
                "target": f"{repo}#{edge['number']}",
                "closed": False,
                "reason": "error: " + str(exc),
            }
        results.append(row)
    return results


def close_verified_issues(
    *,
    owner: str = "stranske",
    limit: int = CLOSE_LIMIT,
    targets: list[str] | None = None,
    env=None,
    gh=None,
    pr_read=None,
    ci_green=None,
    gate=None,
    record=None,
    holds=None,
    lineage=None,
) -> dict:
    """Bounded opt-in post-merge action on the supervisor's existing cadence."""
    resolved = os.environ if env is None else env
    summary: dict[str, Any] = {
        "enabled": resolved.get(CLOSE_FLAG) == "1",
        "closed": 0,
        "skips": {},
        "items": [],
    }
    if not summary["enabled"]:
        return summary
    import backlog

    supported = {
        repo.lower() for repo in backlog.SUPPORTED_REPOS if repo.lower() != "stranske/collab-admin"
    }
    gh = gh or _closure_gh
    root = Path(resolved.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".supervisor-close.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {**summary, "reason": "another supervisor closure is active"}
        if targets is None:
            args = [
                "search",
                "prs",
                "--merged",
                "--sort",
                "updated",
                "--order",
                "desc",
                "--limit",
                str(min(limit, DISCOVERY_LIMIT)),
                "--json",
                "repository,number",
            ]
            repos = [repo for repo in sorted(supported) if repo.split("/")[0] == owner.lower()]
            if not repos:
                return {**summary, "reason": "no supported repositories for owner"}
            for repo in repos:
                args += ["--repo", repo]
            targets = [f"{row['repository']['nameWithOwner']}#{row['number']}" for row in gh(args)]
        pending_targets = []
        for path in sorted((root / "supervisor-close-operations").glob("*.json")):
            operation = json.loads(path.read_text())
            if operation.get("phase") == "confirmed":
                pending_targets.append(operation["pr"])
        targets = list(dict.fromkeys(pending_targets + targets))
        gate_fn = gate or _closure_gate
        summary["gate_executions"] = 0

        def bounded_gate(*args):
            if summary["gate_executions"] >= CLOSE_LIMIT:
                return {"result": "UNRUNNABLE", "reason": "acceptance execution budget"}
            summary["gate_executions"] += 1
            return gate_fn(*args)

        for target in targets[: max(0, min(limit, DISCOVERY_LIMIT))]:
            remaining = CLOSE_LIMIT - sum(bool(row.get("closed")) for row in summary["items"])
            if remaining <= 0:
                break
            if target.split("#")[0].lower() not in supported:
                continue
            try:
                rows = _close_verified_target(
                    target,
                    gh=gh,
                    pr_read=pr_read or _closure_pr,
                    ci_green=ci_green or _closure_ci_green,
                    gate=bounded_gate,
                    record=record or _closure_record,
                    holds=holds or _closure_holds,
                    root=root,
                    lineage=lineage or _closure_require_lineage,
                    budget=remaining,
                )
            except Exception as exc:
                rows = [{"target": target, "closed": False, "reason": "error: " + str(exc)}]
            summary["items"].extend(rows)
        summary["closed"] = sum(bool(row.get("closed")) for row in summary["items"])
        summary["errors"] = sum(
            bool(row.get("outcome_error")) or row.get("reason", "").startswith("error:")
            for row in summary["items"]
        )
        for row in summary["items"]:
            if not row.get("closed"):
                reason = row["reason"]
                summary["skips"][reason] = summary["skips"].get(reason, 0) + 1
    return summary


def _label_set(signals: dict) -> set[str]:
    return {
        str(label).strip().lower() for label in signals.get("labels") or [] if str(label).strip()
    }


def _repo_num(target: str) -> tuple[str, str]:
    repo, sep, number = str(target or "").partition("#")
    if not sep or not repo or not number:
        raise ValueError("target must be owner/repo#N")
    return repo, number


def eligibility(signals: dict) -> dict:
    labels = _label_set(signals)
    blockers: list[str] = []
    if str(signals.get("pr_state") or "").lower() != "open":
        blockers.append("pr_not_open")
    if KEEPALIVE_LABEL not in labels:
        blockers.append("missing_agents_keepalive_label")
    escalation_labels = sorted(labels.intersection(ESCALATION_LABELS))
    marker = str(signals.get("escalation_marker") or "").strip().lower() or None
    if marker not in keepalive_shadow.ESCALATION_DISPOSITIONS:
        marker = None
    evidence = list(escalation_labels)
    if marker:
        # A marker-only escalation is the same keepalive surrender as the label; the label
        # may lag or be stripped while the state comment still records the disposition.
        evidence.append(f"keepalive-state attention.disposition={marker}")
    takeover = str(signals.get("lane_takeover") or "").strip()
    if takeover:
        # A lane took the PR over (closer-core's stalled-PR continuation): that lane is now the
        # single authority, exactly as after keepalive's own needs-human (keepalive_shadow).
        evidence.append(f"lane takeover: {takeover}")
    if not evidence:
        blockers.append("missing_human_escalation_label")
    return {
        "eligible": not blockers,
        "blockers": blockers,
        "single_authority": not blockers,
        "escalation_labels": escalation_labels,
        "escalation_marker": marker,
        "escalation_evidence": evidence,
    }


def build_redirect_report(signals: dict, decision: dict) -> dict:
    report = keepalive_shadow.synthesize_report(signals)
    report.update(
        {
            "target": signals.get("target"),
            "agent": "keepalive",
            "lane": "closer",
            "task_type": "implement",
            "policy_decision": {
                "action": decision.get("shadow_action") or "inspect",
                "reason": decision.get("shadow_reason")
                or "post-escalation keepalive supervisor review",
                "confidence": "medium",
                "advisory": True,
            },
            "keepalive_supervisor": {
                "stage": "supervised_candidate",
                "live_action_enabled": False,
                "signals_summary": decision.get("signals_summary") or {},
            },
        }
    )
    return report


# Why keepalive stopped, read from its own keepalive-state record (2026-12-10). At the closer's
# stalled-PR continuation (lane_hooks `closer:stall`) the closer has already taken the PR over, so the
# escalation verdict above is decided by that takeover alone: in all 12 continuations that carried the
# supervisor's block (2026-12-07..12-10) it read "redirect: the lane's driver escalated (gave up); hand
# the work to another worker", whatever keepalive's record showed, including two PRs keepalive never
# ran on (`no-checklists`). The worker already knew it was taking the PR over, so that line told it
# nothing. This reading answers the question the takeover leaves open: what stopped keepalive, and
# what that asks of the next worker. Checked in this order; the first reading that holds is returned.
#
# An action outside the branch is named in keepalive's own attempted tasks: a Maint 68/71/82 workflow
# run or a sync-core round in the Workflows repo, which keepalive itself marks "blocked for agents".
# In those 12 continuations, the 5 PRs whose record named one ended parked 3 times, follow-up once and
# met never (one still open); a coding agent cannot run those workflows.
EXTERNAL_ACTION = re.compile(
    r"blocked for agents|\bmaint[ -](?:68|71|82)\b|\bsync-core`?(?:/v\d+)?`?\s+(?:round|classif|handoff)",
    re.IGNORECASE,
)
AGENT_BLOCKED = re.compile(r"blocked for agents", re.IGNORECASE)  # keepalive's own words, preferred
STOP_READINGS = {
    "never_ran": (
        "keepalive never worked this PR ({why})",
        "Its record holds nothing to resume. Work from the issue's tasks and acceptance criteria.",
    ),
    "external_action": (
        "keepalive's remaining work waits on an action outside this branch: {why}",
        "A coding agent cannot perform it. Finish what code can finish, leave that task unchecked, "
        "and say in the PR body what it waits on instead of retrying it.",
    ),
    "tasks_done": (
        "keepalive checked all {total} tasks, but the PR is still not mergeable (Gate: {gate})",
        "What is left is the failing check or the verification, not the tasks. Read the failing "
        "check first; do not redo a checked task.",
    ),
    "gate_wait": (
        "keepalive was waiting on the Gate ({gate}), not stuck on code ({why})",
        "Find out why the Gate is {gate} before changing code. If it waits on an approval or a "
        "workflow run outside this branch, say so in the PR body.",
    ),
    "runs_failed": (
        "keepalive's agent runs failed {failures} times (threshold {threshold}; {why})",
        "Do not resume the failed step as it was. Read the last failure first and take the work over "
        "with your own approach.",
    ),
    "churn": (
        "keepalive committed {churn} rounds in a row without completing a task",
        "Do not attempt every remaining task at once: finish the smallest remaining task that has "
        "its own check, push it green, then the next.",
    ),
    "no_activity": (
        "keepalive's last {idle} rounds made no changes",
        "Before changing code, read the PR's failing checks and name in the PR body what blocked "
        "the previous rounds. Fix that first.",
    ),
    "budget_out": (
        "keepalive ran out of rounds ({rounds} of {max_rounds}) while still making progress "
        "({unchecked} of {total} tasks left)",
        "Continue from the branch as it is; nothing in keepalive's record says the remaining "
        "tasks are blocked.",
    ),
    "no_cause": (
        "keepalive's record names no stop cause (its last round: {why})",
        "It may still have been progressing when the closer took the PR over. Continue from the "
        "branch, and read the failing check first.",
    ),
}


def stop_reading(signals: dict, payload: dict | None) -> dict:
    """Why keepalive stopped on this PR and what that asks of the next worker: one STOP_READINGS
    key, its cause sentence and its directive, from the keepalive-state payload and the signals
    `keepalive_shadow.normalize_signals` read from it. Pure; never consults a takeover."""
    payload = payload if isinstance(payload, dict) else {}
    raw_tasks = payload.get("tasks")
    tasks: dict = raw_tasks if isinstance(raw_tasks, dict) else {}
    total = keepalive_shadow._int(tasks.get("total"))
    unchecked = keepalive_shadow._int(tasks.get("unchecked"), total)
    last = f"{payload.get('last_action') or '?'}: {payload.get('last_reason') or 'no reason'}"
    reason = str(payload.get("last_reason") or "").lower()
    gate = str(signals.get("gate_conclusion") or "unknown")
    attempted = [
        str((t or {}).get("task") or "")
        for t in payload.get("attempted_tasks") or []
        if isinstance(t, dict)
    ]
    named = [t for t in [*attempted, reason] if EXTERNAL_ACTION.search(t)]
    external = next((t for t in named if AGENT_BLOCKED.search(t)), named[0] if named else None)
    rounds = signals.get("iteration") or 0
    max_rounds = signals.get("max_iterations") or 0
    if reason == "no-checklists" or (rounds == 0 and total == 0):
        key = "never_ran"
    elif external:
        key, last = "external_action", external[:160]
    elif total and not unchecked:
        key = "tasks_done"
    elif gate.lower() != "success" and str(payload.get("last_action") or "") == "wait":
        key = "gate_wait"
    elif signals.get("failure_count", 0) >= (signals.get("failure_threshold") or 3):
        key = "runs_failed"
    elif signals.get("rounds_without_task_completion", 0) >= keepalive_shadow.CHURN_THRESHOLD:
        key = "churn"
    elif signals.get("consecutive_no_progress", 0) >= keepalive_shadow.KEEPALIVE_STALL_THRESHOLD:
        key = "no_activity"
    elif (max_rounds and rounds >= max_rounds) or "round-budget" in reason:
        key = "budget_out"
    else:
        key = "no_cause"
    cause, directive = STOP_READINGS[key]
    facts = {
        "why": last,
        "total": total,
        "unchecked": unchecked,
        "gate": gate,
        "failures": signals.get("failure_count", 0),
        "threshold": signals.get("failure_threshold") or 3,
        "churn": signals.get("rounds_without_task_completion", 0),
        "idle": signals.get("consecutive_no_progress", 0),
        "rounds": rounds,
        "max_rounds": max_rounds or "?",
    }
    return {
        "reading": key,
        "cause": cause.format(**facts),
        "directive": directive.format(**facts),
    }


def plan_for_signals(
    signals: dict,
    *,
    report_json_path: Path | None = None,
    acceptance_criteria: str = DEFAULT_AC,
    proposal_backend: str | None = None,
) -> dict:
    decision = keepalive_shadow.shadow_decide(signals)
    gate = eligibility(signals)
    report = build_redirect_report(signals, decision)
    report_written = None
    if report_json_path:
        report_json_path.parent.mkdir(parents=True, exist_ok=True)
        report_json_path.write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        report_written = str(report_json_path)

    action = decision.get("shadow_action") or "inspect"
    if not gate["eligible"]:
        next_step = "do_not_intervene"
        reason = "target is not in the post-escalation single-authority state"
    elif action in PROPOSAL_ACTIONS:
        next_step = "review_redirectagent_proposal"
        reason = "eligible for an operator-reviewed proposal; live apply remains disabled"
    else:
        next_step = "operator_inspect"
        reason = (
            "post-escalation target is eligible, but the shadow policy does not recommend recovery"
        )

    proposal_command = None
    stage2_record_command = None
    outcome_link_command_template = None
    if report_written and gate["eligible"]:
        proposal_command = [
            "python3",
            str(Path(__file__).resolve().parent / "roles.py"),
            "redirect",
            "--report-json",
            report_written,
            "--ac",
            acceptance_criteria,
        ]
        if proposal_backend:
            proposal_command.extend(["--backend", proposal_backend])
        proposal_command.append("--dispatch")
        stage2_record_command = proposal_command + ["--record-corpus", "--json"]
        outcome_link_command_template = [
            "python3",
            str(Path(__file__).resolve().parent / "redirect_shadow.py"),
            "link-outcome",
            "--role-run-id",
            "<role_run_id>",
            "--influenced-run-id",
            "<downstream_run_id>",
            "--entry-id",
            "<entry_id>",
            "--notes",
            "<operator outcome summary>",
            "--json",
        ]

    return {
        "target": signals.get("target"),
        "generated_at": int(time.time()),
        "stage": "supervised_candidate",
        "live_action_enabled": False,
        "eligible": gate["eligible"],
        "eligibility": gate,
        "shadow_decision": decision,
        "next_step": next_step,
        "reason": reason,
        "report": report,
        "report_written": report_written,
        "proposal_command": proposal_command,
        "stage2_record_command": stage2_record_command,
        "outcome_link_command_template": outcome_link_command_template,
        "acceptance_criteria": acceptance_criteria,
        "proposal_backend": proposal_backend or "",
    }


def _gh_search_targets(owner: str, label: str, limit: int, *, runner=subprocess.run) -> list[str]:
    result = runner(
        [
            "gh",
            "search",
            "prs",
            "--owner",
            owner,
            "--label",
            KEEPALIVE_LABEL,
            "--label",
            label,
            "--state",
            "open",
            "--limit",
            str(limit),
            "--json",
            "repository,number",
            "--jq",
            '.[] | "\\(.repository.nameWithOwner)#\\(.number)"',
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or "gh search failed").strip()[-500:])
    return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]


def live_targets(owner: str = "stranske", limit: int = 20, *, runner=subprocess.run) -> list[str]:
    seen: set[str] = set()
    targets: list[str] = []
    per_label_limit = max(limit, 1)
    for label in ESCALATION_LABEL_ORDER:
        for target in _gh_search_targets(owner, label, per_label_limit, runner=runner):
            if target in seen:
                continue
            seen.add(target)
            targets.append(target)
            if len(targets) >= limit:
                return targets
    return targets


def plan_target(
    target: str,
    *,
    report_dir: Path | None = None,
    acceptance_criteria: str = DEFAULT_AC,
    proposal_backend: str | None = None,
) -> dict:
    signals = keepalive_shadow.gather_signals(target)
    report_path = None
    if report_dir:
        repo, number = _repo_num(target)
        safe = repo.replace("/", "__")
        report_path = report_dir / f"{safe}__{number}.keepalive-supervisor-report.json"
    return plan_for_signals(
        signals,
        report_json_path=report_path,
        acceptance_criteria=acceptance_criteria,
        proposal_backend=proposal_backend,
    )


def _stage2_deficits(summary: dict) -> dict:
    readiness_target = int(summary.get("readiness_target") or 0)
    linked_target = int(summary.get("linked_outcome_target") or 0)
    disagreement_target = int(summary.get("disagreement_outcome_target") or 0)
    valid = int(summary.get("valid_proposals") or 0)
    synced = int(summary.get("synced_role_outcomes") or 0)
    disagreements = int(summary.get("linked_disagreements") or 0)
    historical_linked = int(summary.get("historical_linked_proposals") or 0)
    historical_disagreements = int(summary.get("historical_linked_disagreements") or 0)
    return {
        "supervised_apply": {
            "valid_proposals": max(readiness_target - valid, 0),
            "synced_role_outcomes": max(linked_target - synced, 0),
            "linked_disagreements": max(disagreement_target - disagreements, 0),
        },
        "historical_replay_analysis": {
            "valid_proposals": max(readiness_target - valid, 0),
            "linked_or_historical_outcomes": max(linked_target - (synced + historical_linked), 0),
            "linked_or_historical_disagreements": max(
                disagreement_target - (disagreements + historical_disagreements), 0
            ),
        },
    }


def _historical_collect_command(
    *,
    historical_limit: int,
    backend: str | None = None,
    include_calibration: bool = False,
    corpus_path: Path | None = None,
    keepalive_corpus_path: Path | None = None,
) -> list[str]:
    cmd = [
        "python3",
        str(Path(__file__).resolve().parent / "redirect_shadow.py"),
        "collect-historical",
        "--limit",
        str(historical_limit),
    ]
    if backend:
        cmd.extend(["--backend", backend])
    if include_calibration:
        cmd.append("--include-calibration")
    if keepalive_corpus_path:
        cmd.extend(["--keepalive-corpus", str(keepalive_corpus_path)])
    if corpus_path:
        cmd.extend(["--corpus", str(corpus_path)])
    cmd.extend(["--dispatch", "--json"])
    return cmd


def _recorded_proposal_targets(
    corpus_path: Path, *, source: str | None = None, valid_only: bool = False
) -> set[str]:
    targets: set[str] = set()
    for row in redirect_shadow._iter_events(corpus_path):
        if row.get("kind") != "redirect_proposal":
            continue
        if source and row.get("source") != source:
            continue
        if valid_only and row.get("valid_proposal") is not True:
            continue
        target = row.get("target")
        if target:
            targets.add(str(target))
    return targets


def _needs_recording(plans: list[dict], recorded: set[str]) -> tuple[list[dict], list[dict]]:
    """Split the unrecorded eligible plans into the ones that need a Stage-2 recording and the ones
    the redirect bootstrap's lane screen refuses, with its reasons.

    A recording is drained in one of two ways: the bootstrap judges the candidate, or an operator
    runs `stage2_record_command`. The bootstrap screens every candidate for free and judges none
    whose report shows the lane live, of unknown liveness, or recommended wait/collect. Every one
    of the 766 reports judged from 2026-06-23 to 2026-10-02 was `progress` or `running` with
    `wait`. Counting a screened-out lane here leaves a count only the operator's offload can drain,
    and that offload buys a verdict no plan can apply. The screen's own predicate decides, so the
    planner and the screen count one population.
    """
    import redirect_apply  # lazy: only the stage-2 plan needs the bootstrap's lane rules

    needs: list[dict] = []
    refused: list[dict] = []
    for plan in plans:
        if plan.get("target") in recorded:
            continue
        blocks = redirect_apply.lane_refusals(plan.get("report") or {})
        if blocks:
            refused.append({"target": plan.get("target"), "blocks": blocks})
        else:
            needs.append(plan)
    return needs, refused


def stage2_acquisition_plan(
    *,
    owner: str = "stranske",
    live_limit: int = 20,
    report_dir: Path | None = None,
    acceptance_criteria: str = DEFAULT_AC,
    historical_limit: int = DEFAULT_HISTORICAL_LIMIT,
    historical_backend: str | None = None,
    proposal_backend: str | None = None,
    include_calibration: bool = False,
    redirect_corpus_path: Path | None = None,
    keepalive_corpus_path: Path | None = None,
    runner=subprocess.run,
) -> dict:
    """Build the next operator step for Stage 2 evidence acquisition.

    This is intentionally read-only with respect to GitHub/claims/redirect plans.
    It may write local report JSON files so emitted live Stage 2 commands are
    runnable, and it emits an opt-in historical replay command when no live
    post-escalation candidates exist.
    """
    if live_limit <= 0:
        raise ValueError("live_limit must be positive")
    if historical_limit <= 0:
        raise ValueError("historical_limit must be positive")

    effective_report_dir = report_dir or DEFAULT_STAGE2_REPORT_DIR
    corpus_path = redirect_corpus_path or redirect_shadow.CORPUS_PATH
    targets = live_targets(owner=owner, limit=live_limit, runner=runner)
    plans: list[dict] = []
    errors: list[dict] = []
    for target in targets:
        try:
            plans.append(
                plan_target(
                    target,
                    report_dir=effective_report_dir,
                    acceptance_criteria=acceptance_criteria,
                    proposal_backend=proposal_backend,
                )
            )
        except Exception as exc:  # keep one bad PR from hiding other candidates
            errors.append({"target": target, "error": str(exc)})

    all_eligible = [
        plan for plan in plans if plan.get("eligible") and plan.get("stage2_record_command")
    ]
    recorded_live_targets = _recorded_proposal_targets(
        corpus_path, source="live-dispatch", valid_only=True
    )
    eligible, lane_refused = _needs_recording(all_eligible, recorded_live_targets)
    already_recorded_eligible = [
        plan.get("target") for plan in all_eligible if plan.get("target") in recorded_live_targets
    ]
    summary = redirect_shadow.summarize(corpus_path)
    deficits = _stage2_deficits(summary)
    historical_preview = redirect_shadow.collect_historical_from_keepalive(
        keepalive_corpus_path=keepalive_corpus_path,
        limit=historical_limit,
        include_calibration=include_calibration,
        corpus_path=corpus_path,
    )
    historical_command = _historical_collect_command(
        historical_limit=historical_limit,
        backend=historical_backend,
        include_calibration=include_calibration,
        corpus_path=redirect_corpus_path,
        keepalive_corpus_path=keepalive_corpus_path,
    )
    calibration_preview = None
    calibration_command = None
    if (
        not include_calibration
        and int(historical_preview.get("would_collect") or 0) == 0
        and deficits["historical_replay_analysis"]["linked_or_historical_disagreements"] > 0
        and not summary.get("ready_for_historical_replay_analysis")
    ):
        calibration_preview = redirect_shadow.collect_historical_from_keepalive(
            keepalive_corpus_path=keepalive_corpus_path,
            limit=historical_limit,
            include_calibration=True,
            corpus_path=corpus_path,
        )
        calibration_command = _historical_collect_command(
            historical_limit=historical_limit,
            backend=historical_backend,
            include_calibration=True,
            corpus_path=redirect_corpus_path,
            keepalive_corpus_path=keepalive_corpus_path,
        )

    if lane_refused:
        live_context = (
            f"{len(lane_refused)} live post-escalation PR(s) are lane-refused (the redirect "
            "bootstrap's screen never judges them) and none is left to record"
        )
    elif all_eligible:
        live_context = "no unrecorded live post-escalation PRs remain"
    else:
        live_context = "no eligible live post-escalation PRs exist"
    commands: list[dict] = []
    supervised_apply_plan = None
    if summary.get("ready_for_supervised_apply"):
        import roles

        status = "ready_for_supervised_apply_review"
        recommendation = (
            "Stage 2 is ready; inspect the dry-run supervised-apply plan; live apply stays off"
        )
        for candidate in all_eligible:
            if not candidate.get("report"):
                continue
            import redirect_apply

            if redirect_apply.lane_refusals(candidate["report"]):
                continue
            result = roles.run_redirect_agent(
                candidate["report"],
                candidate.get("acceptance_criteria") or acceptance_criteria,
                backend=proposal_backend or "codex",
                dispatch=False,
            )
            plan = result["plan"]
            if not plan.get("apply_supported") or result.get("errors"):
                continue
            path = effective_report_dir / "supervised-apply-plan.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(plan, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            supervised_apply_plan = str(path)
            _capability_heartbeat("success")
            break
        if supervised_apply_plan is None:
            recommendation = "Stage 2 is ready; no current safe candidate with worker capacity can produce a plan"
    elif eligible:
        commands.extend(
            {
                "kind": "live_stage2_record",
                "target": plan.get("target"),
                "command": plan["stage2_record_command"],
                "outcome_link_command_template": plan.get("outcome_link_command_template"),
            }
            for plan in eligible
        )
        status = "record_live_stage2_proposals"
        recommendation = (
            "execute the live stage2_record_command entries, review/apply accepted advice manually, "
            "then link downstream outcomes with outcome_link_command_template"
        )
    elif int(historical_preview.get("would_collect") or 0) > 0 and not summary.get(
        "ready_for_historical_replay_analysis"
    ):
        commands.append(
            {
                "kind": "historical_collect",
                "command": historical_command,
                "dry_run_preview": True,
            }
        )
        status = "collect_historical_replay"
        recommendation = (
            f"{live_context}; run the historical collect command to add bounded blinded RedirectAgent "
            "replay evidence without enabling live supervision"
        )
    elif calibration_preview and int(calibration_preview.get("would_collect") or 0) > 0:
        commands.append(
            {
                "kind": "historical_collect_calibration",
                "command": calibration_command,
                "dry_run_preview": True,
            }
        )
        status = "collect_calibration_replay"
        recommendation = (
            "strict historical replay candidates are exhausted but disagreement evidence is still thin; "
            "run the calibration collect command to add bounded success-case disagreement replays"
        )
    elif summary.get("ready_for_historical_replay_analysis"):
        status = "historical_replay_ready_wait_for_live_links"
        recommendation = (
            "historical replay evidence is ready for counterfactual analysis; wait for live accepted advice "
            "and synced outcome links before supervised apply can be considered"
        )
    else:
        status = "waiting_for_candidates"
        recommendation = (
            f"keep shadow/backfill collection running; {live_context}, and no unreplayed "
            "historical candidates are currently available"
        )

    return {
        "generated_at": int(time.time()),
        "stage": "stage2_proposal_corpus",
        "live_action_enabled": False,
        "owner": owner,
        "live_limit": live_limit,
        "report_dir": str(effective_report_dir),
        "live_candidate_count": len(targets),
        "eligible_live_candidate_count": len(all_eligible),
        # The three partition the eligible count. `unrecorded` is what needs a recording: only
        # candidates whose lane the bootstrap's screen admits, so the bootstrap can drain it.
        "unrecorded_live_candidate_count": len(eligible),
        "already_recorded_live_targets": sorted(t for t in already_recorded_eligible if t),
        "lane_refused_live_candidate_count": len(lane_refused),
        "lane_refused_live_candidates": lane_refused,
        "live_targets": targets,
        "live_plan_errors": errors,
        "plans": plans,
        "redirect_corpus_path": str(corpus_path),
        "stage2_summary": summary,
        "deficits": deficits,
        "historical_limit": historical_limit,
        "proposal_backend": proposal_backend or "",
        "historical_preview": historical_preview,
        "historical_collect_command": historical_command,
        "calibration_preview": calibration_preview,
        "calibration_collect_command": calibration_command,
        "commands": commands,
        "supervised_apply_plan": supervised_apply_plan,
        "status": status,
        "recommendation": recommendation,
    }


def _selftest_close() -> None:
    """Keep the closure veto in the module's own executable contract too."""
    import copy
    import tempfile

    repo, target, sha = "stranske/Inv-Man-Intake", "stranske/Inv-Man-Intake#21", "a" * 40
    pr = {
        "number": 21,
        "state": "MERGED",
        "headRefOid": "b" * 40,
        "headRefName": "codex/issue-7-close",
        "mergeCommit": {"oid": sha},
        "labels": {"nodes": []},
        "closingIssuesReferences": {
            "nodes": [{"number": 7, "repository": {"nameWithOwner": repo}}]
        },
        "comments": {
            "nodes": [
                {
                    "author": {"login": "github-actions[bot]"},
                    "body": "Verification verdict: CONCERNS",
                    "url": "unused",
                }
            ]
        },
    }
    issue = {
        "number": 7,
        "state": "open",
        "updated_at": "2026-10-17T10:00:00Z",
        "body": "",
        "labels": [],
    }
    calls = []

    def gh(args):
        calls.append(args)
        if "--paginate" in args:
            return [[]]
        return copy.deepcopy(issue)

    with tempfile.TemporaryDirectory(prefix="supervisor-close-selftest-") as tmp:
        result = close_verified_issues(
            targets=[target],
            env={CLOSE_FLAG: "1", "ORCH_STATE_DIR": tmp},
            gh=gh,
            pr_read=lambda _: copy.deepcopy(pr),
            holds=lambda: set(),
            ci_green=lambda *_: True,
            gate=lambda *_: {"result": "PASS"},
            record=lambda *_: None,
        )
        assert result["closed"] == 0, result
        assert not any("PATCH" in call for call in calls), calls
        assert "verdict=CONCERNS" in result["items"][0]["reason"], result
    print("keepalive_supervisor.py closure selftest: OK (CONCERNS veto; flag-off inert)")


def _selftest_stop_reading() -> None:
    """The reading follows keepalive's record and never the takeover that decides eligibility."""
    blocked = {
        "iteration": 13,
        "max_iterations": 12,
        "tasks": {"total": 5, "unchecked": 3},
        "attempted_tasks": [{"task": "Maint 68 promote (blocked for agents — sync-core)"}],
    }
    for takeover in ("", "closer-core stalled-PR continuation"):
        signals = keepalive_shadow.normalize_signals(
            "o/r#7", blocked, pr_state="open", labels=[KEEPALIVE_LABEL]
        )
        signals["lane_takeover"] = takeover
        assert stop_reading(signals, blocked)["reading"] == "external_action"
    never = {"iteration": 0, "last_action": "stop", "last_reason": "no-checklists"}
    signals = keepalive_shadow.normalize_signals("o/r#8", never, pr_state="open", labels=[])
    assert stop_reading(signals, never)["reading"] == "never_ran"
    assert stop_reading({}, None)["reading"] == "never_ran"  # no record: nothing to resume


def _selftest() -> None:
    _selftest_close()
    _selftest_stop_reading()
    import tempfile

    eligible_signals = keepalive_shadow.normalize_signals(
        "o/r#7",
        {
            "failure": {"count": 3},
            "failure_threshold": 3,
            "consecutive_zero_activity_rounds": 0,
            "last_files_changed": 0,
        },
        pr_state="OPEN",
        labels=[KEEPALIVE_LABEL, "needs-human"],
    )
    with tempfile.TemporaryDirectory(prefix="keepalive-supervisor-") as tmp:
        report_path = Path(tmp) / "report.json"
        plan = plan_for_signals(eligible_signals, report_json_path=report_path)
        assert plan["eligible"] is True, plan
        assert plan["live_action_enabled"] is False, plan
        assert plan["next_step"] in {
            "review_redirectagent_proposal",
            "operator_inspect",
        }, plan
        assert report_path.exists(), plan
        assert plan["proposal_command"] and "--dispatch" in plan["proposal_command"], plan
        assert (
            plan["stage2_record_command"] and "--record-corpus" in plan["stage2_record_command"]
        ), plan
        assert plan["stage2_record_command"][-1] == "--json", plan
        assert (
            plan["outcome_link_command_template"]
            and "link-outcome" in plan["outcome_link_command_template"]
        ), plan
        report = json.loads(report_path.read_text())
        assert (
            report["target"] == "o/r#7"
            and report["keepalive_supervisor"]["stage"] == "supervised_candidate"
        ), report

    # An escalated PR now gets a recovery verdict a consumer can apply, never the default inspect.
    assert plan["shadow_decision"]["shadow_action"] == "redirect", plan["shadow_decision"]
    assert plan["next_step"] == "review_redirectagent_proposal", plan
    # A lane takeover (closer-core's stalled-PR continuation) is escalation evidence of its own.
    taken = {
        **keepalive_shadow.normalize_signals(
            "o/r#9", {"last_files_changed": 1}, pr_state="OPEN", labels=[KEEPALIVE_LABEL]
        ),
        "lane_takeover": "closer-core stalled-PR continuation",
    }
    taken_plan = plan_for_signals(taken)
    assert taken_plan["eligible"] is True, taken_plan
    assert taken_plan["shadow_decision"]["watch_state"] == "escalated", taken_plan
    assert any("lane takeover" in e for e in taken_plan["eligibility"]["escalation_evidence"])

    active_signals = keepalive_shadow.normalize_signals(
        "o/r#8",
        {"last_files_changed": 1},
        pr_state="OPEN",
        labels=[KEEPALIVE_LABEL],
    )
    blocked = plan_for_signals(active_signals)
    assert blocked["eligible"] is False, blocked
    assert "missing_human_escalation_label" in blocked["eligibility"]["blockers"], blocked
    assert blocked["proposal_command"] is None, blocked
    assert blocked["stage2_record_command"] is None, blocked

    closed_signals = keepalive_shadow.normalize_signals(
        "o/r#9",
        {"last_files_changed": 1},
        pr_state="MERGED",
        labels=[KEEPALIVE_LABEL, "needs-human"],
    )
    closed = plan_for_signals(closed_signals)
    assert (
        closed["eligible"] is False and "pr_not_open" in closed["eligibility"]["blockers"]
    ), closed

    calls: list[list[str]] = []

    def fake_runner(cmd, capture_output=True, text=True):
        calls.append(cmd)
        if "needs-human" in cmd:
            out = "stranske/Repo#1\nstranske/Repo#2\n"
        else:
            out = "stranske/Repo#2\nstranske/Repo#3\n"
        return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

    targets = live_targets(owner="stranske", limit=3, runner=fake_runner)
    assert targets == ["stranske/Repo#1", "stranske/Repo#2", "stranske/Repo#3"], targets
    assert len(calls) == 2, calls

    def empty_runner(cmd, capture_output=True, text=True):
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    with tempfile.TemporaryDirectory(prefix="keepalive-supervisor-stage2-") as tmp:
        tmp_path = Path(tmp)
        keepalive_corpus = tmp_path / "keepalive-shadow.jsonl"
        redirect_corpus = tmp_path / "redirect-shadow.jsonl"
        keepalive_shadow.record(
            {
                "target": "o/r#10",
                "source": "shadow",
                "outcome": "needs_human",
                "watch_state": "progress",
                "keepalive_blunt": "needs-human",
                "shadow_action": "redirect",
                "disagreement": True,
                "signals_summary": {"failure_count": 3},
            },
            keepalive_corpus,
        )
        stage2 = stage2_acquisition_plan(
            live_limit=2,
            historical_limit=5,
            report_dir=tmp_path / "reports",
            redirect_corpus_path=redirect_corpus,
            keepalive_corpus_path=keepalive_corpus,
            runner=empty_runner,
        )
        assert stage2["status"] == "collect_historical_replay", stage2
        assert stage2["live_candidate_count"] == 0, stage2
        assert stage2["historical_preview"]["would_collect"] == 1, stage2
        assert stage2["commands"][0]["kind"] == "historical_collect", stage2
        assert "--dispatch" in stage2["historical_collect_command"], stage2
        assert "--keepalive-corpus" in stage2["historical_collect_command"], stage2
        assert (
            stage2["deficits"]["supervised_apply"]["valid_proposals"]
            == redirect_shadow.READINESS_TARGET
        ), stage2

        def one_live_runner(cmd, capture_output=True, text=True):
            out = "stranske/Repo#77\n" if "needs-human" in cmd else ""
            return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

        # The only lane the redirect bootstrap's screen admits from a pid-less keepalive report.
        lanes = {"stranske/Repo#77": {"state": "stalled", "recommended_action": "inspect"}}
        original_plan_target = globals()["plan_target"]

        def fake_plan_target(
            target,
            *,
            report_dir=None,
            acceptance_criteria=DEFAULT_AC,
            proposal_backend=None,
        ):
            command = [
                "python3",
                str(Path(__file__).resolve().parent / "roles.py"),
                "redirect",
                "--report-json",
                str((report_dir or tmp_path) / "repo77.json"),
                "--ac",
                acceptance_criteria,
            ]
            if proposal_backend:
                command.extend(["--backend", proposal_backend])
            command.extend(["--dispatch", "--record-corpus", "--json"])
            return {
                "target": target,
                "eligible": True,
                "report": {"target": target, "agent": "keepalive", **lanes[target]},
                "stage2_record_command": command,
                "outcome_link_command_template": [
                    "python3",
                    "redirect_shadow.py",
                    "link-outcome",
                ],
            }

        try:
            globals()["plan_target"] = fake_plan_target
            _append = redirect_shadow._append_event
            _append(
                {
                    "kind": "redirect_proposal",
                    "schema_version": redirect_shadow.SCHEMA_VERSION,
                    "entry_id": "invalid-live-dispatch",
                    "source": "live-dispatch",
                    "target": "stranske/Repo#77",
                    "valid_proposal": False,
                    "errors": ["backend parse failed"],
                },
                redirect_corpus,
            )
            retry_live = stage2_acquisition_plan(
                live_limit=2,
                historical_limit=5,
                report_dir=tmp_path / "reports",
                redirect_corpus_path=redirect_corpus,
                keepalive_corpus_path=keepalive_corpus,
                proposal_backend="cursor",
                runner=one_live_runner,
            )
            assert retry_live["status"] == "record_live_stage2_proposals", retry_live
            assert retry_live["unrecorded_live_candidate_count"] == 1, retry_live
            assert retry_live["already_recorded_live_targets"] == [], retry_live
            assert (
                "--backend" in retry_live["commands"][0]["command"]
                and "cursor" in retry_live["commands"][0]["command"]
            ), retry_live
            _append(
                {
                    "kind": "redirect_proposal",
                    "schema_version": redirect_shadow.SCHEMA_VERSION,
                    "entry_id": "valid-live-dispatch",
                    "source": "live-dispatch",
                    "target": "stranske/Repo#77",
                    "valid_proposal": True,
                    "errors": [],
                },
                redirect_corpus,
            )
            recorded_live = stage2_acquisition_plan(
                live_limit=2,
                historical_limit=5,
                report_dir=tmp_path / "reports",
                redirect_corpus_path=redirect_corpus,
                keepalive_corpus_path=keepalive_corpus,
                proposal_backend="cursor",
                runner=one_live_runner,
            )
            assert recorded_live["unrecorded_live_candidate_count"] == 0, recorded_live
            assert recorded_live["already_recorded_live_targets"] == [
                "stranske/Repo#77"
            ], recorded_live

            # A lane the supervisor calls running, recommending wait, is the shape of every live
            # report on record. The bootstrap's screen never judges it, so it needs no recording:
            # it is counted as lane-refused with the screen's reasons, and no command is emitted.
            def running_runner(cmd, capture_output=True, text=True):
                out = "stranske/Repo#78\n" if "needs-human" in cmd else ""
                return subprocess.CompletedProcess(cmd, 0, stdout=out, stderr="")

            lanes["stranske/Repo#78"] = {"state": "running", "recommended_action": "wait"}
            running = stage2_acquisition_plan(
                live_limit=2,
                historical_limit=5,
                report_dir=tmp_path / "reports",
                redirect_corpus_path=redirect_corpus,
                keepalive_corpus_path=keepalive_corpus,
                runner=running_runner,
            )
            assert running["eligible_live_candidate_count"] == 1, running
            assert running["unrecorded_live_candidate_count"] == 0, running
            assert running["lane_refused_live_candidate_count"] == 1, running
            live_records = [c for c in running["commands"] if c["kind"] == "live_stage2_record"]
            assert live_records == [], running
            (refused,) = running["lane_refused_live_candidates"]
            assert refused["target"] == "stranske/Repo#78", refused
            assert any("'running'" in b for b in refused["blocks"]), refused
            assert any("recommends 'wait'" in b for b in refused["blocks"]), refused
        finally:
            globals()["plan_target"] = original_plan_target
    print("keepalive_supervisor.py selftest: OK")


def _capability_heartbeat(event_type: str = "invocation") -> None:
    """Record that this capability ran, at its own code path.

    Infrastructure and lane capabilities are not always ROUTED to — they are entered directly — so
    each records use where it actually executes. Lazy import (capabilities imports feedback, and
    several of these are imported BY capabilities' dependencies), never raises (recording use must
    not be able to prevent the work), and inert outside an active tick via
    ORCH_CAPABILITY_HEARTBEATS. (2026-08-09)
    """
    try:
        import capabilities

        capabilities.production_heartbeat(
            "live-keepalive-supervisor", event_type, ref="keepalive_supervisor.main"
        )
    except Exception:
        pass


def main(argv: list[str]) -> int:
    _capability_heartbeat()
    parser = argparse.ArgumentParser(
        description="Plan post-escalation recovery and opt-in verified post-merge closure."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--target", help="owner/repo#N to inspect and plan")
    group.add_argument(
        "--signals-json", type=Path, help="offline normalized keepalive signals JSON"
    )
    group.add_argument(
        "--list-live",
        action="store_true",
        help="list and plan open post-escalation keepalive PRs",
    )
    group.add_argument(
        "--stage2-plan",
        action="store_true",
        help="plan the next Stage 2 proposal-corpus acquisition step",
    )
    group.add_argument(
        "--close-verified",
        action="store_true",
        help="bounded post-merge closure with ORCH_SUPERVISOR_CLOSE=1",
    )
    parser.add_argument("--owner", default="stranske", help="owner/org used by --list-live")
    parser.add_argument("--limit", type=int, default=20)
    parser.add_argument(
        "--write-report-dir",
        type=Path,
        help="write RedirectAgent report JSON files here",
    )
    parser.add_argument("--acceptance-criteria", default=DEFAULT_AC)
    parser.add_argument("--historical-limit", type=int, default=DEFAULT_HISTORICAL_LIMIT)
    parser.add_argument(
        "--historical-backend",
        default="",
        help="backend to force in emitted historical collect command",
    )
    parser.add_argument(
        "--stage2-backend",
        default="",
        help="backend to force in emitted live Stage 2 RedirectAgent commands",
    )
    parser.add_argument(
        "--include-calibration",
        action="store_true",
        help="include lower-priority success-calibration replay cases",
    )
    parser.add_argument(
        "--redirect-corpus", type=Path, help="override RedirectAgent shadow corpus path"
    )
    parser.add_argument(
        "--keepalive-corpus", type=Path, help="override keepalive shadow corpus path"
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)

    if args.selftest:
        _selftest()
        return 0
    if args.limit <= 0:
        parser.error("--limit must be positive")
    if args.historical_limit <= 0:
        parser.error("--historical-limit must be positive")

    if args.signals_json:
        signals = json.loads(args.signals_json.read_text())
        result: dict[str, Any] = plan_for_signals(
            signals,
            report_json_path=(
                args.write_report_dir / "offline.keepalive-supervisor-report.json"
                if args.write_report_dir
                else None
            ),
            acceptance_criteria=args.acceptance_criteria,
            proposal_backend=args.stage2_backend or None,
        )
    elif args.target:
        result = plan_target(
            args.target,
            report_dir=args.write_report_dir,
            acceptance_criteria=args.acceptance_criteria,
            proposal_backend=args.stage2_backend or None,
        )
    elif args.list_live:
        targets = live_targets(owner=args.owner, limit=args.limit)
        result = {
            "generated_at": int(time.time()),
            "live_action_enabled": False,
            "targets": targets,
            "plans": [
                plan_target(
                    target,
                    report_dir=args.write_report_dir,
                    acceptance_criteria=args.acceptance_criteria,
                    proposal_backend=args.stage2_backend or None,
                )
                for target in targets
            ],
        }
    elif args.stage2_plan:
        result = stage2_acquisition_plan(
            owner=args.owner,
            live_limit=args.limit,
            report_dir=args.write_report_dir,
            acceptance_criteria=args.acceptance_criteria,
            historical_limit=args.historical_limit,
            historical_backend=args.historical_backend or None,
            proposal_backend=args.stage2_backend or None,
            include_calibration=args.include_calibration,
            redirect_corpus_path=args.redirect_corpus,
            keepalive_corpus_path=args.keepalive_corpus,
        )
        result["issue_closure"] = close_verified_issues(owner=args.owner, limit=args.limit)
    elif args.close_verified:
        result = close_verified_issues(owner=args.owner, limit=args.limit)
    else:
        parser.error(
            "one of --target, --signals-json, --list-live, --stage2-plan, --close-verified, or --selftest is required"
        )

    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        closure = result.get("issue_closure", result if args.close_verified else None)
        if closure is not None:
            print(
                f"supervisor closures: {closure['closed']}; errors={closure.get('errors', 0)}; skips={json.dumps(closure['skips'], sort_keys=True)}"
            )
        if "plans" in result:
            if result.get("stage") == "stage2_proposal_corpus":
                print(f"stage2_status={result['status']}")
                print(f"recommendation={result['recommendation']}")
                print(
                    "live_candidates="
                    f"{result['unrecorded_live_candidate_count']} unrecorded / "
                    f"{result['lane_refused_live_candidate_count']} lane-refused / "
                    f"{result['eligible_live_candidate_count']} eligible / "
                    f"{result['live_candidate_count']} total "
                    f"historical_would_collect={result['historical_preview'].get('would_collect', 0)}"
                )
                for item in result.get("commands") or []:
                    print(f"{item['kind']}_command=" + " ".join(item["command"]))
                for item in result.get("lane_refused_live_candidates") or []:
                    print(f"lane_refused={item['target']}: " + "; ".join(item["blocks"]))
            else:
                print(f"post-escalation keepalive targets: {len(result['targets'])}")
            for plan in result["plans"]:
                print(f"- {plan['target']}: eligible={plan['eligible']} next={plan['next_step']}")
                if plan.get("stage2_record_command"):
                    print("  stage2_record_command=" + " ".join(plan["stage2_record_command"]))
        else:
            print(
                f"target={result.get('target')} eligible={result.get('eligible')} next={result.get('next_step')}"
            )
            print(f"reason={result.get('reason')}")
            if result.get("proposal_command"):
                print("proposal_command=" + " ".join(result["proposal_command"]))
            if result.get("stage2_record_command"):
                print("stage2_record_command=" + " ".join(result["stage2_record_command"]))
            if result.get("outcome_link_command_template"):
                print(
                    "outcome_link_command_template="
                    + " ".join(result["outcome_link_command_template"])
                )
    if args.close_verified:
        return 1 if result.get("errors") else 0
    # Closure diagnostics must not discard an otherwise valid Stage 2 plan.
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
