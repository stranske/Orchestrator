#!/usr/bin/env python3
"""break_premerge.py — deliberate-break-verifier on an agent PR's exact head, before it merges.

WHY THIS EXISTS (owner decision 2026-12-12, deliberate-break-verifier restart, option A). The check
(`local_verify.py`: the tests must pass with the change and fail with only the source change removed)
ran automatically only AFTER merge, in shadow, where nothing acted on its verdict, and the lane hooks
offered it as a paragraph repeating an instruction 292 of 327 issue bodies already carry. The restart
moves it from "tell the agent" to "check the agent, then tell it exactly what is hollow":

  spawn(pr, head)    closer-core calls this in `guarded_merge`, before merge_guard, for every PR it is
                     about to merge. It starts ONE detached `record` run and returns at once: the merge
                     never waits for it and never reads it (no gate, no blocking).
  record(pr, head)   the issue's acceptance spec on the PR's exact head (a PR with no linked issue is
                     its own target, as closer-core keys it), deliberate break measured
                     against the pre-delivery code (keepalive_supervisor._closure_gate's parts:
                     runtime_ac.author_issue_spec + provision.temporary_exact_head_worktree +
                     runtime_ac_gate.recheck_merged). One row per run in STORE. Only the test functions
                     the PR ADDS can be named hollow (`added_test_nodes`); one it edited counts only
                     in its favour. A PR that adds none, or changes no
                     source file beyond settings and lock files (`is_settings_path`), is recorded
                     NOT_APPLICABLE without a run.
  repair_block(ctx)  lane_hooks' preparer for deliberate-break-verifier at closer:repair. Text ONLY when
                     the PR's latest verdict is hollow (no test it adds or edits fails without the
                     change), naming those tests; otherwise None, so no arm is drawn. It writes a
                     `flag` row (arm-neutral: the preparer runs before the arm is drawn).
  rerun_outcome()    the trial's outcome: the first merge-time record of the SAME issue after the arm,
                     measured against the flagged delivery's pre-delivery base, returns PASS with no
                     hollow nodes -> True; hollow -> False; anything else -> unjudged.

The rows live in `$ORCH_STATE_DIR/runtime-ac/premerge-break.jsonl`, beside the post-merge transcripts
they complement; this is lane state read by a preparer and a reader, not a learning source (the Brain's
verifier verdicts are unchanged). Merged PRs that predate the wiring are read from those post-merge
transcripts (squash merge: `HEAD^` is the pre-delivery code, 8 of 8 spot-checked on 2026-12-12).

Kill switch: ORCH_BREAK_PREMERGE=0 stops new runs; the preparer then finds no verdict and adds nothing.
Rollback: revert this module's caller in closer-core and lane_hooks' preparer entry.

Latched-gate check (global CLAUDE.md) for the one cap here, MAX_RUNNING concurrent runs: (1) a run's
lock is removed when it ends (finally), and a lock older than LOCK_STALE_S is ignored and removed by the
next spawn; (2) both happen while the cap is full; (3) the cap counts the lock directory the runs
create, one population; (4) `show` prints running and skipped-busy counts, and a skipped spawn is
retried by the next guarded_merge call on the same head, which the closer makes until it merges.
"""

from __future__ import annotations

import argparse
import ast
import functools
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import local_verify
import worktree_git

STORE_NAME = "premerge-break.jsonl"
ENV_SWITCH = "ORCH_BREAK_PREMERGE"
MAX_RUNNING = 2
LOCK_STALE_S = 3600
# The whole break (green run, run against the base, per-node probe) runs as ONE check under
# runtime_ac's per-check timeout, 120 s unless ORCH_RUNTIME_AC_TIMEOUT says otherwise. Measured
# 2026-12-15 over 280 post-merge break runs: 7 timed out, completed runs p50 8 s, p95 60 s, max 117 s;
# stranske/Orchestrator#1853's took 127 s. This run is detached and nothing waits on it, so it takes a
# longer budget, still well inside LOCK_STALE_S. An explicit ORCH_RUNTIME_AC_TIMEOUT wins.
BREAK_TIMEOUT_S = 600
HOLLOW_VERDICT = "FAIL_HOLLOW"
HOLLOW_NODES = "FAIL_HOLLOW_NODES"
JUDGED_VERDICTS = frozenset({"PASS", HOLLOW_VERDICT, "FAIL_BROKEN", "NOT_APPLICABLE"})
TRIGGERS = ("merge", "repair", "manual")
# Which rule wrote a row. 2 (owner decision 2026-12-23): the PR's own tests are judged, and the PR is
# hollow only when none it adds or edits fails without the change. A hollow verdict from an older rule
# never raises a flag; the PR is judged again.
RULE = 2
_REPAIR_OF = re.compile(r"repair-of=([\w.-]+/[\w.-]+)#(\d+)")
_NODE_LIST = re.compile(r"do not discriminate: (.*?)(?:;|$)")


def _state_dir() -> Path:
    return Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator"))


def store_path() -> Path:
    return _state_dir() / "runtime-ac" / STORE_NAME


