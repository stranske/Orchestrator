#!/usr/bin/env python3
"""Paired replay trial for brief-level capabilities (part of `abcd-experiment`; owner decisions 2026-12-02/03).

WHY. A capability that changes what a coding agent is TOLD (a block added to its brief) cannot be judged
from the lanes in useful time: one decision point sees ~4-9 situations a day at a ~65% base rate, and a
10-point uplift needs ~182 judged per arm. This GENERATES the situations instead: closed fleet issues whose
merged PR touched every test the issue names. The 2026-12-02/03 run (159 pairs, runtime-ac-checks) reached
its verdict overnight: 93 against 78 passed, 18 of 21 discordant pairs for the capability, p 0.0007.

DESIGN.
  situation   a closed issue, its single merged PR, the PR's base (first parent) and merge commits, and the
              test commands the issue names (lane_hooks._issue_commands).
  controls    run before any agent: the commands FAIL at base + the PR's test files and PASS at the merge
              commit. Anything else cannot tell arms apart and is dropped, with the reason named.
  arm         a set of capabilities whose preparers (lane_hooks.PREPARERS) are appended to one brief:
              exp_abcd.implement_prompt(issue) + an environment note + each preparer's text. An arm whose
              preparer has nothing to add for an issue is not run for that issue (not applicable).
  run         one agent implements the issue from the base commit in a fresh depth-1 clone with no remote
              (no future history), through the dispatcher's own launch path. It is scored by overlaying the
              merged PR's test files and running the named commands. The clone is then removed; its log and
              its diff against the base stay beside it (disk: 118 GB from 330 issues on 2026-12-03).
  pair        the same issue and the SAME agent under two arms. Arms of one issue share an agent, so
              issue difficulty and agent ability cancel; different issues run on different agents at once.
  trial       a BASELINE arm and CANDIDATE capabilities, each candidate run as baseline + candidate, all
              compared with the one shared baseline run (k candidates cost k + 1 runs per issue, not 2k).
              Every arm run is stored once in arms.jsonl and reused by any later trial that needs it.
  verdict     per candidate: one-sided exact sign test on discordant pairs, Holm-adjusted across the
              trial's candidates; per-agent counts, because the effect is backend fit (2026-12-03: cursor
              +8, vibe +6, gemini +1, muse 0).

An arm in which the agent changed nothing is an infrastructure failure, not a verdict: it never counts.
Replay runs are NOT recorded in the Brain (learning-loop integrity: reconstructed work, not live outcomes).

  replay_trial.py select [--since DATE]                 candidates from the fleet (read-only GitHub)
  replay_trial.py controls [--jobs N]                   controls for every candidate without one
  replay_trial.py run --baseline a,b --candidates x,y --agents p,q [--jobs N] [--every-agent] [--limit K]
  replay_trial.py report --baseline a,b --candidates x,y
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from math import comb
from pathlib import Path
from typing import Any, Callable, Iterable

DATA = (
    Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator")) / "replay-trial"
)
VENVS = Path.home() / ".cache" / "orch-replay" / "venvs"
AGENT_TIMEOUT = 30 * 60
TEST_TIMEOUT = 10 * 60
DIFF_CAP = 5_000_000
MAX_ATTEMPTS = 2
SINCE = "2026-09-15T00:00:00Z"
MODES = {
    "cursor": "composer",
    "vibe": "full",
    "muse": "full",
    "gemini": "full",
    "claude": "full",
    "codex": "full",
}
TEST_PATH = re.compile(r"(^|/)(tests?|testing)/|(^|/)test_[^/]*\.py$|_test\.py$|(^|/)conftest\.py$")
ENV_NOTE = (
    "A Python environment with this repository's dependencies is first on PATH (`python3`); "
    "the project itself is importable from this directory."
)
LEGACY_ARMS = {"A": (), "B": ("runtime-ac-checks",)}  # results.jsonl of the 2026-12-02 trial


def _p(name: str) -> Path:
    return DATA / name


# --------------------------------------------------------------------------- storage


def load(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def append(path: Path, row: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def arm_name(caps: Iterable[str]) -> str:
    caps = sorted(set(caps))
    return "+".join(caps) if caps else "none"


def legacy_arm_rows(rows: list[dict]) -> list[dict]:
    """The 2026-12-02 trial stored one row per PAIR (arms A and B); spread it into one row per arm."""
    out = []
    for r in rows:
        for side, caps in LEGACY_ARMS.items():
            d = (r.get("detail") or {}).get(side) or {}
            out.append(
                {
                    "key": r["key"],
                    "idx": r.get("idx"),
                    "agent": r["agent"],
                    "ts": r.get("ts"),
                    "arm": arm_name(caps),
                    "caps": sorted(caps),
                    "pass": bool(d.get("pass")),
                    "changed": bool(d.get("changed")),
                    "scorer_error": scorer_error(d.get("nodes") or {}),
                    "minutes": d.get("minutes"),
                    "legacy": True,
                }
            )
    return out


def arm_rows() -> list[dict]:
    rows = load(_p("arms.jsonl"))
    seen = {(r["key"], r["agent"], r["arm"]) for r in rows}
    # results.jsonl first: a pair re-run after an infrastructure failure is in both files, and the
    # re-run (results.jsonl) is the one that counts. One row per (issue, agent, arm), first wins.
    out = list(rows)
    for r in legacy_arm_rows(load(_p("results.jsonl")) + load(_p("infra-failures.jsonl"))):
        k = (r["key"], r["agent"], r["arm"])
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


def scorer_error(nodes: dict) -> bool:
    """pytest exit 3 is an INTERNAL error: the scorer's environment failed, not the agent's code
    (2026-12-03: a deprecation warning raised as an error by the rebuilt venv)."""
    return any(str((n or {}).get("rc")) == "3" for n in nodes.values())


def counts(r: dict) -> bool:
    """An arm run is evidence when the agent changed something and the scorer itself worked."""
    failed = r.get("scorer_error") or scorer_error(
        r.get("nodes") or {}
    )  # rows from before the flag
    return bool(r.get("changed")) and not failed


# --------------------------------------------------------------------------- the brief


def preparers() -> dict[str, Callable[[dict], str | None]]:
    import lane_hooks

    return dict(lane_hooks.PREPARERS)


def brief(
    c: dict,
    caps: Iterable[str],
    prep: dict[str, Callable[[dict], str | None]] | None = None,
    implement: Callable[[str], str] | None = None,
) -> str | None:
    """The agent's brief for this arm, or None when any capability in it has nothing to add here."""
    prep = preparers() if prep is None else prep
    if implement is None:
        import exp_abcd

        implement = exp_abcd.implement_prompt
    target = f"{c['repo']}#{c['issue']}"
    text = implement(f"GitHub issue {target}: {c['title']}\n\n{c['body']}") + "\n\n" + ENV_NOTE
    for cap in sorted(set(caps)):
        fn = prep.get(cap)
        block = fn({"target": target, "issue_body": c["body"], "lane": "opener"}) if fn else None
        if not block:
            return None
        text += "\n\n" + block
    return text


