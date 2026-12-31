#!/usr/bin/env python3
"""strategy_experiment.py - guarded H4/H5 multi-agent strategy experiment surface.

The research scheduler can already see strategy arms such as "single claude" vs
"parallel claude+cursor with synthesis", but the autonomous tick must keep
launching only simple one-worktree-per-agent A/B jobs. This module supplies the
missing manual/supervised bridge: normalize strategy arms, expand them to the
implementation agents that `exp_abcd.py` can run, write durable strategy
metadata, and optionally call `exp_abcd.prepare` behind an explicit active
guard.

Default behavior is read-only planning. Active prepare requires:

    ORCH_STRATEGY_EXPERIMENT=1 python3 strategy_experiment.py ... --prepare --confirm-strategy

Pure helpers are selftested offline with `--selftest`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shlex
import sys
import tempfile
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import claims
import exp_abcd
import feedback
import fleet_shapes
import research_scheduler
import synthesis_promotion

ORCH = Path(__file__).resolve().parent
DEFAULT_TASK_TYPE = "implement"
SUPPORTED_STRATEGIES = {"single", "parallel", "pair"}
DEFAULT_SUBJECT_INSTANCES = 3


def _slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "arm"


def _dedupe_preserve(values: Sequence[str]) -> list[str]:
    out: list[str] = []
    for value in values:
        if value not in out:
            out.append(value)
    return out


def _coerce_agents(raw: Any) -> list[str]:
    if isinstance(raw, str):
        agents = [raw]
    elif isinstance(raw, list):
        agents = raw
    else:
        raise ValueError(f"invalid agents value: {raw!r}")
    out = [" ".join(str(agent).strip().split()) for agent in agents]
    out = [agent for agent in out if agent]
    if not out:
        raise ValueError("strategy arm must name at least one agent")
    if len(out) != len(set(out)):
        raise ValueError(f"duplicate agent inside strategy arm: {out!r}")
    return out


def normalize_arm(raw: Any, index: int = 0) -> dict[str, Any]:
    """Normalize a single-agent or strategy arm into durable metadata."""
    if isinstance(raw, str):
        agents = _coerce_agents(raw)
        strategy = "single"
        synthesize = False
    elif isinstance(raw, dict):
        if "agents" in raw:
            agents = _coerce_agents(raw.get("agents"))
            strategy = str(raw.get("strategy") or "").strip().lower()
        elif "parallel" in raw:
            agents = _coerce_agents(raw.get("parallel"))
            strategy = "parallel"
        elif "single" in raw:
            agents = _coerce_agents(raw.get("single"))
            strategy = "single"
        else:
            raise ValueError(f"strategy arm lacks agents: {raw!r}")
        if not strategy:
            strategy = "single" if len(agents) == 1 else "parallel"
        synthesize = bool(raw.get("synthesize"))
    else:
        raise ValueError(f"invalid strategy arm: {raw!r}")

    if strategy not in SUPPORTED_STRATEGIES:
        raise ValueError(
            f"unsupported strategy {strategy!r}; expected one of {sorted(SUPPORTED_STRATEGIES)}"
        )
    if strategy == "single" and len(agents) != 1:
        raise ValueError(f"single strategy must name exactly one agent: {agents!r}")
    if strategy == "parallel" and len(agents) < 2:
        raise ValueError(f"parallel strategy must name at least two agents: {agents!r}")

    if strategy == "pair" and len(agents) != 2:
        raise ValueError(f"pair strategy must name implementer and reviewer: {agents!r}")
    label = f"{strategy}({'+'.join(agents)}{'+synth' if synthesize else ''})"
    arm_id = f"arm-{index + 1:02d}-{_slug(label)}"
    arm_profile_id = raw.get("profile_id") if isinstance(raw, dict) else None
    raw_member_profiles = raw.get("member_profiles") if isinstance(raw, dict) else None
    members = [
        {
            "arm_id": arm_id,
            "member_id": exp_abcd.member_identity(arm_id, agent, ordinal),
            "agent": agent,
            "profile_id": (
                raw_member_profiles.get(agent)
                if isinstance(raw_member_profiles, dict)
                else (
                    raw_member_profiles[ordinal]
                    if isinstance(raw_member_profiles, list) and ordinal < len(raw_member_profiles)
                    else arm_profile_id
                )
            ),
            "ordinal": ordinal,
        }
        for ordinal, agent in enumerate(agents)
    ]
    if strategy == "pair":
        # A pair is deliberately not a parallel arm.  The reviewer receives the
        # implementer's artifact and must leave a review artifact before the
        # candidate can be evaluated (enforced by exp_abcd.collect()).
        members[0]["role"] = "implement"
        members[1]["role"] = "review"
        members[1]["review_of_member_id"] = members[0]["member_id"]
    return {
        "arm_id": arm_id,
        "strategy": strategy,
        "agents": agents,
        "members": members,
        "synthesize": synthesize,
        "label": label,
        "profile_id": arm_profile_id,
        "cost_basis": (
            "sum_agent_runs" if strategy in {"parallel", "pair"} else "single_agent_run"
        ),
    }


def subject_arms(
    agent: str, reviewer: str, *, instances: int = DEFAULT_SUBJECT_INSTANCES
) -> list[dict[str, Any]]:
    """Three independent single and implement-then-review instances.

    Keeping instances as separate arms preserves attribution.  In particular a
    review outcome can never be averaged into an unrelated implementation run.
    """
    if instances != DEFAULT_SUBJECT_INSTANCES:
        raise ValueError(f"strategy subject requires exactly {DEFAULT_SUBJECT_INSTANCES} instances")
    if not agent or not reviewer:
        raise ValueError("subject strategy requires an implementation agent and reviewer")
    arms: list[dict[str, Any]] = []
    for ordinal in range(1, instances + 1):
        arms.append({"strategy": "single", "agents": [agent], "instance": ordinal})
    for ordinal in range(1, instances + 1):
        arms.append({"strategy": "pair", "agents": [agent, reviewer], "instance": ordinal})
    return arms


def _shape_rate(shape: dict[str, Any]) -> float | None:
    rates = []
    agents = shape.get("agents") or {}
    if not isinstance(agents, dict):
        raise RuntimeError("UNKNOWN: malformed shape agent evidence")
    for cell in agents.values():
        if not isinstance(cell, dict):
            raise RuntimeError("UNKNOWN: malformed shape outcome evidence")
        rate = cell.get("broke_later_rate")
        if rate is None:
            continue
        if type(rate) not in (int, float) or not math.isfinite(rate) or not 0 <= rate <= 1:
            raise RuntimeError("UNKNOWN: invalid broke-later rate")
        counts = [cell.get(name, 0) for name in ("bad", "durable")]
        if any(type(count) is not int or count < 0 for count in counts):
            raise RuntimeError("UNKNOWN: invalid shape outcome counts")
        if sum(counts) >= 3:
            rates.append(float(rate))
    return max(rates) if rates else None


def _open_pr_links_issue(node: dict[str, Any], repo: str | None = None) -> bool:
    number = int(node["number"])
    for event in (node.get("timelineItems") or {}).get("nodes") or []:
        pr = (event or {}).get("source") or {}
        if pr.get("__typename") != "PullRequest" or pr.get("state") != "OPEN":
            continue
        if repo and (pr.get("repository") or {}).get("nameWithOwner", repo).lower() != repo.lower():
            continue
        text = f"{pr.get('body') or ''}\n{pr.get('headRefName') or ''}".lower()
        if re.search(
            rf"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)[^#]*#{number}\b", text
        ) or re.search(rf"issue[-_/]{number}\b", text):
            return True
    return False


def _gh_subjects_for_shape(
    shape: dict[str, Any], target: str | None = None
) -> list[dict[str, Any]]:
    """Read current open issue bodies and linkage; failed reads stay UNKNOWN."""
    import subprocess

    rows: list[dict[str, Any]] = []
    query = """query($owner:String!,$name:String!){repository(owner:$owner,name:$name){pullRequests(first:100,states:OPEN){pageInfo{hasNextPage} nodes{__typename state body headRefName repository{nameWithOwner}}} issues(first:100,states:OPEN,orderBy:{field:CREATED_AT,direction:ASC}){pageInfo{hasNextPage} nodes{number body title updatedAt labels(first:30){nodes{name}} closedByPullRequestsReferences(first:100){pageInfo{hasNextPage} nodes{number}} timelineItems(first:100,itemTypes:[CROSS_REFERENCED_EVENT]){pageInfo{hasNextPage} nodes{...on CrossReferencedEvent{source{__typename ...on PullRequest{state body headRefName repository{nameWithOwner}}}}}}}}}}"""
    for repo in shape.get("repos") or []:
        if target and not target.lower().startswith(repo.lower() + "#"):
            continue
        try:
            owner, name = str(repo).split("/", 1)
            raw = subprocess.run(
                [
                    "gh",
                    "api",
                    "graphql",
                    "-f",
                    "query=" + query,
                    "-f",
                    "owner=" + owner,
                    "-f",
                    "name=" + name,
                ],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            ).stdout
            live_repo = json.loads(raw)["data"]["repository"]
            issues = live_repo["issues"]
            open_prs = live_repo["pullRequests"]
            if open_prs["pageInfo"]["hasNextPage"]:
                raise RuntimeError("open PR population pagination incomplete")
            if issues["pageInfo"]["hasNextPage"]:
                raise RuntimeError("open issue population pagination incomplete")
            nodes = issues["nodes"]
        except Exception as exc:
            raise RuntimeError(f"UNKNOWN: live issue read failed for {repo}: {exc}") from exc
        for node in nodes:
            linked = node.get("closedByPullRequestsReferences") or {}
            if linked.get("pageInfo", {}).get("hasNextPage"):
                raise RuntimeError(
                    f"issue linkage pagination incomplete for {repo}#{node['number']}"
                )
            timeline = node.get("timelineItems") or {}
            if timeline.get("pageInfo", {}).get("hasNextPage"):
                raise RuntimeError(
                    f"issue timeline pagination incomplete for {repo}#{node['number']}"
                )
            node = {
                **node,
                "timelineItems": {
                    "nodes": [
                        *timeline.get("nodes", []),
                        *[{"source": pr} for pr in open_prs["nodes"]],
                    ]
                },
            }
            if (
                not linked.get("nodes")
                and not _open_pr_links_issue(node, repo)
                and node.get("body")
            ):
                rows.append(
                    {
                        "target": f"{repo}#{node['number']}",
                        "repo": repo,
                        "body": node["body"],
                        "title": node.get("title", ""),
                        "updated_at": node.get("updatedAt"),
                        "labels": [
                            x.get("name", "") for x in node.get("labels", {}).get("nodes", [])
                        ],
                    }
                )
    return rows


def select_subject(
    shapes_path: Path,
    *,
    target: str | None = None,
    issue_fetcher: Callable[[dict[str, Any]], list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Select a current open, unlinked subject from the worst recurring shape.

    The shapes file has historical outcome rates only.  Current issue bodies and
    linkage are always acquired separately; incomplete acquisition is UNKNOWN.
    """
    try:
        payload = json.loads(shapes_path.read_text())
        shapes = payload["shapes"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise RuntimeError(f"UNKNOWN: fleet-shapes unavailable or malformed: {exc}") from exc
    ranked: list[tuple[dict[str, Any], float]] = []
    for shape in shapes:
        if isinstance(shape, dict) and shape.get("recurring"):
            rate = _shape_rate(shape)
            if rate is not None:
                ranked.append((shape, rate))
    if not ranked:
        raise RuntimeError("UNKNOWN: no recurring shape with sufficient broke-later evidence")
    ranked.sort(
        key=lambda item: (
            -float(item[1]),
            -int(item[0].get("prs") or 0),
            str(item[0].get("key") or ""),
        )
    )
    fetch = issue_fetcher or (lambda shape: _gh_subjects_for_shape(shape, target))
    for shape, rate in ranked:
        candidates = [row for row in fetch(shape) if _matches_shape(row, shape)]
        if target:
            candidates = [
                row for row in candidates if str(row.get("target", "")).lower() == target.lower()
            ]
        if candidates:
            choice = sorted(candidates, key=lambda row: str(row["target"]))[0]
            return {
                **choice,
                "shape": shape["key"],
                "broke_later_rate": rate,
                "shape_match_basis": "predicted from issue body; implementation paths not yet observed",
                "shapes_generated_at": payload.get("generated_at"),
            }
    raise RuntimeError(
        "UNKNOWN: live reads completed but no open unlinked subject matched recurring shapes"
    )


def _matches_shape(issue: dict[str, Any], shape: dict[str, Any]) -> bool:
    """Keep experiments on implementation work resembling the selected shape.

    Issue bodies do not know their eventual file paths, so this only applies the
    observable commit-type/label part of a fleet shape; it deliberately does not
    fabricate a path match.
    """
    title = str(issue.get("title") or "").strip().lower()
    expected = str(shape.get("commit_type") or "other").lower()
    conventional = re.match(rf"(?:\[[^]]+\]\s*)?{re.escape(expected)}(?:\([^)]*\))?:", title)
    labels = {str(label).lower() for label in issue.get("labels") or []}
    body = str(issue.get("body") or "").lower()
    inferred = (
        expected in {"test", "tests"} and any(cue in title for cue in ("test", "coverage"))
    ) or (
        expected == "fix"
        and ("bug" in labels or any(cue in title for cue in ("fix", "bug", "failure")))
    )
    if expected != "other" and not conventional and not inferred:
        return False
    if {"needs-human", "agents:paused", "tracker:durable"} & labels or title.startswith(
        ("dependency dashboard", "agent metrics weekly summary")
    ):
        return False
    # The historical path shape cannot be known before implementation.  Require
    # an implementation-ready body signal instead of pretending a post-merge
    # label such as verify:compare predicts it.
    semantic = {
        "tests": ("test", "coverage", "pytest"),
        "code": ("implement", "function", "module", "api"),
        "docs": ("documentation", "readme"),
        "config": ("config", "yaml", "toml"),
    }
    cues = [cue for path in shape.get("path_classes") or [] for cue in semantic.get(path, ())]
    return (
        ("acceptance criteria" in body or ("must" in body and "test" in body))
        and bool(cues)
        and any(cue in body + "\n" + title for cue in cues)
    )


def freeze_subject_spec(subject: dict[str, Any], directory: Path) -> Path:
    """Persist the exact live issue body before any experiment work begins."""
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "spec.md"
    path.write_text(str(subject["body"]), encoding="utf-8")
    return path


def normalize_arms(arms: Sequence[Any]) -> list[dict[str, Any]]:
    normalized = [normalize_arm(arm, i) for i, arm in enumerate(arms)]
    if len(normalized) < 2:
        raise ValueError("strategy experiment needs at least two arms")
    return normalized


def implementation_agents(arms: Sequence[Any]) -> list[str]:
    normalized = (
        arms if arms and isinstance(arms[0], dict) and "arm_id" in arms[0] else normalize_arms(arms)
    )
    return _dedupe_preserve([agent for arm in normalized for agent in arm["agents"]])


def load_hypothesis_arms(
    hypothesis_id: str, path: Path | None = None
) -> tuple[dict[str, Any], list[Any]]:
    hyps = research_scheduler.load_hypotheses(path or research_scheduler.HYP_PATH)
    for hyp in hyps:
        if str(hyp.get("id")) == str(hypothesis_id):
            arms = hyp.get("arms") or []
            if not isinstance(arms, list):
                raise ValueError(f"hypothesis {hypothesis_id} arms must be a list")
            return hyp, arms
    raise ValueError(f"hypothesis {hypothesis_id!r} not found")


def read_arms_json(value: str) -> list[Any]:
    stripped = value.lstrip()
    if stripped.startswith(("[", "{")):
        text = value
    else:
        path = Path(value).expanduser()
        text = path.read_text() if path.exists() else value
    parsed = json.loads(text)
    if isinstance(parsed, dict):
        parsed = parsed.get("arms")
    if not isinstance(parsed, list):
        raise ValueError("--arms-json must be a JSON list or an object with an arms list")
    return parsed


def strategy_metadata_path(exp_id: str, exp_dir: Path | None = None) -> Path:
    return (exp_dir or exp_abcd.EXP_DIR) / exp_id / "strategy.json"


def _command_text(argv: Sequence[str], env: dict[str, str] | None = None) -> str:
    prefix = ""
    if env:
        prefix = " ".join(f"{k}={shlex.quote(v)}" for k, v in env.items()) + " "
    return prefix + shlex.join(list(argv))


def attempt_identity(exp_id: str, arm: dict[str, Any]) -> dict[str, Any]:
    """Fill one arm's attempt run ids and final artifact in place (the scoring unit's identity).

    ONE definition, used by the supervised plan and by the experiment producer's pair arm, so the
    receipt `write_evaluation_result` projects keys its scores by the same member ids either way."""
    arm["member_run_ids"] = [f"{exp_id}:member:{member['member_id']}" for member in arm["members"]]
    arm["synthesis_requested"] = bool(arm.get("synthesize"))
    arm["synthesis_run_id"] = (
        f"{exp_id}:synth:{arm['arm_id']}" if arm["synthesis_requested"] else None
    )
    # A producer pair reuses the incumbent single's run (2026-12-11): that run is part of the pair's
    # cost too, or the pair would read as one review cheaper than it is.
    reused = [f"{exp_id}:member:{arm['reuses_member_id']}"] if arm.get("reuses_member_id") else []
    arm["attempt_run_ids"] = [
        *reused,
        *arm["member_run_ids"],
        *([arm["synthesis_run_id"]] if arm["synthesis_run_id"] else []),
    ]
    arm["planned_attempt_count"] = len(arm["attempt_run_ids"])
    arm["final_artifact_id"] = (
        f"{exp_id}:artifact:{arm['arm_id']}:synth"
        if arm["synthesis_requested"]
        else (
            arm["members"][-1]["member_id"]
            if arm.get("strategy") == "pair"
            else (
                arm["members"][0]["member_id"]
                if len(arm["members"]) == 1
                else f"{exp_id}:artifact:{arm['arm_id']}:member-set"
            )
        )
    )
    return arm


def record_producer_strategy(exp_id: str, *, exp_dir: Path | None = None) -> Path | None:
    """Write `strategy.json` for a producer experiment that fielded a pair arm; None when it did not.

    Reads the arms `exp_abcd.prepare_arms` persisted (their member ids are the ones evaluation scores),
    so `write_evaluation_result` can later project the pair-vs-single comparison on the producer's
    own evaluation. Never launches anything."""
    edir = (exp_dir or exp_abcd.EXP_DIR) / exp_id
    meta = json.loads((edir / "meta.json").read_text())
    arms = [dict(arm) for arm in meta.get("arms") or [] if isinstance(arm, dict)]
    if not any(arm.get("strategy") == "pair" for arm in arms):
        return None
    for arm in arms:
        arm.setdefault("label", f"{arm.get('strategy')}({'+'.join(arm.get('agents') or [])})")
        attempt_identity(exp_id, arm)
    metadata = {
        "schema_version": 2,
        "kind": "strategy_experiment",
        "created_ts": int(time.time()),
        "strategy_aware_auto_launch": True,
        "launched_by": "experiment_producer",
        "repo": meta.get("repo"),
        "spec_file": str(edir / "spec.md"),
        "exp_id": exp_id,
        "task_type": meta.get("task_type") or DEFAULT_TASK_TYPE,
        "hypothesis": None,
        "strategy_arms": arms,
        "implementation_agents": list(meta.get("agents") or []),
        "subject": {"target": meta.get("subject")},
        "scoring_contract": {
            "unit": "strategy_arm",
            "quality_source": "the producer's neutral-judge scores, keyed by each arm's final artifact",
            "cost_source": "sum member implementation runs",
        },
    }
    path = edir / "strategy.json"
    fleet_shapes.write_json_atomic(path, metadata)
    return path


def record_producer_launch(
    exp_id: str,
    target: str,
    arm_id: str,
    *,
    exp_dir: Path | None = None,
) -> dict[str, Any]:
    """Record `strategy.json` and the invocation heartbeat for a producer pair-arm launch.

    Writes the experiment's `strategy.json` (so the producer's own evaluation projects the
    pair-vs-single receipt) and heartbeats `strategy-experiments` at its declared entrypoint
    module. The ref is the experiment id and the metadata carries no `experiment_id` key, because
    the value-chain monitor counts only events without one as production invocations. Never raises:
    the launch already happened, and recording it must not undo or hide that.
    """
    out: dict[str, Any] = {"arm_id": arm_id}
    try:
        path = record_producer_strategy(exp_id, exp_dir=exp_dir)
        out["metadata"] = str(path) if path else None
    except Exception as exc:
        out["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    try:
        import capabilities

        out["heartbeat"] = capabilities.production_heartbeat(
            "strategy-experiments",
            "invocation",
            ref=exp_id,
            metadata={"source": "experiment_producer", "target": target, "arm_id": arm_id},
        )
    except Exception as exc:
        out["heartbeat_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    return out


def build_strategy_plan(
    repo: str,
    spec_file: str,
    exp_id: str,
    arms: Sequence[Any],
    *,
    hypothesis: str | None = None,
    task_type: str = DEFAULT_TASK_TYPE,
    exp_dir: Path | None = None,
    python: str = "python3",
) -> dict[str, Any]:
    normalized = normalize_arms(arms)
    agents = implementation_agents(normalized)
    for arm in normalized:
        attempt_identity(exp_id, arm)
    strategy_args: list[str] = [
        python,
        str(ORCH / "strategy_experiment.py"),
        "--repo",
        repo,
        "--spec-file",
        spec_file,
        "--exp-id",
        exp_id,
    ]
    if hypothesis:
        strategy_args.extend(["--hypothesis", str(hypothesis)])
    else:
        strategy_args.extend(["--arms-json", json.dumps(list(arms), separators=(",", ":"))])
    if task_type:
        strategy_args.extend(["--task-type", task_type])

    active_prepare_args = [*strategy_args, "--prepare", "--confirm-strategy"]
    # Tranche 0 lane B: Use arm-aware prepare-arms command
    arms_json = json.dumps(normalized, separators=(",", ":"))
    exp_abcd_prepare = [
        python,
        str(ORCH / "exp_abcd.py"),
        "prepare-arms",
        repo,
        spec_file,
        exp_id,
        arms_json,
    ]
    status = [python, str(ORCH / "exp_abcd.py"), "status", exp_id]
    collect = [python, str(ORCH / "exp_abcd.py"), "collect", repo, exp_id]
    evaluate = [python, str(ORCH / "exp_abcd.py"), "evaluate", repo, spec_file, exp_id]
    synthesize = [python, str(ORCH / "exp_abcd.py"), "synthesize", repo, exp_id]

    return {
        "kind": "strategy_experiment_plan",
        "strategy_aware_auto_launch": False,
        "repo": repo,
        "spec_file": spec_file,
        "exp_id": exp_id,
        "task_type": task_type or DEFAULT_TASK_TYPE,
        "hypothesis": hypothesis,
        "arms": normalized,
        "implementation_agents": agents,
        "metadata_path": str(strategy_metadata_path(exp_id, exp_dir=exp_dir)),
        "commands": {
            "plan": [*strategy_args, "--json"],
            "active_prepare": active_prepare_args,
            "active_prepare_text": _command_text(
                active_prepare_args,
                env={"ORCH_STRATEGY_EXPERIMENT": "1"},
            ),
            "exp_abcd_prepare": exp_abcd_prepare,
            "status": status,
            "collect": collect,
            "evaluate": evaluate,
            "synthesize": synthesize,
        },
        "active_prepare_guard": {
            "requires_prepare_flag": True,
            "requires_confirm_strategy": True,
            "requires_env": {"ORCH_STRATEGY_EXPERIMENT": "1"},
        },
        "scoring_contract": {
            "unit": "strategy_arm",
            "quality_source": "cross-eval scores plus optional synthesized diff for synthesize=true arms",
            "cost_source": "sum member implementation runs plus synthesis run when present",
            "feedback_followup": "record strategy outcomes via decomposition metadata after collect/evaluate/synthesize",
        },
    }


def strategy_metadata(
    plan: dict[str, Any], *, prepared: dict[str, Any] | None = None
) -> dict[str, Any]:
    metadata = {
        "schema_version": 2,
        "kind": "strategy_experiment",
        "created_ts": int(time.time()),
        "strategy_aware_auto_launch": False,
        "repo": plan["repo"],
        "spec_file": plan["spec_file"],
        "exp_id": plan["exp_id"],
        "task_type": plan["task_type"],
        "hypothesis": plan.get("hypothesis"),
        "strategy_arms": plan["arms"],
        "implementation_agents": plan["implementation_agents"],
        "commands": plan["commands"],
        "scoring_contract": plan["scoring_contract"],
    }
    if prepared is not None:
        metadata["prepared"] = prepared
        metadata["prepared_ts"] = int(time.time())
    if plan.get("subject"):
        metadata["subject"] = plan["subject"]
    return metadata


def prepare_strategy_experiment(
    plan: dict[str, Any],
    *,
    prepare_fn: Callable[
        [str, str, str, list[dict[str, Any]]], dict[str, Any]
    ] = exp_abcd.prepare_arms,
) -> dict[str, Any]:
    """Prepare strategy arms without flattening shared members across arms."""
    metadata_path = Path(plan["metadata_path"])
    metadata_path.parent.mkdir(parents=True, exist_ok=True)
    metadata_path.write_text(json.dumps(strategy_metadata(plan), indent=2, sort_keys=True))

    arms = plan["arms"]
    prepared = prepare_fn(
        plan["repo"],
        plan["spec_file"],
        plan["exp_id"],
        arms,
    )

    metadata_path.write_text(
        json.dumps(strategy_metadata(plan, prepared=prepared), indent=2, sort_keys=True)
    )
    return {
        **plan,
        "prepared": prepared,
        "metadata_written": str(metadata_path),
    }


def prepare_subject_experiment(
    subject: dict[str, Any],
    *,
    exp_id: str,
    agent: str,
    reviewer: str,
    exp_dir: Path | None = None,
    claim_fn: Callable[[str, str], bool] = claims.claim,
    prepare_fn: Callable[
        [str, str, str, list[dict[str, Any]]], dict[str, Any]
    ] = exp_abcd.prepare_arms,
) -> dict[str, Any]:
    """Claim, freeze, then prepare the one explicitly confirmed subject experiment."""
    target = str(subject["target"])
    edir = exp_abcd.exp_paths(exp_id) if exp_dir is None else exp_dir / exp_id
    if (edir / "strategy.json").exists():
        raise RuntimeError(f"experiment already exists; use its followup path: {exp_id}")
    if not claim_fn(target, "research"):
        raise RuntimeError(f"subject claim refused: {target}")
    spec = freeze_subject_spec(subject, edir)
    plan = build_strategy_plan(
        str(subject["repo"]), str(spec), exp_id, subject_arms(agent, reviewer)
    )
    plan["metadata_path"] = str(edir / "strategy.json")
    plan["subject"] = {key: subject[key] for key in ("target", "shape", "broke_later_rate")}
    plan["subject"].update(
        {
            key: subject.get(key)
            for key in ("updated_at", "shape_match_basis", "shapes_generated_at")
        }
    )
    prepared = prepare_strategy_experiment(plan, prepare_fn=prepare_fn)
    meta_path = edir / "meta.json"
    if meta_path.exists():
        meta = json.loads(meta_path.read_text())
        meta["subject"] = plan["subject"]
        meta["frozen_issue_body"] = str(spec)
        meta_path.write_text(json.dumps(meta, indent=2, sort_keys=True))
    pids = [row["pid"] for row in prepared["prepared"].get("launched", []) if row.get("pid")]
    if pids:
        claims.update_metadata(
            target,
            "research",
            pid=0,
            pids=pids,
            refresh_ts=True,
            experiment_id=exp_id,
            lane="research",
            task_type="implement",
        )
    return prepared


def strategy_result_path(state_dir: Path | None = None) -> Path:
    root = state_dir or Path(
        os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator")
    )
    return root / "capability-program" / "strategy-experiment.json"


def publish_trial_result(receipt: dict, metadata: dict) -> Path:
    """An older trial may refresh its archive, but cannot replace the current projection."""
    import fcntl

    path = strategy_result_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    receipt["trial_created_ts"] = metadata["created_ts"]
    rank = (receipt["trial_created_ts"], str(receipt["exp_id"]))
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            previous = json.loads(path.read_text())
        except (OSError, ValueError):
            previous = {}
        previous_rank = (previous.get("trial_created_ts", 0), str(previous.get("exp_id", "")))
        if rank >= previous_rank:
            fleet_shapes.write_json_atomic(path, receipt)
    return path


# THE PAIR TEST (owner decision 2026-12-23). Does an implementer plus a reviewer beat the BEST agent
# working alone? A fair pair is one automatic experiment, reviewed under the current instructions
# (`exp_abcd.PAIR_REVIEW_INSTRUCTIONS`), whose one pair arm and at least two single arms were all scored. A win
# is strictly better than the best single; a tie is not a win. If pairs were no better than either
# single, 11 of 20 happens about 4% of the time. Until 2026-12-23 the test needed a measured cost,
# which no pair ever had, and compared the pair with the MEAN single, so a tie with the best read as a
# pass. This tally is the ONE rule: the renewal probe settles on it and the producer stops on it.
# The count restarted at 0 when the reviewer was told to fix every defect it finds: the pair starts from
# one of the singles it must beat, so a reviewer told to change little could never win.
PAIR_TEST_SINCE = 1798067045  # 2026-12-23T23:04:05Z, the restart
PAIR_TEST_PAIRS = 20
PAIR_TEST_WINS = 11


def pair_against_best_single(receipt: Any) -> tuple[float, float] | None:
    """(pair score, best single score) of a completed receipt; None when it holds no fair comparison."""
    if not isinstance(receipt, dict) or receipt.get("status") != "completed":
        return None
    comparison, scores = receipt.get("comparison") or {}, receipt.get("scores") or {}
    pairs = (comparison.get("pair") or {}).get("arm_ids") or []
    singles = (comparison.get("single") or {}).get("arm_ids") or []
    if len(pairs) != 1 or len(singles) < 2:
        return None
    raw = [scores.get(arm_id) for arm_id in (*pairs, *singles)]
    values = [float(v) for v in raw if isinstance(v, (int, float)) and not isinstance(v, bool)]
    if len(values) != len(raw) or not all(math.isfinite(v) for v in values):
        return None
    return values[0], max(values[1:])


def pair_unchanged(edir: Path) -> bool | None:
    """True when the reviewer returned the implementer's patch byte for byte; None when unrecorded.

    The judges score every patch blind, so an unchanged one gets its own scores and noise could rank
    it above the patch it equals. Both pairs fielded from 2026-12-21 to 12-23 were unchanged."""
    try:
        seeds = sorted(edir.glob("review-seed-*.json"))
        seed = json.loads(seeds[0].read_text()) if len(seeds) == 1 else {}
        delivered = (edir / f"diff-{seed['reviewer']}.patch").read_bytes()
        return hashlib.sha256(delivered).hexdigest() == seed["patch_sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def reviewed_under_other_instructions(edir: Path) -> bool:
    """True when a recorded review seed was launched with instructions other than the current ones. No
    seed yet means the reviewer has not launched, and it will get the current ones."""
    return any(
        (_trial_json(path) or {}).get("instructions") != exp_abcd.PAIR_REVIEW_INSTRUCTIONS
        for path in edir.glob("review-seed-*.json")
    )


def _trial_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def pair_test(exp_dir: Path | None = None, *, now: float | None = None) -> dict[str, Any]:
    """Wins and non-wins over the fair pairs so far, in launch order, and the verdict they give.

    `verdict` is `pass` at PAIR_TEST_WINS wins, `fail` once that is out of reach within
    PAIR_TEST_PAIRS, else None. It is given only once every pair launched before the deciding one is
    settled, so a pair that finishes late cannot turn a `fail` into a `pass`. Only the producer's own
    pairs count: it alone writes the marker that says a pair was judged. `pending` counts the pairs still
    awaiting a score. One that was judged without a fair comparison, or reached a final delivery status
    unjudged, is `unscored`: shown, never counted either way, and never holding the verdict. A pair that
    recorded no end is `unscored` past PRODUCER_FOLLOWUP_DAYS, when the producer stops visiting it.
    Raises OSError when the experiments directory is absent, which is unmeasured and never zero pairs. A
    pair whose reviewer changed nothing is never a win, whatever its score, and `unchanged` counts those
    among the pairs tallied.
    """
    import experiment_producer  # noqa: PLC0415 - it imports this module

    current = time.time() if now is None else now
    fair, pending, unscored = [], [], 0
    for edir in (exp_dir or exp_abcd.EXP_DIR).iterdir():
        try:
            created = json.loads((edir / "strategy.json").read_text())["created_ts"]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if type(created) is not int or created < PAIR_TEST_SINCE:
            continue
        meta = _trial_json(edir / "meta.json") or {}
        if meta.get("producer") != "experiment_producer" or reviewed_under_other_instructions(edir):
            continue
        # The producer writes the receipt, then its marker (once, and never after a final delivery
        # status), then that status. Each is read once and in the opposite order, so a pair judged while
        # this runs reads as pending, never as ended.
        delivery = _trial_json(edir / "producer-delivery.json") or {}
        judged = (edir / "producer-evaluation.json").exists()
        receipt = _trial_json(edir / "strategy-receipt.json")
        outcome = pair_against_best_single(receipt) if judged else None
        if outcome is None:
            if (
                (judged and receipt is not None)
                or delivery.get("status") in experiment_producer.TERMINAL_STATUSES
                or current - created > experiment_producer.PRODUCER_FOLLOWUP_DAYS * 86400
            ):
                unscored += 1
            else:
                pending.append((created, edir.name))
        else:
            same = pair_unchanged(edir) is True
            fair.append((created, edir.name, outcome[0] > outcome[1] and not same, same))
    wins = non_wins = unchanged = 0
    verdict = None
    for launched, name, won, same in sorted(fair)[:PAIR_TEST_PAIRS]:
        wins, non_wins, unchanged = wins + won, non_wins + (not won), unchanged + same
        if pending and min(pending) < (launched, name):
            continue
        if wins >= PAIR_TEST_WINS:
            verdict = "pass"
        elif non_wins > PAIR_TEST_PAIRS - PAIR_TEST_WINS:
            verdict = "fail"
        if verdict:
            break
    return {
        "wins": wins,
        "non_wins": non_wins,
        "unchanged": unchanged,
        "pending": len(pending),
        "unscored": unscored,
        "verdict": verdict,
    }


def refreshable_trials(root: Path, *, now: float, max_age_days: int) -> list[str]:
    candidates = []
    for edir in root.iterdir():
        if not edir.is_dir() or not (edir / "eval-maps.json").exists():
            continue
        try:
            metadata = json.loads((edir / "strategy.json").read_text())
            created = metadata["created_ts"]
            if type(created) is not int or not 0 <= now - created <= max_age_days * 86400:
                continue
            candidates.append((created, edir.name))
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return [name for _, name in sorted(candidates)]


def latest_refreshable_trial(root: Path, *, now: float, max_age_days: int) -> str | None:
    candidates = refreshable_trials(root, now=now, max_age_days=max_age_days)
    return candidates[-1] if candidates else None


def record_failed_trial(exp_id: str, failures: list[dict], *, exp_dir: Path | None = None) -> None:
    """Archive a terminal UNKNOWN instead of rescanning an unevaluable pair forever."""
    edir = (exp_dir or exp_abcd.EXP_DIR) / exp_id
    metadata = json.loads((edir / "strategy.json").read_text())
    receipt: dict[str, Any] = {
        "status": "UNKNOWN",
        "acceptance_status": "UNKNOWN",
        "exp_id": exp_id,
        "unknown_reason": "pair review failed",
        "failed_members": failures,
        "scores": None,
        "comparison": None,
        "costs": {},
    }
    publish_trial_result(receipt, metadata)
    fleet_shapes.write_json_atomic(edir / "strategy-receipt.json", receipt)


def write_scored_result(
    plan: dict[str, Any],
    *,
    scores: dict[str, Any],
    cost_rows: Sequence[dict[str, Any]],
    state_dir: Path | None = None,
    result_path: Path | None = None,
) -> Path:
    """Write the score comparison when every arm has scored; report cost beside it, never through it.

    The SCORE verdict and the COST measure are two quantities. `status` is the score verdict and
    completes when every expected arm carries a finite score from every evaluator. Cost is reported
    per arm and per strategy exactly as measured: a strategy whose arms all carry a whole-run cost
    (feedback.COMPLETE_COST_SOURCES) gets a summed `cost_usd`; any other strategy gets
    `cost_usd: None` with `cost_status: "unmeasured"` and the exact unmeasured attempt ids, never a
    partial or imputed number (CLAUDE.md §2: a partial number is UNMEASURED, not cheap).

    Until 2026-10-13 cost coverage GATED the score verdict, and that was a latched gate: a cursor or
    vibe arm has no complete-source cost (ccusage attributes codex and claude sessions only), so no
    experiment with such an arm could ever reach `completed` — strategy434-20261006 sat UNKNOWN with
    six scored arms and a merged synthesis (PAEM#2352). Nothing could drain it: the drain was a cost
    row no source produces. Now the score verdict completes and the cost line says what it is.
    """
    costs = strategy_arm_costs(plan, cost_rows)
    unmeasured = [arm_id for arm_id, row in costs.items() if row["unmeasured_attempt_run_ids"]]
    expected_arms = {arm["arm_id"] for arm in plan["arms"]}
    score_complete = (
        bool(expected_arms)
        and isinstance(scores, dict)
        and expected_arms <= set(scores)
        and all(
            isinstance(scores[key], (int, float))
            and not isinstance(scores[key], bool)
            and math.isfinite(scores[key])
            and 0 <= scores[key] <= 10
            for key in expected_arms
        )
    )
    status = "completed" if score_complete else "UNKNOWN"
    cost_status = "measured" if not unmeasured else "unmeasured"
    comparison = {}
    if status == "completed":
        for strategy in sorted({str(arm.get("strategy", "unknown")) for arm in plan["arms"]}):
            ids = [arm["arm_id"] for arm in plan["arms"] if arm.get("strategy") == strategy]
            strategy_unmeasured = [key for key in ids if key in unmeasured]
            comparison[strategy] = {
                "instances": len(ids),
                "score_mean": sum(float(scores[key]) for key in ids) / len(ids),
                # measured only when EVERY arm of the strategy is; a partial sum is a wrong number
                "cost_usd": (
                    round(sum(costs[key]["cost_usd"] for key in ids), 8)
                    if not strategy_unmeasured
                    else None
                ),
                "cost_status": "measured" if not strategy_unmeasured else "unmeasured",
                "unmeasured_arm_ids": strategy_unmeasured,
                "arm_ids": ids,
            }
    payload = {
        "schema_version": 1,
        "status": status,
        "exp_id": plan["exp_id"],
        "subject": plan.get("subject"),
        "scores": scores if status == "completed" else None,
        "comparison": comparison if status == "completed" else None,
        "costs": costs,
        "cost_scale": feedback.COST_SCALE,
        "cost_status": cost_status,
        "unmeasured_arm_ids": unmeasured,
        "cost_note": (
            None
            if not unmeasured
            else (
                f"cost unmeasured for {len(unmeasured)} arm(s): no whole-run cost row from "
                f"{'/'.join(sorted(feedback.COMPLETE_COST_SOURCES))}; reported as None, never imputed"
            )
        ),
        "unknown_reason": (None if status == "completed" else "incomplete scored evaluation"),
        "written_ts": int(time.time()),
    }
    path = result_path or strategy_result_path(state_dir)
    fleet_shapes.write_json_atomic(path, payload)
    return path


def write_evaluation_result(
    exp_id: str, evaluators: Sequence[str], *, exp_dir: Path | None = None
) -> Path | None:
    """Project exact v2 evaluation rows and measured costs into the strategy state.

    A missing judge cell writes UNKNOWN; it never manufactures a completed comparison from an
    evaluator process merely having exited. A missing cost row leaves the score verdict standing
    and the cost `unmeasured` (see write_scored_result).
    """
    strategy_path = strategy_metadata_path(exp_id, exp_dir)
    if not strategy_path.exists():
        return None
    metadata = json.loads(strategy_path.read_text())
    arms = metadata.get("strategy_arms") or []
    plan = {"exp_id": exp_id, "arms": arms, "subject": metadata.get("subject")}
    final_to_arm = {str(arm.get("final_artifact_id")): str(arm.get("arm_id")) for arm in arms}
    scores: dict[str, list[float]] = {str(arm["arm_id"]): [] for arm in arms}
    cost_rows: list[dict[str, Any]] = []
    with feedback._conn() as conn:
        for member_id, arm_id in final_to_arm.items():
            rows = conn.execute(
                "SELECT evaluator_id,score FROM evaluations_v2 WHERE experiment_id=? AND implementer_member_id=?",
                (exp_id, member_id),
            ).fetchall()
            by_evaluator = {str(row[0]): row[1] for row in rows}
            if any(
                evaluator not in by_evaluator or by_evaluator[evaluator] is None
                for evaluator in evaluators
            ):
                scores.pop(arm_id, None)
                continue
            scores[arm_id] = [float(by_evaluator[evaluator]) for evaluator in evaluators]
        run_ids = [run_id for arm in arms for run_id in arm.get("attempt_run_ids") or []]
        for run_id in run_ids:
            row = conn.execute(
                "SELECT tokens_in,tokens_out,cost_usd,latency_s,source FROM costs WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if row is not None:
                cost_rows.append(
                    {
                        "run_id": run_id,
                        "tokens_in": row[0],
                        "tokens_out": row[1],
                        "cost_usd": row[2],
                        "latency_s": row[3],
                        "source": row[4],
                    }
                )
    means = {arm_id: sum(values) / len(values) for arm_id, values in scores.items() if values}
    edir = strategy_path.parent
    # Preserve this trial before updating the shared switch-review projection.
    # Reading that shared file back could pick up a concurrent trial's result.
    receipt_path = write_scored_result(
        plan, scores=means, cost_rows=cost_rows, result_path=edir / "strategy-receipt.json"
    )
    receipt = json.loads(receipt_path.read_text())
    promotion_error = None
    try:
        promotion = synthesis_promotion.load_state(edir)
    except (OSError, ValueError, TypeError) as exc:
        promotion = None
        promotion_error = str(exc)[:300]
    receipt["promotion"] = None
    promoted = False
    if promotion is not None:
        candidate = promotion.get("candidate") or {}
        verification = promotion.get("verification") or {}
        candidate_path = edir / synthesis_promotion.CANDIDATE_JSON
        try:
            candidate_artifact = (
                json.loads(candidate_path.read_text()) if candidate_path.exists() else None
            )
        except (OSError, ValueError) as exc:
            candidate_artifact = None
            promotion_error = str(exc)[:300]
        promoted = (
            promotion.get("experiment_id") == exp_id
            and promotion["delivery_phase"]
            in {"candidate_ready", "delegated_or_pr", "merged", "durable"}
            and verification.get("passed") is True
            and bool(verification.get("evidence_hash"))
            and bool(candidate.get("candidate_id"))
            and candidate_artifact == candidate
            and candidate.get("verification_evidence_hash") == verification["evidence_hash"]
            and bool((promotion.get("synthesis") or {}).get("commit"))
            and (candidate.get("synthesis") or {}).get("commit") == promotion["synthesis"]["commit"]
            and (candidate.get("delivery") or {}).get("direct_publication_allowed") is False
        )
        receipt["promotion"] = {
            "delivery_phase": promotion["delivery_phase"],
            "candidate_id": candidate.get("candidate_id"),
            "synthesis_commit": (promotion.get("synthesis") or {}).get("commit"),
            "verification_evidence_hash": verification.get("evidence_hash"),
            "candidate_path": str(candidate_path),
            "verified_candidate": promoted,
        }
    receipt["acceptance_status"] = (
        "completed" if receipt["status"] == "completed" and promoted else "UNKNOWN"
    )
    receipt["promotion_error"] = promotion_error
    publish_trial_result(receipt, metadata)
    fleet_shapes.write_json_atomic(receipt_path, receipt)
    return receipt_path


def refresh_evaluation_result(exp_id: str, *, exp_dir: Path | None = None) -> Path | None:
    """Refresh late cost and promotion evidence without dispatching another judge."""
    if not strategy_metadata_path(exp_id, exp_dir).exists():
        return None
    edir = (exp_dir or exp_abcd.EXP_DIR) / exp_id
    maps = json.loads((edir / "eval-maps.json").read_text())
    if not isinstance(maps, dict) or not maps:
        raise ValueError("strategy receipt requires the original evaluator identities")
    return write_evaluation_result(exp_id, list(maps), exp_dir=exp_dir)


def strategy_arm_costs(
    plan: dict[str, Any], cost_rows: Sequence[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Sum whole-run measured costs; preserve exact gaps for late reconciliation."""
    by_run = {str(row.get("run_id")): row for row in cost_rows if row.get("run_id")}
    measured = {
        run_id
        for run_id, row in by_run.items()
        if row.get("source") in feedback.COMPLETE_COST_SOURCES
        and type(row.get("cost_usd")) in (int, float)
        and math.isfinite(row["cost_usd"])
        and row["cost_usd"] >= 0
    }
    out: dict[str, dict[str, Any]] = {}
    for arm in plan["arms"]:
        attempt_ids = list(arm.get("attempt_run_ids") or [])
        observed = [by_run[run_id] for run_id in attempt_ids if run_id in by_run]
        unmeasured = [run_id for run_id in attempt_ids if run_id not in measured]
        out[arm["arm_id"]] = {
            "attempt_run_ids": attempt_ids,
            "planned_attempt_count": len(attempt_ids),
            "observed_attempt_count": len(observed),
            "missing_attempt_run_ids": [run_id for run_id in attempt_ids if run_id not in by_run],
            "unmeasured_attempt_run_ids": unmeasured,
            "sources": {
                run_id: by_run[run_id].get("source") for run_id in attempt_ids if run_id in by_run
            },
            "tokens_in": (
                None if not observed else sum(int(row.get("tokens_in") or 0) for row in observed)
            ),
            "tokens_out": (
                None if not observed else sum(int(row.get("tokens_out") or 0) for row in observed)
            ),
            "cost_usd": (
                None if unmeasured else round(sum(float(row["cost_usd"]) for row in observed), 8)
            ),
            "latency_s": (
                None
                if not observed
                else sum(float(row.get("latency_s") or 0.0) for row in observed)
            ),
            "final_artifact_id": arm.get("final_artifact_id"),
        }
    return out


def _format_plan(plan: dict[str, Any]) -> str:
    lines = [
        f"Strategy experiment plan: {plan['exp_id']}",
        f"repo: {plan['repo']}",
        f"task_type: {plan['task_type']}",
    ]
    if plan.get("hypothesis"):
        lines.append(f"hypothesis: {plan['hypothesis']}")
    lines.append("arms:")
    for arm in plan["arms"]:
        lines.append(
            f"- {arm['arm_id']}: {arm['label']} "
            f"(agents={','.join(arm['agents'])}, cost={arm['cost_basis']})"
        )
    lines.extend(
        [
            f"implementation agents: {','.join(plan['implementation_agents'])}",
            f"metadata: {plan['metadata_path']}",
            "active prepare:",
            plan["commands"]["active_prepare_text"],
            "follow-up:",
            _command_text(plan["commands"]["status"]),
            _command_text(plan["commands"]["collect"]),
            _command_text(plan["commands"]["evaluate"]),
            _command_text(plan["commands"]["synthesize"]),
        ]
    )
    return "\n".join(lines)


def _build_plan_from_args(args: argparse.Namespace) -> dict[str, Any]:
    hypothesis = None
    task_type = args.task_type or DEFAULT_TASK_TYPE
    if args.hypothesis:
        hyp, arms = load_hypothesis_arms(
            args.hypothesis,
            Path(args.hypotheses_path).expanduser() if args.hypotheses_path else None,
        )
        hypothesis = str(hyp.get("id"))
        task_type = args.task_type or str(hyp.get("task_type") or DEFAULT_TASK_TYPE)
    else:
        arms = read_arms_json(args.arms_json)
    return build_strategy_plan(
        args.repo,
        args.spec_file,
        args.exp_id,
        arms,
        hypothesis=hypothesis,
        task_type=task_type,
    )


def _selftest() -> None:
    para = {"strategy": "parallel", "agents": ["claude", "cursor"], "synthesize": True}
    single = {"strategy": "single", "agents": ["claude"]}
    n_single = normalize_arm(single, 0)
    n_para = normalize_arm(para, 1)
    assert n_single["label"] == "single(claude)", n_single
    assert n_para["label"] == "parallel(claude+cursor+synth)", n_para
    assert implementation_agents([single, para]) == ["claude", "cursor"]
    assert (
        normalize_arm({"parallel": ["codex", "cursor"], "synthesize": True})["strategy"]
        == "parallel"
    )
    try:
        normalize_arm({"strategy": "single", "agents": ["claude", "cursor"]})
        assert False, "invalid single arm should fail"
    except ValueError as exc:
        assert "single strategy" in str(exc), exc

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        spec = tmp / "spec.md"
        spec.write_text("frozen spec")
        hyp_path = tmp / "hypotheses.json"
        hyp, h4_arms = load_hypothesis_arms("H4", hyp_path)
        assert hyp["id"] == "H4" and len(h4_arms) == 2, hyp
        parsed_arms = read_arms_json(json.dumps({"arms": h4_arms}))
        assert parsed_arms == h4_arms
        plan = build_strategy_plan(
            "stranske/Workflows",
            str(spec),
            "strategy-selftest",
            h4_arms,
            hypothesis="H4",
            exp_dir=tmp / "experiments",
        )
        assert plan["strategy_aware_auto_launch"] is False, plan
        assert plan["implementation_agents"] == ["claude", "cursor"], plan
        assert plan["arms"][1]["member_run_ids"] == [
            "strategy-selftest:member:arm-02-parallel-claude-cursor-synth--member-01-claude",
            "strategy-selftest:member:arm-02-parallel-claude-cursor-synth--member-02-cursor",
        ], plan
        assert plan["arms"][1]["planned_attempt_count"] == 3, plan["arms"][1]
        assert "ORCH_STRATEGY_EXPERIMENT=1" in plan["commands"]["active_prepare_text"]
        assert json.loads(plan["commands"]["exp_abcd_prepare"][-1]) == plan["arms"], plan

        captured: dict[str, Any] = {}

        def fake_prepare(
            repo: str, spec_file: str, exp_id: str, arms: list[dict]
        ) -> dict[str, Any]:
            captured.update(
                {
                    "repo": repo,
                    "spec_file": spec_file,
                    "exp_id": exp_id,
                    "arms": arms,
                }
            )
            return {
                "exp_id": exp_id,
                "repo": repo,
                "launched": [member for arm in arms for member in arm["members"]],
            }

        prepared = prepare_strategy_experiment(plan, prepare_fn=fake_prepare)
        assert captured["arms"] == plan["arms"], captured
        metadata_path = Path(prepared["metadata_written"])
        metadata = json.loads(metadata_path.read_text())
        assert metadata["hypothesis"] == "H4", metadata
        assert metadata["prepared"]["launched"][0]["agent"] == "claude", metadata
        costs = strategy_arm_costs(
            plan,
            [
                {
                    "run_id": run_id,
                    "tokens_in": 10,
                    "tokens_out": 5,
                    "cost_usd": 1.0,
                    "source": "ccusage",
                    "latency_s": 2.0,
                }
                for run_id in plan["arms"][1]["attempt_run_ids"]
            ],
        )
        parallel_cost = costs[plan["arms"][1]["arm_id"]]
        assert parallel_cost["observed_attempt_count"] == 3, parallel_cost
        assert parallel_cost["tokens_in"] == 30 and parallel_cost["cost_usd"] == 3.0, parallel_cost

        pair_dir = tmp / "experiments" / "producer-selftest"
        pair_dir.mkdir(parents=True, exist_ok=True)
        (pair_dir / "meta.json").write_text(
            json.dumps(
                {
                    "repo": "stranske/Workflows",
                    "subject": "stranske/Workflows#1",
                    "agents": ["codex", "claude"],
                    "arms": [
                        {
                            "arm_id": "arm-01-pair-codex-claude",
                            "strategy": "pair",
                            "agents": ["claude"],
                            "members": [{"member_id": "m-rev", "agent": "claude"}],
                        }
                    ],
                }
            )
        )
        prev_hb_env = os.environ.pop("ORCH_CAPABILITY_HEARTBEATS", None)
        try:
            launch_rec = record_producer_launch(
                "producer-selftest",
                "stranske/Workflows#1",
                "arm-01-pair-codex-claude",
                exp_dir=tmp / "experiments",
            )
        finally:
            if prev_hb_env is not None:
                os.environ["ORCH_CAPABILITY_HEARTBEATS"] = prev_hb_env
        assert launch_rec["metadata"] == str(pair_dir / "strategy.json"), launch_rec
        assert launch_rec["heartbeat"] is False and "error" not in launch_rec, launch_rec

    print("strategy_experiment.py selftest: OK (plan, normalize, guarded prepare metadata)")


def parse_args(argv: Sequence[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo")
    parser.add_argument("--spec-file")
    parser.add_argument("--exp-id")
    parser.add_argument(
        "--refresh-result",
        action="store_true",
        help="Refresh the saved comparison/promotion receipt without launching agents",
    )
    parser.add_argument("--subject", help="Select a current open, unlinked issue from fleet shapes")
    parser.add_argument(
        "--shapes-path", type=Path, help="Override fleet-shapes.json for subject selection"
    )
    parser.add_argument("--agent", help="Implementation agent for --subject")
    parser.add_argument("--reviewer", help="Reviewer agent for --subject")
    source = parser.add_mutually_exclusive_group()
    source.add_argument(
        "--hypothesis", help="Hypothesis id from experiments/hypotheses.json, e.g. H4"
    )
    source.add_argument("--arms-json", help="JSON list/object or path containing strategy arms")
    parser.add_argument("--hypotheses-path", help="Optional hypotheses JSON path")
    parser.add_argument(
        "--task-type",
        help=f"Task type, default {DEFAULT_TASK_TYPE} or hypothesis value",
    )
    parser.add_argument(
        "--prepare",
        action="store_true",
        help="Launch the underlying exp_abcd prepare phase",
    )
    parser.add_argument("--confirm-strategy", action="store_true", help="Required with --prepare")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    return parser.parse_args(list(argv))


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
            "strategy-experiments", event_type, ref="strategy_experiment.main"
        )
    except Exception:
        pass


def main(argv: Sequence[str]) -> int:
    _capability_heartbeat()
    args = parse_args(argv)
    if args.selftest:
        _selftest()
        return 0
    if args.refresh_result:
        if not args.exp_id or args.prepare or args.subject:
            print(
                "--refresh-result requires --exp-id and cannot prepare a subject", file=sys.stderr
            )
            return 2
        try:
            if refresh_evaluation_result(args.exp_id) is None:
                raise ValueError("strategy experiment metadata not found")
            receipt_path = exp_abcd.EXP_DIR / args.exp_id / "strategy-receipt.json"
            receipt = json.loads(receipt_path.read_text())
            print(
                json.dumps(receipt, indent=2, sort_keys=True)
                if args.json
                else f"{receipt_path}: {receipt['acceptance_status']}"
            )
            return 0 if receipt["acceptance_status"] == "completed" else 1
        except (OSError, ValueError, TypeError) as exc:
            print(f"strategy_experiment.py: {exc}", file=sys.stderr)
            return 1
    if args.subject:
        if not args.exp_id or not args.agent or not args.reviewer:
            print("--subject requires --exp-id, --agent, and --reviewer", file=sys.stderr)
            return 2
        if (
            not args.prepare
            or not args.confirm_strategy
            or os.environ.get("ORCH_STRATEGY_EXPERIMENT") != "1"
        ):
            print(
                "--subject requires --prepare --confirm-strategy and ORCH_STRATEGY_EXPERIMENT=1",
                file=sys.stderr,
            )
            return 2
        try:
            shapes_path = args.shapes_path or (
                Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))
                / "fleet-shapes.json"
            )
            subject = select_subject(shapes_path, target=args.subject)
            plan = prepare_subject_experiment(
                subject, exp_id=args.exp_id, agent=args.agent, reviewer=args.reviewer
            )
            print(json.dumps(plan, indent=2, sort_keys=True) if args.json else _format_plan(plan))
            return 0
        except Exception as exc:
            print(f"strategy_experiment.py: {exc}", file=sys.stderr)
            return 1
    missing = [name for name in ("repo", "spec_file", "exp_id") if not getattr(args, name)]
    if missing:
        print(
            f"missing required args: {', '.join('--' + m.replace('_', '-') for m in missing)}",
            file=sys.stderr,
        )
        return 2
    if not (args.hypothesis or args.arms_json):
        print("one of --hypothesis or --arms-json is required", file=sys.stderr)
        return 2
    try:
        plan = _build_plan_from_args(args)
        if args.prepare:
            if not args.confirm_strategy or os.environ.get("ORCH_STRATEGY_EXPERIMENT") != "1":
                print(
                    "--prepare requires --confirm-strategy and ORCH_STRATEGY_EXPERIMENT=1",
                    file=sys.stderr,
                )
                return 2
            plan = prepare_strategy_experiment(plan)
        if args.json:
            print(json.dumps(plan, indent=2, sort_keys=True))
        else:
            print(_format_plan(plan))
        return 0
    except Exception as exc:
        print(f"strategy_experiment.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