def _lock_dir() -> Path:
    return _state_dir() / "runtime-ac" / "premerge-locks"


def _append(row: dict, path: Path | None = None) -> dict:
    p = path or store_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, sort_keys=True) + "\n")
    return row


def records(path: Path | None = None) -> list[dict]:
    p = path or store_path()
    rows: list[dict] = []
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def is_hollow(row: dict) -> bool:
    """A verdict that says some named test passes without the change."""
    if row.get("verdict") == HOLLOW_VERDICT:
        return True
    return row.get("verdict") == "PASS" and row.get("node_verdict") == HOLLOW_NODES


def _stale_flag(row: dict) -> bool:
    """A hollow verdict written under an older rule: it calls for a new run, never for a flag."""
    return is_hollow(row) and row.get("rule") != RULE


def latest(pr_target: str, *, head: str | None = None, path: Path | None = None) -> dict | None:
    """The newest verdict row for this PR (and head, when given)."""
    rows = [
        r
        for r in records(path)
        if r.get("kind", "verdict") == "verdict"
        and r.get("pr") == pr_target
        and (head is None or r.get("head") == head)
    ]
    return max(rows, key=lambda r: float(r.get("ts") or 0)) if rows else None


# ---- GitHub facts -------------------------------------------------------------------------------

_PR_QUERY = """query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){
pullRequest(number:$number){headRefOid baseRefOid state body mergeCommit{oid}
closingIssuesReferences(first:5){nodes{number body repository{nameWithOwner}}}}}}"""


def _gh(args: list[str], timeout: int = 60) -> str:
    done = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=timeout)
    if done.returncode:
        raise RuntimeError(f"gh {' '.join(args[:2])}: {(done.stderr or '').strip()[-200:]}")
    return done.stdout


def pr_facts(pr_target: str) -> dict:
    """Head, comparison base tip, state, merge commit and the issue the PR delivers."""
    repo, number = pr_target.rsplit("#", 1)
    owner, name = repo.split("/", 1)
    data = json.loads(
        _gh(
            [
                "api",
                "graphql",
                "-f",
                f"query={_PR_QUERY}",
                "-F",
                f"owner={owner}",
                "-F",
                f"name={name}",
                "-F",
                f"number={int(number)}",
            ]
        )
    )
    pr = data["data"]["repository"]["pullRequest"]
    issue_target, issue_body = None, ""
    refs = (pr.get("closingIssuesReferences") or {}).get("nodes") or []
    if refs:
        ref = refs[0]
        issue_target = f"{ref['repository']['nameWithOwner']}#{ref['number']}"
        issue_body = ref.get("body") or ""
    else:  # a closer repair PR names its issue in the repair marker
        found = _REPAIR_OF.search(pr.get("body") or "")
        if found:
            issue_target = f"{found.group(1)}#{found.group(2)}"
            issue_body = (
                json.loads(_gh(["api", f"repos/{found.group(1)}/issues/{found.group(2)}"])).get(
                    "body"
                )
                or ""
            )
    return {
        "head": pr.get("headRefOid") or "",
        "state": pr.get("state") or "",
        "merge_commit": (pr.get("mergeCommit") or {}).get("oid") or "",
        "base_oid": pr["baseRefOid"],
        "issue": issue_target,
        "issue_body": issue_body,
    }


# ---- the run ------------------------------------------------------------------------------------


def pr_test_files(files: list[str]) -> list[str]:
    """The Python test files a PR changes: what the deliberate break measures when the issue names
    no test to break."""
    return sorted(
        f
        for f in files
        if f.endswith(".py")
        and (
            f.startswith("tests/")
            or "/tests/" in f
            or Path(f).name.startswith("test_")
            or Path(f).name.endswith("_test.py")
        )
    )


_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.M)


def changed_lines(diff: str) -> set[int]:
    """Head-side line numbers a `git diff -U0` touches. A pure deletion (`+c,0`) touches the lines on
    either side of the gap, so a test whose body only lost lines still counts as changed."""
    lines: set[int] = set()
    for start, count in _HUNK.findall(diff):
        first, n = int(start), 1 if count == "" else int(count)
        lines.update(range(first, first + n) if n else (first, first + 1))
    return lines