# --------------------------------------------------------------------------- planning


def trial_arms(
    baseline: Iterable[str], candidates: Iterable[str], include_all: bool
) -> list[tuple[str, ...]]:
    base = tuple(sorted(set(baseline)))
    cands = [c for c in dict.fromkeys(candidates) if c not in base]
    arms = [base] + [tuple(sorted(set(base) | {c})) for c in cands]
    if include_all and len(cands) > 1:
        arms.append(tuple(sorted(set(base) | set(cands))))
    return list(dict.fromkeys(arms))


def plan(
    usable: list[tuple[int, dict]],
    rows: list[dict],
    arms: list[tuple[str, ...]],
    agents: list[str],
    *,
    every_agent: bool = False,
    applicable: Callable[[dict, tuple[str, ...]], bool] = lambda c, a: True,
) -> list[tuple[int, str, tuple[str, ...]]]:
    """(candidate index, agent, arm) runs still needed. An issue keeps the agent it already ran with, so a
    new arm pairs with the stored ones; an issue whose agent is not offered now waits for a later run.
    """
    # An arm run counts once it changed something and was scored. A run that changed nothing, or whose
    # scorer itself failed (an infrastructure failure either way), is retried, at most MAX_ATTEMPTS in all, so one crash never removes an issue for good.
    tries: dict[tuple[str, str, str], int] = {}
    have = set()
    for r in rows:
        k = (r["key"], r["agent"], r["arm"])
        tries[k] = tries.get(k, 0) + 1
        if counts(r) or tries[k] >= MAX_ATTEMPTS:
            have.add(k)
    used: dict[str, list[str]] = {}
    for r in rows:
        used.setdefault(r["key"], [])
        if r["agent"] not in used[r["key"]]:
            used[r["key"]].append(r["agent"])
    todo, n = [], 0
    for idx, c in usable:
        key = f"{c['repo']}#{c['issue']}"
        if every_agent:
            mine = list(agents)
        elif used.get(key):
            mine = [a for a in used[key][:1] if a in agents]
        else:
            mine, n = [agents[n % len(agents)]], n + 1
        live = [a for a in arms if applicable(c, a)]
        if len(live) < 2:  # nothing to compare with the baseline here
            continue
        for agent in mine:
            todo += [(idx, agent, a) for a in live if (key, agent, arm_name(a)) not in have]
    return todo


# --------------------------------------------------------------------------- statistics


def sign_p(better: int, discordant: int) -> float | None:
    """One-sided exact sign test: P(X >= better | n = discordant, p = 1/2)."""
    if discordant <= 0:
        return None
    return sum(comb(discordant, i) for i in range(better, discordant + 1)) / 2**discordant


def holm(ps: dict[str, float | None]) -> dict[str, float | None]:
    known = sorted((p, k) for k, p in ps.items() if p is not None)
    out: dict[str, float | None] = {k: None for k, p in ps.items() if p is None}
    running, m = 0.0, len(known)
    for i, (p, k) in enumerate(known):
        running = max(running, min(1.0, (m - i) * p))
        out[k] = running
    return out


def compare(
    rows: list[dict],
    base: tuple[str, ...],
    cand: tuple[str, ...],
    valid_keys: set[str] | None = None,
) -> dict:
    """Pairs of (issue, agent) holding both arms with a change in each. With `valid_keys`, only issues
    whose current control is usable count: a pair on an issue whose control is stale is not evidence.
    """
    by: dict[tuple[str, str], dict[str, dict]] = {}
    for r in rows:
        if valid_keys is not None and r["key"] not in valid_keys:
            continue  # a retried arm: its run that changed something is the one that counts
        slot = by.setdefault((r["key"], r["agent"]), {})
        if r["arm"] not in slot or (counts(r) and not counts(slot[r["arm"]])):
            slot[r["arm"]] = r
    b, c = arm_name(base), arm_name(cand)
    out: dict[str, Any] = {
        "pairs": 0,
        "base_passed": 0,
        "cand_passed": 0,
        "better": 0,
        "worse": 0,
        "infra": 0,
        "agents": {},
    }
    for (key, agent), arms in by.items():
        if b not in arms or c not in arms:
            continue
        rb, rc = arms[b], arms[c]
        if not (counts(rb) and counts(rc)):
            out["infra"] += 1
            continue
        a = out["agents"].setdefault(agent, [0, 0, 0])
        out["pairs"] += 1
        a[0] += 1
        out["base_passed"] += rb["pass"]
        out["cand_passed"] += rc["pass"]
        a[1] += rb["pass"]
        a[2] += rc["pass"]
        if rc["pass"] and not rb["pass"]:
            out["better"] += 1
        elif rb["pass"] and not rc["pass"]:
            out["worse"] += 1
    out["discordant"] = out["better"] + out["worse"]
    out["p"] = sign_p(out["better"], out["discordant"])
    return out


def report(
    rows: list[dict],
    baseline: Iterable[str],
    candidates: Iterable[str],
    include_all: bool = False,
    controls: list[dict] | None = None,
    valid_keys: set[str] | None = None,
) -> list[str]:
    arms = trial_arms(baseline, candidates, include_all)
    base, rest = arms[0], arms[1:]
    results = {arm_name(a): compare(rows, base, a, valid_keys) for a in rest}
    adjusted = holm({k: v["p"] for k, v in results.items()})
    lines = []
    for name, r in results.items():
        p, q = r["p"], adjusted[name]
        lines.append(
            f"replay trial {name} vs {arm_name(base)}: pairs {r['pairs']} ({r['infra']} with an arm that "
            f"changed nothing or whose scorer failed, not counted); discordant {r['discordant']}; better {r['better']}, worse "
            f"{r['worse']}; one-sided p {'n/a' if p is None else f'{p:.4f}'}, Holm "
            f"{'n/a' if q is None else f'{q:.4f}'}; passed {r['cand_passed']} against {r['base_passed']}"
        )
        for agent, (n, pb, pc) in sorted(r["agents"].items()):
            lines.append(f"  {agent}: {n} pairs, {pc} against {pb} passed")
    if controls is not None:
        controls = list({r["key"]: r for r in controls}.values())  # the latest control per issue
        usable = sum(1 for r in controls if r.get("usable"))
        lines.append(f"controls: {usable} usable of {len(controls)} checked")
        for why in sorted({r.get("why", "") for r in controls if not r.get("usable")}):
            lines.append(
                f"  dropped ({sum(1 for r in controls if r.get('why') == why)}): {why[:120]}"
            )
    return lines