def test_nodes_touching(source: str, path: str, lines: set[int]) -> list[str]:
    """pytest node ids (`path::test_x`, `path::Class::test_x`) of the test functions whose lines,
    decorators included, a change touches. Unparseable source names none."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    found: list[str] = []

    def walk(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                walk(node.body, f"{prefix}::{node.name}")
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith(
                "test"
            ):
                first = min([node.lineno, *(d.lineno for d in node.decorator_list)])
                last = node.end_lineno or node.lineno
                if any(first <= line <= last for line in lines):
                    found.append(f"{prefix}::{node.name}")

    walk(tree.body, path)
    return found


def pr_test_nodes(worktree: str | Path, base: str, head: str, paths: list[str]) -> list[str]:
    """The test functions the PR added or changed in its test files. Measured 2026-12-15 on
    stranske/Orchestrator#1853: breaking its three changed test FILES named 84 of 112 nodes hollow,
    nearly all tests that predate the PR and were never about it; a hollow verdict would send a
    repair brief naming them, and the trial's outcome (no hollow node) could never be reached."""
    nodes: list[str] = []
    for rel in paths:
        diff = subprocess.run(
            worktree_git.hardened_argv(
                worktree, ["diff", "-U0", "--no-renames", base, head, "--", rel]
            ),
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        ).stdout
        try:
            source = (Path(worktree) / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        nodes += test_nodes_touching(source, rel, changed_lines(diff))
    return nodes


def added_test_nodes(worktree: str | Path, base: str, nodes: list[str]) -> list[str]:
    """The nodes whose test function does not exist at `base`: the tests a PR adds.

    Read by hand 2026-12-23: none of the four FAIL_HOLLOW verdicts written at merge time since the
    2026-12-12 restart justified sending the PR back. Two judged an old test whose outdated version
    assertion the PR had loosened (stranske/Workflows#5954, #5990) and one judged the issue's whole test
    file (#5988). An edited test may rightly pass on the old code; an added one is there to prove the
    change."""
    known: dict[str, set[str]] = {}
    for rel in dict.fromkeys(node.split("::", 1)[0] for node in nodes):
        shown = subprocess.run(
            worktree_git.hardened_argv(worktree, ["show", f"{base}:{rel}"]),
            capture_output=True,
            timeout=120,
            check=False,
        )
        source = shown.stdout.decode("utf-8", "replace") if shown.returncode == 0 else ""
        lines = set(range(1, source.count("\n") + 2))
        known[rel] = set(test_nodes_touching(source, rel, lines))
    return [node for node in nodes if node not in known[node.split("::", 1)[0]]]


# Files that configure tools or pin versions. Reverting one removes no behaviour a new test could
# prove, so a PR whose only source change is here has nothing for the break to measure
# (stranske/Doc-Lineage#283: regression tests for a fix already merged, plus a pytest marker).
SETTINGS_NAMES = frozenset(
    {
        ".coveragerc",
        ".pre-commit-config.yaml",
        "mypy.ini",
        "package.json",
        "package-lock.json",
        "pyproject.toml",
        "pytest.ini",
        "ruff.toml",
        "setup.cfg",
        "tox.ini",
    }
)


def is_settings_path(path: str) -> bool:
    name = Path(path).name.lower()
    return name in SETTINGS_NAMES or name.endswith(".lock")


def _own_tests_only(spec: dict, nodes: list[str]) -> None:
    """Judge the PR's added tests in place of any break the issue names: an issue names whole files."""
    spec["acceptance_criteria"] = [
        ac
        for ac in spec["acceptance_criteria"]
        if not any(c.get("type") == "deliberate_break" for c in ac["checks"])
    ]
    _pr_tests_criterion(spec, nodes)


def _pr_tests_criterion(spec: dict, paths: list[str]) -> None:
    """Add the fallback criterion: the PR's own changed tests must fail against the pre-change code.
    Same check shape as runtime_ac.author_issue_spec's issue-named deliberate break."""
    taken = {str(ac.get("id")) for ac in spec["acceptance_criteria"]}
    n = next(i for i in range(1, len(taken) + 2) if f"AC{i}" not in taken)
    statement = "The PR's own changed tests fail against the pre-change code (deliberate break)"
    spec["acceptance_criteria"].append(
        {
            "id": f"AC{n}",
            "statement": statement,
            "evidence_required": ["deliberate_break", "test_output"],
            "checks": [
                {
                    "id": f"AC{n}-BREAK",
                    "type": "deliberate_break",
                    "name": statement,
                    "test_cmd": "python3 -m pytest -p no:cov " + shlex.join(paths),
                    "test_paths": list(paths),
                    "base_ref": "origin/main",
                    "confidence": 0.7,
                }
            ],
        }
    )


def _run_gate(
    pr_target: str, issue: dict, head: str, base: str | None, *, issue_tests: bool = False
) -> dict:
    """keepalive_supervisor._closure_gate's parts, with the pre-delivery base made explicit: the merge
    base for an unmerged head, or `base` (a flagged delivery's pre-delivery commit) for a re-run.
    `issue_tests` breaks the tests the issue names, else those the PR changed: the reading
    partitioned_review pre-registered for its own trial, which must not change under it."""
    import provision
    import runtime_ac
    import runtime_ac_gate

    body = issue.get("body") or ""
    match = re.search(r"(?ims)^#{1,6}\s+Acceptance Criteria\s*\n(.*?)(?=^#{1,6}\s|\Z)", body)
    spec = runtime_ac.author_issue_spec(
        issue["target"], "## Acceptance Criteria\n" + match[1] if match else "", target=pr_target
    )
    with provision.temporary_exact_head_worktree(pr_target, head) as worktree:
        actual = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if actual.returncode or actual.stdout.strip() != head:
            raise RuntimeError("checkout does not match the PR head")
        if base_oid := issue.get("base_oid"):
            comparison_base = subprocess.run(
                worktree_git.hardened_argv(worktree, ["merge-base", base_oid, head]),
                capture_output=True,
                text=True,
                timeout=120,
                check=True,
            ).stdout.strip()
        else:
            comparison_base = runtime_ac_gate._merge_base(worktree)
        changed = subprocess.run(
            worktree_git.hardened_argv(
                worktree, ["diff", "--name-only", "-z", "--no-renames", comparison_base, head, "--"]
            ),
            capture_output=True,
            timeout=120,
            check=True,
        ).stdout
        files = [os.fsdecode(path) for path in changed.split(b"\0") if path]
        # A flagged delivery's source can be absent from the repair's own diff.
        if not issue.get("rerun_of"):
            source = local_verify.source_paths(files)
            if not source:
                return {"result": "NOT_APPLICABLE", "reason": "the PR changes no source file"}
            if not issue_tests and all(is_settings_path(p) for p in source):
                return {
                    "result": "NOT_APPLICABLE",
                    "reason": "the PR changes only settings or lock files",
                }
        base_sha = comparison_base
        if base:
            resolved = subprocess.run(
                ["git", "-C", str(worktree), "rev-parse", base],
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            if resolved.returncode:
                raise RuntimeError(f"cannot resolve the pre-delivery base {base}")
            base_sha = resolved.stdout.strip()
        tests_from, added = "pr", None
        if issue_tests and any(
            c.get("type") == "deliberate_break"
            for ac in spec["acceptance_criteria"]
            for c in ac["checks"]
        ):
            tests_from = "issue"
        else:
            present = [f for f in pr_test_files(files) if (Path(worktree) / f).is_file()]
            nodes = pr_test_nodes(worktree, comparison_base, head, present)
            if not issue_tests:
                # Against `base_sha`: a repair that rewrites the test its flagged delivery added is judged.
                # Edited tests stay in the run: one that fails without the change proves it
                # (stranske/Manager-Mosaic#260 proved its fix with new cases on an old test).
                added = added_test_nodes(worktree, base_sha, nodes)
                if not added:
                    return {
                        "result": "NOT_APPLICABLE",
                        "reason": "the PR adds no Python test function",
                    }
            elif not nodes:
                return {"result": "UNRUNNABLE", "reason": "no changed test function to break"}
            (_pr_tests_criterion if issue_tests else _own_tests_only)(spec, nodes)
        allow_commands = runtime_ac_gate.env_flag(os.environ, "ORCH_RUNTIME_AC_ALLOW_COMMANDS")
        preset = os.environ.get("ORCH_RUNTIME_AC_TIMEOUT")
        if preset is None:
            os.environ["ORCH_RUNTIME_AC_TIMEOUT"] = str(BREAK_TIMEOUT_S)
        try:
            with runtime_ac_gate._state_free_environment():
                gate = runtime_ac_gate.recheck_merged(
                    spec,
                    worktree,
                    allow_command_checks=allow_commands,
                    base_ref=base_sha,
                )
        finally:
            if preset is None:
                os.environ.pop("ORCH_RUNTIME_AC_TIMEOUT", None)
        gate["base"] = base_sha
        gate["tests_from"] = tests_from
        gate["added_nodes"] = added
        return gate


def _break_rows(gate: dict) -> list[dict]:
    try:
        rows = json.loads(gate.get("transcript") or "")["check_results"]
    except (TypeError, ValueError, KeyError):
        return []
    return [r for r in rows if r.get("type") == "deliberate_break"]


def _summarise(rows: list[dict], added: list[str] | None = None) -> dict:
    """One verdict from the issue's break checks: hollow wins (any hollow test is the finding), then
    a broken candidate, then PASS; nodes from every row. With `added` (rule 2) only the test functions
    the PR adds are named, and a PASS is never hollow. Read 2026-12-23: of the four tests read by hand
    that PASS PRs added and that also pass on the old code, three guard what must not change (valid
    input still imports, stranske/Manager-Mosaic#260's shape), as a good delivery's tests do."""
    proofs = [r.get("deliberate_break_result") or {} for r in rows]
    verdicts = [str(p.get("verdict") or "ERROR") for p in proofs]
    nodes: list[str] = []
    for p, r in zip(proofs, rows):
        named = p.get("hollow_nodes")
        if isinstance(named, list):
            nodes += [str(n) for n in named]
        elif p.get("verdict") in (HOLLOW_VERDICT, "PASS"):
            nodes += _nodes_from_reason(str(r.get("reason") or ""))
    node_verdicts = [str(p.get("node_verdict") or "") for p in proofs]
    if added is not None:
        nodes = [n for n in nodes if n.split("[", 1)[0] in added]
    for verdict in (HOLLOW_VERDICT, "FAIL_BROKEN", "ERROR", "PASS", "NOT_APPLICABLE"):
        if verdict in verdicts:
            break
    else:
        verdict = "ERROR"
    named_hollow = bool(nodes) or HOLLOW_NODES in node_verdicts
    if added is not None:
        named_hollow = verdict == HOLLOW_VERDICT
    return {
        "verdict": verdict,
        "node_verdict": HOLLOW_NODES if named_hollow else None,
        "hollow_nodes": list(dict.fromkeys(nodes))[:20],
        "reason": "; ".join(str(r.get("reason") or "") for r in rows if r.get("reason"))[:1500],
    }


def _nodes_from_reason(reason: str) -> list[str]:
    """local_verify names up to five hollow nodes in its reason (`... do not discriminate: a, b`)."""
    found = _NODE_LIST.search(reason)
    if not found:
        return []
    return [n.strip() for n in found.group(1).split(",") if "::" in n]


def _merge_parent(pr_target: str) -> str | None:
    """The pre-delivery commit of a merged PR: its merge commit's first parent (REST, two reads)."""
    repo, number = pr_target.rsplit("#", 1)
    sha = _gh(["api", f"repos/{repo}/pulls/{number}", "--jq", ".merge_commit_sha"]).strip()
    if not sha or sha == "null":
        return None
    parent = _gh(["api", f"repos/{repo}/commits/{sha}", "--jq", ".parents[0].sha"]).strip()
    return parent if parent and parent != "null" else None


def _flagged_base(
    issue: str,
    pr_target: str,
    path: Path | None,
    parent_fn: Callable[[str], str | None] | None = None,
) -> tuple[str | None, str | None]:
    """When this PR is a repair of a DIFFERENT flagged PR of the same issue, the re-run is measured
    against that delivery's pre-delivery code: its recorded base, or its merge commit's parent."""
    flags = [
        r
        for r in records(path)
        if r.get("kind") == "flag" and r.get("issue") == issue and r.get("pr") != pr_target
    ]
    if not flags:
        return None, None
    flag = max(flags, key=lambda r: float(r.get("ts") or 0))
    base = flag.get("base") or None
    if not base and flag.get("pr"):
        # a flag taken from a post-merge transcript carries no base; the repair's own merge base
        # already contains the flagged delivery, so measuring against it would re-flag good tests
        try:
            base = (parent_fn or _merge_parent)(str(flag["pr"]))
        except Exception:  # noqa: BLE001 - unknown base falls back to the merge base, as before
            base = None
    return base, flag.get("pr")


def record(
    pr_target: str,
    head: str | None = None,
    *,
    trigger: str = "manual",
    facts_fn: Callable[[str], dict] | None = None,
    gate_fn: Callable[..., dict] | None = None,
    parent_fn: Callable[[str], str | None] | None = None,
    now: float | None = None,
    path: Path | None = None,
    issue_tests: bool = False,
) -> dict:
    """Run the check on the PR's exact head and append one verdict row. Never raises."""
    row: dict[str, Any] = {
        "kind": "verdict",
        "ts": time.time() if now is None else now,
        "pr": pr_target,
        "head": head,
        "trigger": trigger,
        "source": "premerge",
    }
    try:
        facts = (facts_fn or pr_facts)(pr_target)
        head = str(head or facts.get("head") or "")
        if not facts.get("issue"):
            # A PR with no linked issue is its own target, as closer-core keys it (`repo#<pr>`, 38 of
            # the 41 such PRs measured 2026-12-14): the closer:repair arm is drawn on that key, so the
            # flag and the outcome reader must use it too. Measured on the first live days: 48 of 132
            # verdict rows were UNRUNNABLE "no linked issue". With no issue body the break measures the
            # PR's own tests (tests_from "pr").
            facts = {**facts, "issue": pr_target, "issue_body": ""}
            row["issue_from"] = "pr"
        row.update(head=head, issue=facts.get("issue"), state=facts.get("state"))
        base, flagged_pr = _flagged_base(str(facts["issue"]), pr_target, path, parent_fn)
        if flagged_pr:
            row["rerun_of"] = flagged_pr
        gate = (gate_fn or functools.partial(_run_gate, issue_tests=issue_tests))(
            pr_target,
            {
                "target": facts["issue"],
                "body": facts.get("issue_body") or "",
                "base_oid": facts.get("base_oid"),
                "rerun_of": flagged_pr,
            },
            head,
            base,
        )
        row["base"] = gate.get("base")
        if not issue_tests:
            row["rule"] = RULE
        if gate.get("tests_from"):
            row["tests_from"] = gate["tests_from"]
        rows = _break_rows(gate)
        if gate.get("result") == "NOT_APPLICABLE":
            row.update(verdict="NOT_APPLICABLE", reason=gate["reason"])
        elif not rows:
            row.update(
                verdict="UNRUNNABLE", reason=str(gate.get("reason") or "no break check")[:300]
            )
        else:
            row.update(_summarise(rows, gate.get("added_nodes")))
    except Exception as exc:  # noqa: BLE001 - a run that cannot finish is recorded, never raised
        row.update(verdict="ERROR", reason=f"{type(exc).__name__}: {str(exc)[:300]}")
    return _append(row, path)


def _running(now: float) -> list[Path]:
    alive = []
    for lock in _lock_dir().glob("*.lock"):
        try:
            if now - lock.stat().st_mtime > LOCK_STALE_S:
                lock.unlink(missing_ok=True)
                continue
        except OSError:
            continue
        alive.append(lock)
    return alive


def spawn(
    pr_target: str,
    head: str | None = None,
    *,
    trigger: str = "merge",
    env: dict | None = None,
    popen: Callable[..., Any] | None = None,
    path: Path | None = None,
) -> str:
    """Start one detached `record` run for (PR, head) and return at once. Never raises.

    Returns disabled / recorded (this head already has a verdict) / running / busy / spawned / error.
    """
    try:
        environ = os.environ if env is None else env
        if environ.get(ENV_SWITCH, "1") == "0":
            return "disabled"
        known = latest(pr_target, head=head, path=path) if head else None
        if known and not _stale_flag(known):
            return "recorded"
        now = time.time()
        _lock_dir().mkdir(parents=True, exist_ok=True)
        slug = re.sub(r"[^A-Za-z0-9]+", "_", pr_target) + "-" + (head or "head")[:12]
        lock = _lock_dir() / f"{slug}.lock"
        if lock.exists() and now - lock.stat().st_mtime <= LOCK_STALE_S:
            return "running"
        if len(_running(now)) >= MAX_RUNNING:
            _append(
                {
                    "kind": "skipped",
                    "ts": now,
                    "pr": pr_target,
                    "head": head,
                    "trigger": trigger,
                    "reason": "busy",
                },
                path,
            )
            return "busy"
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        argv = [
            sys.executable,
            str(Path(__file__).resolve()),
            "record",
            pr_target,
            "--trigger",
            trigger,
            "--lock",
            str(lock),
        ]
        if head:
            argv += ["--head", head]
        try:
            log = (_state_dir() / "runtime-ac" / "premerge-break.log").open("a")
            (popen or subprocess.Popen)(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                cwd=str(Path(__file__).resolve().parent),
                start_new_session=True,
                env={**environ},
            )
        except Exception:
            # no child holds this reservation; a started child's own exit drains it otherwise
            lock.unlink(missing_ok=True)
            raise
        return "spawned"
    except Exception as exc:  # noqa: BLE001 - never stops a merge
        return f"error: {type(exc).__name__}: {str(exc)[:120]}"


# ---- readers ------------------------------------------------------------------------------------


def _postmerge_row(pr_target: str, paths: list[str] | None) -> dict | None:
    """A merged PR's verdict from the post-merge runtime-AC transcripts (pre-wiring PRs). Their
    local_verify predates NOT_APPLICABLE, so a hollow verdict on a PR with no source file is dropped
    here, by the same predicate."""
    root = _state_dir() / "runtime-ac"
    needle = f'"target": "{pr_target}"'
    best: dict | None = None
    for f in root.glob("post-merge-*.txt"):
        try:
            with f.open(encoding="utf-8") as fh:
                if needle not in fh.read(400):
                    continue
            doc = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        rows = [r for r in doc.get("check_results") or [] if r.get("type") == "deliberate_break"]
        if not rows:
            continue
        ts = float(doc.get("generated_at") or 0)
        if best is None or ts > best["ts"]:
            best = {
                "kind": "verdict",
                "ts": ts,
                "pr": pr_target,
                "source": "post_merge",
                "trigger": "post_merge",
                **_summarise(rows),
            }
    if best and is_hollow(best) and paths is not None and not local_verify.source_paths(paths):
        best.update(verdict="NOT_APPLICABLE", node_verdict=None, hollow_nodes=[])
    return best


def finding(pr_target: str, *, paths: list[str] | None = None, path: Path | None = None) -> dict:
    """{state: none|judged, row}. `none`: no verdict exists for this PR anywhere."""
    row = latest(pr_target, path=path)
    if row is not None and _stale_flag(row):
        return {"state": "none", "row": row}
    if row is not None and row.get("verdict") in JUDGED_VERDICTS:
        return {"state": "judged", "row": row}
    post = _postmerge_row(pr_target, paths)
    if post is not None and not _stale_flag(post):
        return {"state": "judged", "row": post}
    return {"state": "pending" if row is not None else "none", "row": row}


REPAIR_BLOCK = (
    "The deliberate-break check (local_verify) ran on {pr}'s head against the code before the "
    "change. No test the PR adds or edits fails without the change, so nothing in it proves the "
    "change. The tests it adds:\n{nodes}\n"
    "Make at least one test fail when only the source change is reverted (a test that guards "
    "behaviour the change must keep may stay as it is), and put the break -> revert output in the PR body. The closer re-runs the same check "
    "on the head it merges."
)


def repair_block(context: dict, *, path: Path | None = None, spawn_fn=None) -> str | None:
    """lane_hooks' preparer for deliberate-break-verifier: text only for a hollow verdict."""
    target, pr = str(context.get("target") or ""), context.get("pr")
    if "#" not in target or not isinstance(pr, int):
        return None  # opener:start (no PR yet) and every non-PR context: no arm
    pr_target = f"{target.rsplit('#', 1)[0]}#{pr}"
    paths = context.get("paths")
    found = finding(pr_target, paths=paths if isinstance(paths, list) else None, path=path)
    if found["state"] == "none":
        (spawn_fn or spawn)(pr_target, trigger="repair")  # the next repair attempt can read it
        return None
    row = found["row"]
    if found["state"] != "judged" or not is_hollow(row):
        return None
    nodes = row.get("hollow_nodes") or []
    _flag(target, pr_target, row, path)
    listed = "\n".join(f"- `{n}`" for n in nodes) or (
        f"- (node ids not recorded; the check said: {str(row.get('reason') or '')[:400]})"
    )
    return REPAIR_BLOCK.format(pr=pr_target, nodes=listed)


def _flag(issue: str, pr_target: str, row: dict, path: Path | None) -> None:
    """Remember which delivery was flagged for this issue, once per (issue, PR, verdict row)."""
    base = row.get("base")
    seen = any(
        r.get("kind") == "flag" and r.get("issue") == issue and r.get("pr") == pr_target
        for r in records(path)
    )
    if seen:
        return
    _append(
        {
            "kind": "flag",
            "ts": time.time(),
            "issue": issue,
            "pr": pr_target,
            "verdict": row.get("verdict"),
            "node_verdict": row.get("node_verdict"),
            "source": row.get("source"),
            "rule": row.get("rule"),
            "head": row.get("head"),
            "hollow_nodes": row.get("hollow_nodes"),
            "base": base,
        },
        path,
    )


def rerun_outcome(path: Path | None = None) -> Callable[[str, int], bool | None]:
    """The trial's outcome for an issue armed at `since`: the first merge-time verdict of the same
    issue after it. PASS with no hollow nodes -> True; hollow -> False; anything else -> None."""
    rows = sorted(
        (
            r
            for r in records(path)
            if r.get("kind", "verdict") == "verdict" and r.get("trigger") == "merge"
        ),
        key=lambda r: float(r.get("ts") or 0),
    )

    def read(target: str, since: int) -> bool | None:
        for r in rows:
            if r.get("issue") != target or float(r.get("ts") or 0) < since:
                continue
            if r.get("verdict") not in (HOLLOW_VERDICT, "PASS"):
                continue  # unrunnable, error or not applicable: the next merge may judge it
            return not is_hollow(r)
        return None

    return read


def show(path: Path | None = None) -> dict:
    rows = records(path)
    verdicts: dict[str, int] = {}
    for r in rows:
        if r.get("kind", "verdict") == "verdict":
            verdicts[str(r.get("verdict"))] = verdicts.get(str(r.get("verdict")), 0) + 1
    return {
        "verdict_rows": verdicts,
        "flags": sum(r.get("kind") == "flag" for r in rows),
        "flags_current_rule": sum(r.get("kind") == "flag" and r.get("rule") == RULE for r in rows),
        "skipped_busy": sum(r.get("kind") == "skipped" for r in rows),
        "running": len(_running(time.time())) if _lock_dir().exists() else 0,
    }


def _selftest() -> None:
    saved_state = os.environ.get("ORCH_STATE_DIR")
    try:
        with tempfile.TemporaryDirectory(prefix="break-premerge-selftest-") as tmp:
            os.environ["ORCH_STATE_DIR"] = tmp
            _selftest_body(Path(tmp))
    finally:
        if saved_state is None:
            os.environ.pop("ORCH_STATE_DIR", None)
        else:
            os.environ["ORCH_STATE_DIR"] = saved_state
    print(
        "break_premerge.py selftest: OK (applicability, hollow-only preparer w/ break->revert, "
        "re-run against the flagged base, outcome reader, kill switch, cap with stale drain)"
    )


def _raise_gate(*_a: object) -> dict:
    raise ZeroDivisionError("selftest: a gate that raises")


def _selftest_body(tmp: Path) -> None:
    if True:
        store = tmp / "store.jsonl"
        hollow_gate = {
            "base": "b" * 40,
            "transcript": json.dumps(
                {
                    "check_results": [
                        {
                            "type": "deliberate_break",
                            "reason": "x",
                            "deliberate_break_result": {
                                "verdict": "FAIL_HOLLOW",
                                "hollow_nodes": ["t.py::a"],
                            },
                        }
                    ]
                }
            ),
        }
        pass_gate = {
            "transcript": json.dumps(
                {
                    "check_results": [
                        {"type": "deliberate_break", "deliberate_break_result": {"verdict": "PASS"}}
                    ]
                }
            )
        }

        def facts(files, issue="o/r#1"):
            return lambda _pr: {
                "head": "h" * 40,
                "files": files,
                "issue": issue,
                "issue_body": "## Acceptance Criteria\n- x",
            }

        # A PR with no linked issue is its own target (closer-core's `repo#<pr>` key): it is run with
        # no issue body, and the whole trial chain (flag, arm target, outcome) reads that key.
        seen_issue: list = []

        def issue_gate(pr: str, issue: dict, head: str, base: str | None) -> dict:
            seen_issue.append((issue["target"], issue["body"]))
            return hollow_gate

        own = record(
            "o/r#8",
            trigger="merge",
            facts_fn=facts(["src/a.py"], issue=None),
            gate_fn=issue_gate,
            now=500,
            path=store,
        )
        assert seen_issue == [("o/r#8", "")], seen_issue
        assert own["issue"] == "o/r#8" and own["issue_from"] == "pr", own
        assert own["verdict"] == "FAIL_HOLLOW", own
        assert repair_block({"target": "o/r#8", "pr": 8}, path=store, spawn_fn=lambda *a, **k: 1)
        record(
            "o/r#8",
            "f" * 40,
            trigger="merge",
            facts_fn=facts(["src/a.py"], issue=None),
            gate_fn=lambda *a: pass_gate,
            now=700,
            path=store,
        )
        assert rerun_outcome(store)("o/r#8", 600) is True
        # A hollow verdict names its nodes and drives the preparer; a PASS draws no arm.
        flagged = record(
            "o/r#2",
            trigger="merge",
            facts_fn=facts(["src/a.py"]),
            gate_fn=lambda *a: hollow_gate,
            now=1000,
            path=store,
        )
        assert flagged["verdict"] == "FAIL_HOLLOW" and flagged["hollow_nodes"] == ["t.py::a"]
        text = repair_block({"target": "o/r#1", "pr": 2}, path=store, spawn_fn=lambda *a, **k: 1)
        assert text and "`t.py::a`" in text, text
        record("o/r#3", facts_fn=facts(["src/a.py"]), gate_fn=lambda *a: pass_gate, path=store)
        assert (
            repair_block({"target": "o/r#1", "pr": 3}, path=store, spawn_fn=lambda *a, **k: 1)
            is None
        )
        # No PR (opener:start) -> no arm; no verdict anywhere -> spawn, no arm.
        assert repair_block({"target": "o/r#1"}, path=store) is None
        spawned = []
        assert (
            repair_block(
                {"target": "o/r#1", "pr": 77},
                path=store,
                spawn_fn=lambda *a, **k: spawned.append(a),
            )
            is None
        )
        assert spawned == [("o/r#77",)], spawned
        # The repair PR of the same issue is re-run against the flagged delivery's base.
        seen_base: list = []

        def seeing_gate(pr: str, issue: dict, head: str, base: str | None) -> dict:
            seen_base.append(base)
            return pass_gate

        repaired = record(
            "o/r#5",
            trigger="merge",
            facts_fn=facts(["tests/t.py", "src/a.py"]),
            gate_fn=seeing_gate,
            now=2000,
            path=store,
        )
        assert seen_base == ["b" * 40] and repaired["rerun_of"] == "o/r#2", (seen_base, repaired)
        read = rerun_outcome(store)
        assert read("o/r#1", 0) is False  # the first merge-time verdict after 0 is the hollow one
        assert read("o/r#1", 1500) is True, rows_dump(store)
        assert read("o/r#404", 0) is None
        # DELIBERATE BREAK -> REVERT: without the hollow check the preparer would speak on a PASS.
        global is_hollow
        saved = is_hollow
        is_hollow = lambda row: True  # noqa: E731
        try:
            assert (
                repair_block({"target": "o/r#1", "pr": 3}, path=store, spawn_fn=lambda *a, **k: 1)
                is not None
            )
        finally:
            is_hollow = saved
        # The kill switch and the cap.
        assert spawn("o/r#6", "c" * 40, env={ENV_SWITCH: "0"}, path=store) == "disabled"
        assert spawn("o/r#2", "h" * 40, env={}, path=store) == "recorded"
        calls = []
        assert (
            spawn("o/r#6", "c" * 40, env={}, popen=lambda *a, **k: calls.append(a), path=store)
            == "spawned"
            and calls
        )
        assert spawn("o/r#6", "c" * 40, env={}, popen=lambda *a, **k: 1, path=store) == "running"
        assert spawn("o/r#7", "d" * 40, env={}, popen=lambda *a, **k: 1, path=store) == "spawned"
        assert spawn("o/r#10", "e" * 40, env={}, popen=lambda *a, **k: 1, path=store) == "busy"
        assert show(store)["skipped_busy"] == 1
        # A stale lock is drained by the next spawn, so a dead run cannot hold the cap.
        for lock in _lock_dir().glob("*.lock"):
            os.utime(lock, (0, 0))
        assert spawn("o/r#10", "e" * 40, env={}, popen=lambda *a, **k: 1, path=store) == "spawned"


def rows_dump(path: Path) -> str:
    return "\n".join(json.dumps(r) for r in records(path))


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if "--selftest" in argv:
        _selftest()
        return 0
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record", help="run the check on a PR head and append its verdict")
    rec.add_argument("pr")
    rec.add_argument("--head")
    rec.add_argument("--trigger", choices=TRIGGERS, default="manual")
    rec.add_argument("--lock")
    sub.add_parser("show", help="counts: verdicts, flags, skipped-busy, running")
    args = ap.parse_args(argv)
    if args.cmd == "show":
        print(json.dumps(show(), indent=2))
        return 0
    try:
        print(json.dumps(record(args.pr, args.head, trigger=args.trigger)))
    finally:
        if args.lock:
            Path(args.lock).unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