# --------------------------------------------------------------------------- GitHub and git (live only)


def sh(argv, cwd=None, env=None, timeout=600, check=True):
    r = subprocess.run(
        argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout, errors="replace"
    )
    if check and r.returncode:
        raise RuntimeError(f"{argv[:4]} rc={r.returncode}: {(r.stderr or r.stdout)[-400:]}")
    return r


def slug(repo_or_key: str) -> str:
    return repo_or_key.replace("/", "__")


def provision(repo: str, sha: str, dest: Path) -> Path:
    """A fresh clone holding exactly `sha` and none of its future: no remote, depth 1."""
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    sh(["git", "init", "-q"], cwd=dest)
    sh(["git", "remote", "add", "origin", f"https://github.com/{repo}"], cwd=dest)
    sh(["git", "fetch", "-q", "--depth", "1", "origin", sha], cwd=dest, timeout=900)
    sh(["git", "checkout", "-q", "-b", "replay", "FETCH_HEAD"], cwd=dest)
    sh(["git", "remote", "remove", "origin"], cwd=dest)
    sh(["git", "config", "user.email", "replay@localhost"], cwd=dest)
    sh(["git", "config", "user.name", "replay"], cwd=dest)
    return dest


def venv(repo: str) -> Path:
    """One dependency environment per repo, built from main; the project itself is NOT installed (the arm's
    own code is imported through PYTHONPATH). Every declared dependency is installed in one go, else one at
    a time, so one unavailable (private) package cannot leave the environment empty."""
    import tomllib

    v = VENVS / slug(repo)
    if (v / ".replay-ready").exists():
        return v
    src = VENVS / (slug(repo) + "-src")
    if not (src / ".git").exists():
        provision(
            repo, sh(["gh", "api", f"repos/{repo}/commits/HEAD", "-q", ".sha"]).stdout.strip(), src
        )
    if v.exists():
        shutil.rmtree(v)
    v.parent.mkdir(parents=True, exist_ok=True)
    pyver, specs = "3.12", []
    if (src / "pyproject.toml").exists():
        data = tomllib.loads((src / "pyproject.toml").read_text())
        proj = data.get("project", {})
        m = re.search(r"(3\.\d+)", str(proj.get("requires-python", "")))
        if m and tuple(map(int, m.group(1).split("."))) > (3, 12):
            pyver = m.group(1)
        specs += proj.get("dependencies", [])
        for extra in proj.get("optional-dependencies", {}).values():
            specs += extra
        for group in data.get("dependency-groups", {}).values():
            specs += [g for g in group if isinstance(g, str)]
    for req in sorted(src.glob("requirements*.txt")):
        specs += [
            ln.split("#")[0].strip()
            for ln in req.read_text().splitlines()
            if ln.strip() and not ln.strip().startswith(("#", "-"))
        ]
    specs += [
        "pytest",
        "pytest-cov",
        "pytest-timeout",
        "pytest-xdist",
        "pytest-asyncio",
        "hypothesis",
    ]
    specs = list(dict.fromkeys(sp for sp in specs if sp))
    sh(["uv", "venv", "-q", "--python", pyver, str(v)])
    py = str(v / "bin" / "python")
    if sh(
        ["uv", "pip", "install", "-q", "--python", py, *specs], check=False, timeout=2400
    ).returncode:
        for sp in specs:
            sh(["uv", "pip", "install", "-q", "--python", py, sp], check=False, timeout=900)
    (v / ".replay-ready").write_text("\n".join(specs))
    return v


def venv_id(v: Path) -> str | None:
    """Identity of a built environment: its ready marker's write time, new on every rebuild. A control
    measured under another environment says nothing about this one (2026-12-03: 20 controls kept from
    before a rebuild passed at the merge commit under the old venv and fail under the new one)."""
    try:
        return str((v / ".replay-ready").stat().st_mtime_ns)
    except OSError:
        return None


def current_controls(controls: list[dict], cands: list[dict]) -> dict[str, dict]:
    """The latest control per issue, kept only if it was measured under the repo's current venv."""
    repo = {f"{c['repo']}#{c['issue']}": c["repo"] for c in cands}
    latest: dict[str, dict] = {}
    for r in controls:
        latest[r["key"]] = r
    out = {}
    for key, r in latest.items():
        if key not in repo:
            continue
        now_id = venv_id(VENVS / slug(repo[key]))
        if now_id is None:
            continue
        # Rows written before the id was recorded: valid when measured after the environment was built.
        same = (
            r.get("venv") == now_id
            if r.get("venv")
            else float(r.get("ts") or 0) * 1e9 >= int(now_id)
        )
        if same:
            out[key] = r
    return out


def env_for(v: Path, tree: Path) -> dict:
    e = dict(os.environ)
    e["PATH"] = f"{v}/bin:" + e.get("PATH", "")
    e["VIRTUAL_ENV"] = str(v)
    e["PYTHONPATH"] = f"{tree}:{tree}/src"
    e.pop("PYTHONHOME", None)
    return e


def pr_test_files(repo: str, pr: int) -> list[str]:
    out = sh(
        [
            "gh",
            "api",
            "--paginate",
            f"repos/{repo}/pulls/{pr}/files",
            "--jq",
            '.[] | select(.status != "removed") | .filename',
        ]
    ).stdout.split()
    return [p for p in out if TEST_PATH.search(p)]


def overlay(tree: Path, repo: str, merge: str, files: list[str]) -> None:
    for path in files:
        raw = subprocess.run(
            [
                "gh",
                "api",
                f"repos/{repo}/contents/{path}?ref={merge}",
                "-H",
                "Accept: application/vnd.github.raw",
            ],
            capture_output=True,
        )
        if raw.returncode == 0:
            (tree / path).parent.mkdir(parents=True, exist_ok=True)
            (tree / path).write_bytes(raw.stdout)


def score(tree: Path, commands: list[str], v: Path) -> dict:
    nodes = {}
    for cmd in commands:
        try:
            r = subprocess.run(
                cmd,
                shell=True,
                cwd=tree,
                env=env_for(v, tree),
                capture_output=True,
                text=True,
                errors="replace",
                timeout=TEST_TIMEOUT,
            )
            nodes[cmd] = {"rc": r.returncode, "tail": (r.stdout + r.stderr)[-600:]}
        except subprocess.TimeoutExpired:
            nodes[cmd] = {"rc": "timeout", "tail": ""}
    return {
        "pass": bool(nodes) and all(n["rc"] == 0 for n in nodes.values()),
        "scorer_error": scorer_error(nodes),
        "nodes": nodes,
    }


def select(repos: list[str], since: str = SINCE) -> list[dict]:
    """Closed-completed issues naming runnable test commands, closed by exactly one merged PR."""
    import lane_hooks

    q = """query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){issue(number:$n){body
     closedByPullRequestsReferences(first:5,includeClosedPrs:false){nodes{number merged
      mergeCommit{oid parents(first:2){nodes{oid}}} files(first:100){nodes{path}}}}}}}"""
    out = []
    for repo in repos:
        owner, name = repo.split("/")
        raw = sh(
            [
                "gh",
                "api",
                "--paginate",
                f"repos/{repo}/issues?state=closed&since={since}&per_page=100",
                "--jq",
                '.[] | select(.pull_request|not) | select(.state_reason=="completed") '
                "| {n:.number,t:.title,b:.body,c:.closed_at}",
            ],
            timeout=900,
        ).stdout
        for it in (json.loads(ln) for ln in raw.splitlines() if ln.strip()):
            if (it["c"] or "") < since:
                continue
            cmds = lane_hooks._issue_commands(
                {"target": f"{repo}#{it['n']}", "issue_body": it["b"] or ""}
            )
            if not cmds:
                continue
            files = sorted(
                {m.split("::")[0] for c in cmds for m in re.findall(r"(\S+\.py)::\S+", c)}
            )
            try:
                d = json.loads(
                    sh(
                        [
                            "gh",
                            "api",
                            "graphql",
                            "-f",
                            f"query={q}",
                            "-F",
                            f"o={owner}",
                            "-F",
                            f"r={name}",
                            "-F",
                            f"n={it['n']}",
                        ]
                    ).stdout
                )
            except Exception:  # noqa: BLE001 - an unreadable issue is skipped, not guessed
                continue
            prs = [
                p
                for p in d["data"]["repository"]["issue"]["closedByPullRequestsReferences"]["nodes"]
                if p["merged"] and p["mergeCommit"]
            ]
            if len(prs) != 1:
                continue
            p = prs[0]
            touched = {f["path"] for f in p["files"]["nodes"]}
            parents = [x["oid"] for x in p["mergeCommit"]["parents"]["nodes"]]
            if not parents or not files or not all(f in touched for f in files):
                continue
            out.append(
                {
                    "repo": repo,
                    "issue": it["n"],
                    "title": it["t"],
                    "body": it["b"] or "",
                    "closed": it["c"],
                    "pr": p["number"],
                    "merge": p["mergeCommit"]["oid"],
                    "base": parents[0],
                    "commands": cmds,
                    "test_files": files,
                    "tests_touched": True,
                }
            )
    return out


def run_controls(idx: int, c: dict) -> dict:
    key = f"{c['repo']}#{c['issue']}"
    row: dict[str, Any] = {"idx": idx, "key": key, "ts": time.time()}
    work = DATA / "runs" / slug(key)
    try:
        v = venv(c["repo"])
        row["venv"] = venv_id(v)
        files = pr_test_files(c["repo"], c["pr"])
        base = provision(c["repo"], c["base"], work / "control-base")
        overlay(base, c["repo"], c["merge"], files)
        merged = provision(c["repo"], c["merge"], work / "control-merge")
        row.update(
            test_files=files,
            base=score(base, c["commands"], v)["pass"],
            merge=score(merged, c["commands"], v)["pass"],
        )
        row["usable"] = row["base"] is False and row["merge"] is True
        row["why"] = (
            "ok"
            if row["usable"]
            else (
                "passes at base (not discriminating)"
                if row["base"]
                else "fails at the merged fix here (environment)"
            )
        )
    except Exception as exc:  # noqa: BLE001 - a broken control drops the issue, named
        row.update(usable=False, why=f"control error: {exc}"[:300])
    finally:
        for d in ("control-base", "control-merge"):
            shutil.rmtree(work / d, ignore_errors=True)
    append(_p("controls.jsonl"), row)
    return row


def run_arm(idx: int, c: dict, agent: str, caps: tuple[str, ...], test_files: list[str]) -> dict:
    import adapters
    import dispatcher

    key = f"{c['repo']}#{c['issue']}"
    name = arm_name(caps)
    work = DATA / "runs" / slug(key)
    tree = provision(c["repo"], c["base"], work / f"{agent}-{name}")
    log = work / f"{agent}-{name}.log"
    v = venv(c["repo"])
    text = brief(c, caps)
    if text is None:  # planned arms are applicable; a changed issue body is not
        raise RuntimeError(f"{name} has nothing to add to {key} now")
    argv = adapters.build_command(
        agent, text, MODES[agent], cwd=tree, commits_in_worktree=True, record_use=False
    )
    # The dispatcher's launch path (exp_abcd._wrapped): its PATH, the agent's runtime and auth preludes,
    # with this repo's dependency environment first on PATH for every arm alike.
    cmd = (
        f'{dispatcher._path_prefix()}; export PATH={shlex.quote(str(v))}/bin:"$PATH" '
        f"VIRTUAL_ENV={shlex.quote(str(v))} PYTHONPATH={shlex.quote(f'{tree}:{tree}/src')}; "
        f"({dispatcher._agent_runtime_prelude(agent)}{dispatcher._auth_prelude(agent)}{shlex.join(argv)})"
    )
    t0 = time.time()
    try:
        with log.open("w") as fh:
            rc: Any = subprocess.run(
                ["bash", "-lc", cmd],
                cwd=tree,
                stdout=fh,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                timeout=AGENT_TIMEOUT,
            ).returncode
    except subprocess.TimeoutExpired:
        rc = "timeout"
    minutes = round((time.time() - t0) / 60, 1)
    try:
        head = sh(["git", "rev-parse", "HEAD"], cwd=tree).stdout.strip()
        changed = (
            bool(sh(["git", "status", "--porcelain"], cwd=tree).stdout.strip()) or head != c["base"]
        )
        sh(["git", "add", "-A"], cwd=tree, check=False)
        diff = subprocess.run(
            ["git", "diff", "--cached", c["base"]], cwd=tree, capture_output=True
        ).stdout
        (work / f"{agent}-{name}.diff").write_bytes(diff[:DIFF_CAP])
        overlay(tree, c["repo"], c["merge"], test_files)
        s = score(tree, c["commands"], v)
    finally:
        shutil.rmtree(tree, ignore_errors=True)
    row = {
        "key": key,
        "idx": idx,
        "agent": agent,
        "arm": name,
        "caps": list(caps),
        "ts": time.time(),
        "rc": rc,
        "minutes": minutes,
        "changed": changed,
        **s,
    }
    append(_p("arms.jsonl"), row)
    return row


# --------------------------------------------------------------------------- CLI


def _caps(text: str) -> list[str]:
    return [c for c in (text or "").split(",") if c]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select")
    s.add_argument("--repos", required=True, help="comma-separated owner/name")
    s.add_argument("--since", default=SINCE)
    c = sub.add_parser("controls")
    c.add_argument("--jobs", type=int, default=4)
    for name in ("run", "report"):
        p = sub.add_parser(name)
        p.add_argument("--baseline", default="")
        p.add_argument("--candidates", required=True)
        p.add_argument("--include-all", action="store_true")
        if name == "run":
            p.add_argument("--agents", required=True)
            p.add_argument("--jobs", type=int, default=3)
            p.add_argument("--every-agent", action="store_true")
            p.add_argument("--limit", type=int, default=0)
    a = ap.parse_args(argv)
    cands = json.loads(_p("usable.json").read_text()) if _p("usable.json").exists() else []
    if a.cmd == "select":
        found = select(a.repos.split(","), a.since)
        _p("usable.json").parent.mkdir(parents=True, exist_ok=True)
        _p("usable.json").write_text(json.dumps(found, indent=1))
        print(f"candidates {len(found)}")
        return 0
    if a.cmd == "controls":
        done = current_controls(load(_p("controls.jsonl")), cands)
        todo = [(i, x) for i, x in enumerate(cands) if f"{x['repo']}#{x['issue']}" not in done]
        for repo in dict.fromkeys(x["repo"] for _, x in todo):
            venv(repo)
        with cf.ThreadPoolExecutor(a.jobs) as ex:
            for row in ex.map(lambda t: run_controls(*t), todo):
                print(row["key"], row["usable"], row["why"], flush=True)
        return 0
    controls = load(_p("controls.jsonl"))
    ok = {k: r for k, r in current_controls(controls, cands).items() if r.get("usable")}
    if a.cmd == "report":
        print(
            "\n".join(
                report(
                    arm_rows(),
                    _caps(a.baseline),
                    _caps(a.candidates),
                    a.include_all,
                    list(current_controls(controls, cands).values()),
                    set(ok),
                )
            )
        )
        return 0
    usable = [(i, x) for i, x in enumerate(cands) if f"{x['repo']}#{x['issue']}" in ok]
    arms = trial_arms(_caps(a.baseline), _caps(a.candidates), a.include_all)
    runs = plan(
        usable,
        arm_rows(),
        arms,
        _caps(a.agents),
        every_agent=a.every_agent,
        applicable=lambda x, arm: brief(x, arm, implement=lambda s: s) is not None,
    )
    runs = runs[: a.limit or None]
    print(f"runs to do: {len(runs)}", flush=True)
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        futs = {
            ex.submit(
                run_arm,
                i,
                cands[i],
                agent,
                arm,
                ok[f"{cands[i]['repo']}#{cands[i]['issue']}"]["test_files"],
            ): (i, agent, arm)
            for i, agent, arm in runs
        }
        for f in cf.as_completed(futs):
            try:
                r = f.result()
                print(
                    r["key"],
                    r["agent"],
                    r["arm"],
                    "pass" if r["pass"] else "fail",
                    "" if r["changed"] else "(no change)",
                    flush=True,
                )
            except Exception as exc:  # noqa: BLE001 - one broken run never stops the trial
                print("run error", futs[f], str(exc)[:200], flush=True)
    print(
        "\n".join(
            report(
                arm_rows(),
                _caps(a.baseline),
                _caps(a.candidates),
                a.include_all,
                list(current_controls(controls, cands).values()),
                set(ok),
            )
        )
    )
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(main())
