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

An arm in which the agent changed nothing (no diff against the base), whose scorer failed (pytest exit
3), or that crashed before it was scored is an infrastructure failure, not a verdict: it never counts and
is retried (MAX_ATTEMPTS in all). A test command that runs past TEST_TIMEOUT is FAILING evidence: the
issue's control showed the merged fix passing those commands inside that limit, so an arm whose tests
hang did not deliver a working fix.

Every control and arm row records the dependency environment it was scored in (`venv`) and a fingerprint
of its replay inputs (`fp`: base and merge commits, commands). A row counts only while both match the
issue's current ones, so a rebuilt environment or a re-selected issue never pairs old evidence with new.
Rows written before those fields existed count when they were written after the environment was built
and after usable.json was last written.

Replay runs are NOT recorded in the Brain (learning-loop integrity: reconstructed work, not live outcomes).

  replay_trial.py --selftest                            hermetic checks (no GitHub, no agents)
  replay_trial.py select --repos owner/name[,...] [--since DATE]   candidates (read-only GitHub)
  replay_trial.py controls [--jobs N]                   controls for every candidate without one
  replay_trial.py run --baseline a,b --candidates x,y --agents p,q [--jobs N] [--every-agent] [--limit K]
  replay_trial.py report --baseline a,b --candidates x,y
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from math import comb
from pathlib import Path
from typing import Any, Callable, Iterable

DATA = (
    Path(os.environ.get("ORCH_STATE_DIR", Path.home() / ".codex" / "orchestrator")) / "replay-trial"
)
# Dependency environments live WITH the trial's state, never in a cache directory. Every stored row is
# tied to the build it was scored in (`venv_id`), so an environment is evidence infrastructure, not a
# cache: on 2026-12-10 a disk sweep removed ~/.cache/orch-replay/venvs at 09:24Z as "rebuilt on demand",
# and from then on no stored control or arm counted, silently (report printed 0 pairs).
VENVS = DATA / "venvs"
NOT_A_CACHE = (
    "Replay-trial dependency environments (src/replay_trial.py). NOT A CACHE: every stored control and\n"
    "arm row counts only while the environment it was scored in still exists unchanged, so removing one\n"
    "voids that repo's evidence. To free space, ask the trial's owner; `replay_trial.py report` prints\n"
    "each environment's state.\n"
)
AGENT_TIMEOUT = 30 * 60
TEST_TIMEOUT = 10 * 60
DIFF_CAP = 5_000_000
FETCH_TIMEOUT = 120
# The 2026-12-02 code read usable.json, then provisioned the clone (git steps, each with a timeout: fetch
# 900 s, six others 600 s) and only then opened the arm's log. The remaining steps were in-process
# (build the brief and the agent's argv: no network, no subprocess); 900 s for them is an ALLOWANCE,
# not a measurement. Sensitivity on 2026-12-03: 142 of 150 dated pairs pass at 1.5 h, 17 at 7.5 h.
LEGACY_READ_BOUND = 900 + 6 * 600 + 900
MAX_ATTEMPTS = 2
# A run that failed to REACH GitHub before its agent started (the merged tests' download, or the base
# clone's fetch) says nothing about the arm and spent no agent time, so it never uses up an attempt
# (2026-12-10 04:58-05:12Z: 19 of 22 playbook arms failed on connection resets in 14 minutes, each
# spending half of its arm's MAX_ATTEMPTS). It is retried by the next `run`, once per run, never in a loop.
# Only a NETWORK failure qualifies: a fetch that reached GitHub and failed locally (unpack-objects,
# disk) or a download GitHub answered with 404 is an ordinary crash and still counts (review, #1662).
TRANSPORT_PREFIXES = ("overlay: ", "['git', 'fetch'", "Command '['git', 'fetch'")
NETWORK_FAILURE = re.compile(
    r"timed out|RPC failed|Connection reset|connection refused|early EOF|unexpected disconnect|"
    r"Could not resolve|Failed to connect|TLS handshake|SSL|"
    r"Operation timed out|i/o timeout|no such host|HTTP 50[234]|\bEOF\b|"
    r"dns error|failed to lookup address|nodename nor servname|error connecting to|"
    # GitHub REFUSED to answer (the account's API budget, shared with every session): nothing about
    # the arm or the issue, no agent time spent. 2026-12-10 14:5xZ: 133 controls in minutes.
    # (the tail of GitHub's rate-limit reply, all an older overlay row kept of it)
    r"API rate limit exceeded|secondary rate limit|on scraping GitHub",
    re.I,
)


class TransportError(RuntimeError):
    """GitHub could not be reached before the agent started (see is_network_failure)."""


def diagnostic(message: str) -> str:
    """The part of a stored failure that came from git or gh, never a file name or argv: the text
    after `rc=N:`, or `timed out` for a timeout. A path such as tests/test_ssl.py is not a diagnostic
    (review, #1662)."""
    message = message or ""
    got = re.search(r"\brc=\S+?: (.*)", message, re.S)
    if got:
        return got.group(1)
    return "timed out" if re.search(r"timed out after \d+", message) else ""


def is_network_failure(message: str) -> bool:
    """`message` is a diagnostic already (stderr), or a stored failure line (see diagnostic)."""
    return bool(NETWORK_FAILURE.search(diagnostic(message) or message or ""))


def transport_failure(r: dict) -> bool:
    """An infra row from a pre-agent transport failure (flagged, or by its message for older rows)."""
    if r.get("transport"):
        return True
    msg = str(r.get("infra_error") or "")
    return msg.startswith(TRANSPORT_PREFIXES) and bool(NETWORK_FAILURE.search(diagnostic(msg)))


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


def log_times(path: Path) -> tuple[float, float] | None:
    """(created, last written) for an arm log. A log is opened as the agent is launched, so its
    creation is the run's actual start. None when the file is gone or the platform keeps no creation
    time (Linux): no evidence, so the row it would date is rejected."""
    try:
        st = path.stat()
    except OSError:
        return None
    born = getattr(st, "st_birthtime", None)
    return None if not born else (float(born), float(st.st_mtime))


def legacy_started(r: dict) -> float | None:
    """Actual start of a 2026-12-02 pair: the earlier of its two arm logs' creation times, but only
    when both logs belong to THIS row: created and last written before the row was stamped (it was
    stamped after both arms had finished). A log recreated or rewritten later dates nothing."""
    work = DATA / "runs" / slug(r["key"])
    times = [log_times(work / f"{r['agent']}-{side}.log") for side in LEGACY_ARMS]
    stamp = float(r.get("ts") or 0)
    if any(t is None or t[0] > stamp or t[1] > stamp for t in times):
        return None
    return min(t[0] for t in times if t is not None)


def legacy_arm_rows(
    rows: list[dict], started_of: Callable[[dict], float | None] | None = None
) -> list[dict]:
    """The 2026-12-02 trial stored one row per PAIR (arms A and B); spread it into one row per arm,
    carrying the evidence that dates it (its logs' creation) and the commands it was scored on."""
    started_of = legacy_started if started_of is None else started_of
    out = []
    for r in rows:
        started = started_of(r)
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
                    "started": started,
                    "commands": sorted(d.get("nodes") or {}),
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
    return bool(r.get("changed")) and not failed and not r.get("infra_error")


def fingerprint(c: dict, *, brief_inputs: bool = False) -> str:
    """The replay inputs a stored row was produced from. A re-selected issue whose commits or commands
    changed gets a new fingerprint, so its old control and arms stop counting. An ARM also depends on
    the issue text its brief is built from (`brief_inputs`, see `arm_fingerprint`); a control does not.
    """
    inputs = {"base": c.get("base"), "merge": c.get("merge"), "commands": c.get("commands")}
    if brief_inputs:
        inputs.update(title=c.get("title"), body=c.get("body"))
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()[:16]


def arm_fingerprint(c: dict) -> str:
    """An arm's inputs: the control's plus the issue title and body its brief is built from. The
    preparers' own code and the playbook registry are versions of the TREATMENT, not inputs, and are
    deliberately left out: a registry refresh must not reset a trial in progress."""
    return fingerprint(c, brief_inputs=True)


def matches(
    r: dict,
    now_venv: str | None,
    fp: str,
    inputs_since: float,
    read_bound: float = LEGACY_READ_BOUND,
) -> bool:
    """A stored row describes the issue as it is now: same environment build and same replay inputs,
    by its recorded `venv` and `fp`. A row from before those fields needs EVIDENCE of when it ran
    (`started`: an arm log's creation, or a control's start stamp) and is rejected without it:
      environment  it started after the current build, so no rebuild happened while it ran;
      inputs       `started - read_bound` is after both the selection and the build. IF the steps
                   between the read and `started` fit in `read_bound` (true for the timed git steps;
                   an ASSUMPTION for the in-process allowance, see LEGACY_READ_BOUND), the read came
                   after both, so the venv was not being built in between and it saw the current
                   usable.json. That conditional is the residual uncertainty of legacy evidence.
    """
    if now_venv is None:
        return False
    build = int(now_venv) / 1e9
    started = r.get("started")
    if r.get("venv"):
        same_env = r["venv"] == now_venv
    else:
        same_env = started is not None and float(started) >= build
    if r.get("fp"):
        same_inputs = r["fp"] == fp
    else:
        read = None if started is None else float(started) - read_bound
        same_inputs = read is not None and read >= inputs_since and read >= build
    return same_env and same_inputs


def _same_index(r: dict, cands: list[dict]) -> bool:
    idx = r.get("idx")
    if not isinstance(idx, int) or not 0 <= idx < len(cands):
        return False
    return f"{cands[idx]['repo']}#{cands[idx]['issue']}" == r["key"]


def current_rows(rows: list[dict], cands: list[dict], inputs_since: float = 0.0) -> list[dict]:
    """The arm rows that still describe a current candidate (see `matches`)."""
    now = {}
    for c in cands:
        now[f"{c['repo']}#{c['issue']}"] = (venv_id(VENVS / slug(c["repo"])), arm_fingerprint(c))
    commands = {f"{c['repo']}#{c['issue']}": sorted(c.get("commands") or []) for c in cands}
    out = []
    for r in rows:
        if r["key"] not in now or not matches(r, *now[r["key"]], inputs_since):
            continue
        if "commands" in r and r["commands"] != commands[r["key"]]:
            continue  # a legacy row scored on other commands than the issue names now
        if r.get("legacy") and not _same_index(r, cands):
            continue  # it read a selection whose order differs from today's at its own entry
        out.append(r)
    return out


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
        if transport_failure(r):
            continue  # never reached the agent: not an attempt
        tries[k] = tries.get(k, 0) + 1
        if counts(r) or tries[k] >= MAX_ATTEMPTS:
            have.add(k)
    used: dict[str, list[str]] = {}
    evidenced = {r["key"] for r in rows if counts(r)}
    for r in rows:
        used.setdefault(r["key"], [])
        if r["agent"] not in used[r["key"]]:
            used[r["key"]].append(r["agent"])
    todo, n = [], 0
    for idx, c in usable:
        key = f"{c['repo']}#{c['issue']}"
        mine = []
        if every_agent:
            mine = list(agents)
        elif used.get(key):
            mine = [a for a in used[key][:1] if a in agents]
        # An issue whose agent is not offered now waits for it, so its stored arms keep a partner,
        # unless nothing of it counts: then there is nothing to pair with and waiting only loses the
        # issue (2026-12-04: a muse quota outage left 45 issues with no counted arm).
        if not mine and not every_agent and (key not in used or key not in evidenced):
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
    """Holm step-down over the trial's prespecified candidates. A candidate with no discordant pair
    (p None) stays in the family: dropping it would shrink m and understate every other value."""
    known = sorted((p, k) for k, p in ps.items() if p is not None)
    out: dict[str, float | None] = {k: None for k, p in ps.items() if p is None}
    running, m = 0.0, len(ps)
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
    try:
        sh(["git", "fetch", "-q", "--depth", "1", "origin", sha], cwd=dest, timeout=900)
    except subprocess.TimeoutExpired as exc:
        raise TransportError(str(exc)) from exc
    except RuntimeError as exc:
        if is_network_failure(str(exc)):
            raise TransportError(str(exc)) from exc
        raise
    sh(["git", "checkout", "-q", "-b", "replay", "FETCH_HEAD"], cwd=dest)
    sh(["git", "remote", "remove", "origin"], cwd=dest)
    sh(["git", "config", "user.email", "replay@localhost"], cwd=dest)
    sh(["git", "config", "user.name", "replay"], cwd=dest)
    return dest


_VALIDATED: set[str] = set()
_THREAD_LOCKS: dict[str, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


@contextlib.contextmanager
def repo_lock(repo: str):
    """One builder per repo environment at a time: across threads of one `run` (2026-12-10: two threads
    rebuilt Counter_Risk at the same moment, two `uv pip install` into one venv) and across processes
    (a `run` and a driver script). The lock file sits beside the environment, never inside it."""
    with _THREAD_LOCKS_GUARD:
        tlock = _THREAD_LOCKS.setdefault(repo, threading.Lock())
    with tlock:
        VENVS.mkdir(parents=True, exist_ok=True)
        with open(VENVS / f"{slug(repo)}.lock", "a") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh, fcntl.LOCK_UN)


def venv(repo: str) -> Path:
    """One dependency environment per repo (see `_venv`), built or checked under `repo_lock`."""
    with repo_lock(repo):
        return _venv(repo)


def _venv(repo: str) -> Path:
    """One dependency environment per repo, built from main; the project itself is NOT installed (the arm's
    own code is imported through PYTHONPATH). Every declared dependency is installed in one go, else one at
    a time, so one unavailable (private) package cannot leave the environment empty. Caller holds
    `repo_lock`."""
    import tomllib

    v = VENVS / slug(repo)
    if (v / ".replay-ready").exists():
        if str(v) in _VALIDATED:
            return v
        # Re-checked once per process: an environment that was changed after its build (agents run
        # with it first on PATH; 2026-12-03: 748 files of one were reinstalled mid-trial) or has no
        # pytest is rebuilt, never reused. A rebuild changes its venv_id, so the evidence scored in it
        # stops counting.
        problem = venv_problem(v)
        if problem is None:
            _VALIDATED.add(str(v))
            seal(v)
            return v
        print(f"venv {repo}: {problem}; rebuilding", file=sys.stderr)
        unseal(v)
        (v / ".replay-ready").unlink()
    src = VENVS / (slug(repo) + "-src")
    if not (src / ".git").exists():
        provision(
            repo, sh(["gh", "api", f"repos/{repo}/commits/HEAD", "-q", ".sha"]).stdout.strip(), src
        )
    if v.exists():
        unseal(v)
        shutil.rmtree(v)
    v.parent.mkdir(parents=True, exist_ok=True)
    readme = v.parent / "README-NOT-A-CACHE.txt"
    if not readme.exists():
        readme.write_text(NOT_A_CACHE)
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
    # uv marks a venv CACHEDIR.TAG ("regenerable, skip or sweep"); this one is not (see NOT_A_CACHE).
    (v / "CACHEDIR.TAG").unlink(missing_ok=True)
    py = str(v / "bin" / "python")
    failed, unreachable = [], []
    if sh(
        ["uv", "pip", "install", "-q", "--python", py, *specs], check=False, timeout=2400
    ).returncode:
        for sp in specs:
            r = sh(["uv", "pip", "install", "-q", "--python", py, sp], check=False, timeout=900)
            if r.returncode:
                failed.append(sp)
                if is_network_failure(r.stderr or ""):
                    unreachable.append(sp)
    if unreachable:  # 2026-12-10: Trend was marked ready without matplotlib during a DNS outage
        raise TransportError(
            f"venv {repo}: package index unreachable for {', '.join(unreachable)[:200]}; "
            "not marking it ready (the next run rebuilds it)"
        )
    if failed:  # best effort for optional or private packages, but never silently
        (v / ".replay-failed").write_text("\n".join(failed))
        print(
            f"venv {repo}: {len(failed)} not installed: {', '.join(failed)[:300]}", file=sys.stderr
        )
    if not pytest_importable(v):
        raise RuntimeError(f"venv {repo}: pytest is not importable; not marking it ready")
    (v / ".replay-ready").write_text("\n".join(specs))
    _VALIDATED.add(str(v))
    seal(v)
    return v


def changed_after_build(v: Path) -> int:
    """Package files modified after the ready marker. Bytecode is derived, not installed: ignored."""
    try:
        built = (v / ".replay-ready").stat().st_mtime
    except OSError:
        return 0
    n = 0
    for root, dirs, files in os.walk(v / "lib"):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in files:
            if f.endswith(".pyc"):
                continue
            try:
                if os.lstat(os.path.join(root, f)).st_mtime > built + 1:
                    n += 1
            except OSError:
                continue
    return n


def pytest_importable(v: Path) -> bool:
    """Isolated (-I: no working directory or PYTHON* variables on the import path) and run from the
    environment itself. 2026-12-03: run from the trial directory, a helper named select.py there
    shadowed the standard library's `select`, every check failed, and eight healthy environments
    were rebuilt."""
    py = str(v / "bin" / "python")
    return not sh([py, "-I", "-c", "import pytest"], cwd=str(v), check=False).returncode


def venv_problem(v: Path) -> str | None:
    """Why a built environment cannot be reused, or None."""
    n = changed_after_build(v)
    if n:
        return f"{n} package files changed after its build"
    if not pytest_importable(v):
        return "pytest not importable"
    return None


def _chmod_tree(v: Path, fn: Callable[[int], int]) -> None:
    for root, dirs, files in os.walk(v):
        for name in dirs + files:
            path = os.path.join(root, name)
            try:
                st = os.lstat(path)
                if not os.path.islink(path):
                    os.chmod(path, fn(st.st_mode))
            except OSError:
                continue


def seal(v: Path) -> None:
    """Read-only for everyone once built: an agent's `pip install` fails instead of changing the
    environment every arm of the repo is scored in. Symlinks (the interpreter) are left alone."""
    _chmod_tree(v / "lib", lambda m: m & ~0o222)
    _chmod_tree(v / "bin", lambda m: m & ~0o222)


def unseal(v: Path) -> None:
    for d in (v / "lib", v / "bin"):
        if d.exists() and not d.is_symlink():
            os.chmod(d, d.stat().st_mode | 0o200)
        _chmod_tree(d, lambda m: m | 0o200)


def venv_id(v: Path) -> str | None:
    """Identity of a built environment: its ready marker's write time, new on every rebuild. A control
    measured under another environment says nothing about this one (2026-12-03: 20 controls kept from
    before a rebuild passed at the merge commit under the old venv and fail under the new one)."""
    try:
        return str((v / ".replay-ready").stat().st_mtime_ns)
    except OSError:
        return None


def current_controls(
    controls: list[dict], cands: list[dict], inputs_since: float = 0.0
) -> dict[str, dict]:
    """The latest VERIFIABLE control per issue, kept only if it was measured under the repo's current
    venv and the issue's current replay inputs (`matches`). Controls are stamped when they start and
    read their inputs right there, so their stamp is their `started` and no read bound applies."""
    by_key = {f"{c['repo']}#{c['issue']}": c for c in cands}
    latest: dict[str, dict] = {}
    for r in controls:
        if control_verifiable(r):
            latest[r["key"]] = r
    out = {}
    for key, r in latest.items():
        c = by_key.get(key)
        dated = {**r, "started": r.get("started", r.get("ts"))}
        if c and matches(
            dated, venv_id(VENVS / slug(c["repo"])), fingerprint(c), inputs_since, 0.0
        ):
            out[key] = r
    return out


def environment_status(
    cands: list[dict],
    rows: list[dict],
    controls: list[dict],
    env_of: Callable[[str], str | None] | None = None,
) -> list[str]:
    """Each repo's environment, with the stored evidence that depends on it, so a missing or rebuilt
    environment is printed with its counts instead of reading as "0 pairs" (2026-12-10: every venv but
    one was removed by a disk sweep; report printed zeros for six hours and nothing said why)."""
    env_of = env_of or (lambda repo: venv_id(VENVS / slug(repo)))
    repos = list(dict.fromkeys(c["repo"] for c in cands))
    keys = {f"{c['repo']}#{c['issue']}": c["repo"] for c in cands}
    stored: dict[str, list[int]] = {
        repo: [0, 0, 0, 0] for repo in repos
    }  # arms, ctl, stale a, stale c
    envs = {repo: env_of(repo) for repo in repos}
    for i, group in ((0, rows), (1, controls)):
        for r in group:
            repo = keys.get(r.get("key", ""))
            if repo is None:
                continue
            stored[repo][i] += 1
            if envs[repo] is not None and r.get("venv") != envs[repo]:
                stored[repo][i + 2] += 1
    present = sum(1 for e in envs.values() if e is not None)
    lines = [f"environments: {present} of {len(repos)} repos built (in {VENVS})"]
    for repo in repos:
        arms, ctl, stale_arms, stale_ctl = stored[repo]
        if envs[repo] is None:
            if arms or ctl:
                lines.append(
                    f"  ENVIRONMENT MISSING {repo}: {arms} arm rows and {ctl} controls stored, none can "
                    "count until `replay_trial.py controls` rebuilds it (a rebuild is a new build: "
                    "they stay uncounted and are re-run)"
                )
        elif stale_arms or stale_ctl:
            lines.append(
                f"  {repo}: {stale_arms} of {arms} arm rows and {stale_ctl} of {ctl} controls were "
                "scored under another build (or undated) and need its current one"
            )
    return lines


def control_verifiable(r: dict) -> bool:
    """A control can be judged by today's rule: it recorded the base's exit codes (so a base timeout
    is visible), or it crashed, or it is an older row that rejected the issue anyway. An older USABLE
    control stored only pass/fail, so a base timeout may hide in it: it is re-measured."""
    if "base_nodes" in r or r.get("infra_error"):
        return True
    return not r.get("usable") and not control_infra(r)


# The Orchestrator's machine-local state lives behind these two directories, and these two explicit
# paths override them (`rail_exercise.sandbox_overrides`, pinned equal by a test).
STATE_DIRS = ("ORCH_LOCAL_RUNTIME", "ORCH_STATE_DIR")
STATE_OVERRIDES = ("ORCH_CAPABILITIES_PATH", "ORCH_FEEDBACK_DB")


def state_dir(tree: Path) -> Path:
    """The private state of one replay tree, beside it (inside, it would show up in the agent's diff)."""
    return Path(f"{tree}.state")


def sandboxed(e: dict, tree: Path) -> dict:
    """Point every process a replay starts at a private ledger, Brain and state directory.

    Without this, an agent or scorer running an Orchestrator issue's tests read and wrote the
    machine's LIVE ledger: on 2026-12-03 a trial-2 arm registered `test-capability` and `test-x`
    there, which then failed the admission gate on every later run.
    """
    state = state_dir(tree)
    for name in STATE_DIRS:
        (state / name).mkdir(parents=True, exist_ok=True)
        e[name] = str(state / name)
    for name in STATE_OVERRIDES:  # an explicit path wins over the directories: drop it
        e.pop(name, None)
    return e


def env_for(v: Path, tree: Path) -> dict:
    e = sandboxed(dict(os.environ), tree)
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


def fetch_files(repo: str, merge: str, files: list[str]) -> dict[str, bytes]:
    """The merged PR's test files, all of them or an error: a partial overlay would score a mix of
    base and merged tests, and a stalled download would hold the worker forever."""
    out = {}
    for path in files:
        try:
            raw = subprocess.run(
                [
                    "gh",
                    "api",
                    f"repos/{repo}/contents/{path}?ref={merge}",
                    "-H",
                    "Accept: application/vnd.github.raw",
                ],
                capture_output=True,
                timeout=FETCH_TIMEOUT,
            )
        except subprocess.TimeoutExpired as exc:
            raise TransportError(f"overlay: {path} timed out after {FETCH_TIMEOUT}s") from exc
        if raw.returncode:
            # Classified on the WHOLE stderr, and the head is kept: gh puts the cause first, and a
            # tail of 200 characters cut "API rate limit exceeded" off (2026-12-10).
            err = raw.stderr.decode(errors="replace").strip()
            kind = TransportError if is_network_failure(err) else RuntimeError
            raise kind(f"overlay: {path} rc={raw.returncode}: {err[:200]}")
        out[path] = raw.stdout
    return out


def write_files(tree: Path, blobs: dict[str, bytes]) -> None:
    for path, data in blobs.items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_bytes(data)


def overlay(tree: Path, repo: str, merge: str, files: list[str]) -> None:
    write_files(tree, fetch_files(repo, merge, files))


def score(tree: Path, commands: list[str], v: Path) -> dict:
    """Run the issue's commands. Exit 3 marks a scorer failure (not evidence, retried); a command past
    TEST_TIMEOUT is a failing result (see the module docstring)."""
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


def test_files_named(commands: list[str]) -> list[str]:
    """The .py files the commands name, with or without a `::node` selector."""
    return sorted({m for c in commands for m in re.findall(r"(\S+\.py)(?=::|\s|$)", c)})


def select(repos: list[str], since: str = SINCE, failed: list[str] | None = None) -> list[dict]:
    """Closed-completed issues naming runnable test commands, closed by exactly one merged PR. An issue
    whose lookup fails is named on stderr and in `failed`, never dropped silently."""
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
            files = test_files_named(cmds)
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
            except Exception as exc:  # noqa: BLE001 - an unreadable issue is skipped, not guessed
                why = f"{repo}#{it['n']}: lookup failed: {str(exc)[:200]}"
                print(f"select: {why}", file=sys.stderr)
                if failed is not None:
                    failed.append(why)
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


# The steps of a control that run BEFORE anything is scored, by the message each one fails with: the PR's
# file list (gh api), the base and merge clones (git fetch) and the merged tests' download (overlay).
CONTROL_TRANSPORT_PREFIXES = ("['gh', 'api'",) + TRANSPORT_PREFIXES


def control_transport(r: dict) -> bool:
    """A control that could not REACH GitHub before it scored anything (flagged, or by its message for
    older rows). Like an arm's (#1662) it says nothing about the issue, so it never uses up one of the
    issue's MAX_ATTEMPTS. 2026-12-10 13:20-14:05Z: 37 of the first 40 controls after the environment
    rebuild failed on DNS and TLS-handshake timeouts, each spending half of its issue's attempts."""
    if r.get("transport"):
        return True
    msg = str(r.get("why") or "").removeprefix("control error: ")
    return msg.startswith(CONTROL_TRANSPORT_PREFIXES) and is_network_failure(diagnostic(msg))


def control_infra(r: dict) -> bool:
    """A control that crashed (a download, a clone, a decode) says nothing about the issue."""
    return bool(r.get("infra_error")) or str(r.get("why") or "").startswith("control error")


def controls_todo(
    controls: list[dict], cands: list[dict], inputs_since: float = 0.0
) -> list[tuple[int, dict]]:
    """Issues needing a control: none current, or only a crashed one with attempts left
    (MAX_ATTEMPTS in all, counted under the current environment and inputs)."""
    now = current_controls(controls, cands, inputs_since)
    by_key = {f"{c['repo']}#{c['issue']}": c for c in cands}
    tries: dict[str, int] = {}
    for r in controls:
        c = by_key.get(r["key"])
        if c and control_infra(r) and not control_transport(r):
            dated = {**r, "started": r.get("started", r.get("ts"))}
            now_venv = venv_id(VENVS / slug(c["repo"]))
            if matches(dated, now_venv, fingerprint(c), inputs_since, 0.0):
                tries[r["key"]] = tries.get(r["key"], 0) + 1
    out = []
    for i, c in enumerate(cands):
        key = f"{c['repo']}#{c['issue']}"
        cur = now.get(key)
        if cur is None or (control_infra(cur) and tries.get(key, 0) < MAX_ATTEMPTS):
            out.append((i, c))
    return out


def control_verdict(at_base: dict, at_merge: dict) -> tuple[bool, str]:
    """An issue is usable when its commands cleanly REJECT the base (an ordinary test failure, not a
    scorer failure or a timeout) and pass at the merged fix."""
    if at_base["scorer_error"] or at_merge["scorer_error"]:
        return False, "scorer failed (pytest exit 3)"
    if any(n["rc"] == "timeout" for n in at_base["nodes"].values()):
        return False, "timed out at base (not a clean rejection)"
    if at_base["pass"]:
        return False, "passes at base (not discriminating)"
    if not at_merge["pass"]:
        return False, "fails at the merged fix here (environment)"
    return True, "ok"


def run_controls(idx: int, c: dict) -> dict:
    key = f"{c['repo']}#{c['issue']}"
    row: dict[str, Any] = {"idx": idx, "key": key, "ts": time.time(), "fp": fingerprint(c)}
    work = DATA / "runs" / slug(key)
    scoring = False
    try:
        v = venv(c["repo"])
        row["venv"] = venv_id(v)
        files = pr_test_files(c["repo"], c["pr"])
        base = provision(c["repo"], c["base"], work / "control-base")
        overlay(base, c["repo"], c["merge"], files)
        merged = provision(c["repo"], c["merge"], work / "control-merge")
        scoring = True
        at_base, at_merge = score(base, c["commands"], v), score(merged, c["commands"], v)
        row.update(test_files=files, base=at_base["pass"], merge=at_merge["pass"])
        row["base_nodes"] = {cmd: n["rc"] for cmd, n in at_base["nodes"].items()}
        row["merge_nodes"] = {cmd: n["rc"] for cmd, n in at_merge["nodes"].items()}
        row["usable"], row["why"] = control_verdict(at_base, at_merge)
    except Exception as exc:  # noqa: BLE001 - a broken control drops the issue, named
        row.update(usable=False, infra_error=True, why=f"control error: {exc}"[:300])
        if not scoring and (isinstance(exc, TransportError) or is_network_failure(str(exc))):
            row["transport"] = True  # never reached GitHub: not an attempt (control_transport)
    finally:
        for d in ("control-base", "control-merge"):
            shutil.rmtree(work / d, ignore_errors=True)
            shutil.rmtree(state_dir(work / d), ignore_errors=True)
    append(_p("controls.jsonl"), row)
    return row


def run_arm(idx: int, c: dict, agent: str, caps: tuple[str, ...], test_files: list[str]) -> dict:
    import adapters
    import dispatcher

    key = f"{c['repo']}#{c['issue']}"
    name = arm_name(caps)
    work = DATA / "runs" / slug(key)
    started = time.time()
    tree = work / f"{agent}-{name}"  # removed in every case; its log and diff are kept beside it
    log = work / f"{agent}-{name}.log"
    try:
        v = venv(c["repo"])
        env = venv_id(v)
        text = brief(c, caps)
        if text is None:  # planned arms are applicable; a changed issue body is not
            raise RuntimeError(f"{name} has nothing to add to {key} now")
        tests = fetch_files(c["repo"], c["merge"], test_files)  # before the agent's half hour
        provision(c["repo"], c["base"], tree)
        argv = adapters.build_command(
            agent, text, MODES[agent], cwd=tree, commits_in_worktree=True, record_use=False
        )
        # The dispatcher's launch path (exp_abcd._wrapped): its PATH, the agent's runtime and auth
        # preludes, with this repo's dependency environment first on PATH for every arm alike.
        cmd = (
            f'{dispatcher._path_prefix()}; export PATH={shlex.quote(str(v))}/bin:"$PATH" '
            f"VIRTUAL_ENV={shlex.quote(str(v))} PYTHONPATH={shlex.quote(f'{tree}:{tree}/src')}; "
            f"({dispatcher._agent_runtime_prelude(agent)}{dispatcher._auth_prelude(agent)}"
            f"{shlex.join(argv)})"
        )
        t0 = time.time()
        try:
            with log.open("w") as fh:
                rc: Any = subprocess.run(
                    ["bash", "-lc", cmd],
                    cwd=tree,
                    env=sandboxed(dict(os.environ), tree),
                    stdout=fh,
                    stderr=subprocess.STDOUT,
                    stdin=subprocess.DEVNULL,
                    timeout=AGENT_TIMEOUT,
                ).returncode
        except subprocess.TimeoutExpired:
            rc = "timeout"
        minutes = round((time.time() - t0) / 60, 1)
        # Changed = a non-empty diff against the base, committed or not; an empty commit is no change.
        sh(["git", "add", "-A"], cwd=tree)
        diff = subprocess.run(
            ["git", "diff", "--cached", "--binary", c["base"]], cwd=tree, capture_output=True
        )
        if diff.returncode:
            raise RuntimeError(f"git diff rc={diff.returncode}: {diff.stderr[-200:]!r}")
        (work / f"{agent}-{name}.diff").write_bytes(diff.stdout[:DIFF_CAP])
        changed = bool(diff.stdout.strip())
        write_files(tree, tests)
        s = score(tree, c["commands"], v)
    finally:
        shutil.rmtree(tree, ignore_errors=True)
        shutil.rmtree(state_dir(tree), ignore_errors=True)
    row = {
        **arm_identity(idx, c, agent, caps, env, started),
        "rc": rc,
        "minutes": minutes,
        "changed": changed,
        **s,
    }
    append(_p("arms.jsonl"), row)
    return row


def arm_identity(
    idx: int,
    c: dict,
    agent: str,
    caps: tuple[str, ...],
    env: str | None,
    started: float | None = None,
) -> dict[str, Any]:
    """Who ran, on what, and when it STARTED: a row whose environment was not yet built when it
    started (`venv` None) is dated by `started` (see `matches`)."""
    now = time.time()
    return {
        "key": f"{c['repo']}#{c['issue']}",
        "idx": idx,
        "agent": agent,
        "arm": arm_name(caps),
        "caps": sorted(caps),
        "ts": now,
        "started": now if started is None else started,
        "venv": env,
        "fp": arm_fingerprint(c),
    }


def infra_row(idx: int, c: dict, agent: str, caps: tuple[str, ...], exc: BaseException) -> dict:
    """An arm that crashed before it was scored: never evidence; counted toward MAX_ATTEMPTS unless
    it never reached GitHub before its agent started (`transport`, see TRANSPORT_PREFIXES)."""
    row = {
        **arm_identity(idx, c, agent, caps, venv_id(VENVS / slug(c["repo"]))),
        "changed": False,
        "pass": False,
        "infra_error": str(exc)[:300],
    }
    if isinstance(exc, TransportError):
        row["transport"] = True
    return row


# --------------------------------------------------------------------------- CLI


def _caps(text: str) -> list[str]:
    return [c for c in (text or "").split(",") if c]


def inputs_since() -> float:
    """When usable.json was last written: rows from before fingerprints existed are trusted after it."""
    try:
        return _p("usable.json").stat().st_mtime
    except OSError:
        return 0.0


def _report_lines(a: argparse.Namespace, cands: list[dict], controls: list[dict]) -> list[str]:
    since = inputs_since()
    now = current_controls(controls, cands, since)
    rows = arm_rows()
    return report(
        current_rows(rows, cands, since),
        _caps(a.baseline),
        _caps(a.candidates),
        a.include_all,
        list(now.values()),
        {k for k, r in now.items() if r.get("usable")},
    ) + environment_status(cands, rows, controls)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--selftest"]:
        return selftest()
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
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
        failed: list[str] = []
        found = select(a.repos.split(","), a.since, failed)
        _p("usable.json").parent.mkdir(parents=True, exist_ok=True)
        if found != cands:  # an unchanged selection keeps its write time, and with it older rows
            _p("usable.json").write_text(json.dumps(found, indent=1))
        print(f"candidates {len(found)}; lookups failed {len(failed)}")
        return 0
    controls = load(_p("controls.jsonl"))
    if a.cmd == "controls":
        todo = controls_todo(controls, cands, inputs_since())
        for repo in dict.fromkeys(x["repo"] for _, x in todo):
            try:  # one repo's environment never stops the others' controls
                venv(repo)
            except Exception as exc:  # noqa: BLE001 - its controls record the error themselves
                print(f"venv {repo}: {str(exc)[:200]}", file=sys.stderr)
        with cf.ThreadPoolExecutor(a.jobs) as ex:
            for row in ex.map(lambda t: run_controls(*t), todo):
                print(row["key"], row["usable"], row["why"], flush=True)
        return 0
    if a.cmd == "report":
        print("\n".join(_report_lines(a, cands, controls)))
        return 0
    since = inputs_since()
    print("\n".join(environment_status(cands, arm_rows(), controls)), flush=True)
    ok = {k: r for k, r in current_controls(controls, cands, since).items() if r.get("usable")}
    usable = [(i, x) for i, x in enumerate(cands) if f"{x['repo']}#{x['issue']}" in ok]
    arms = trial_arms(_caps(a.baseline), _caps(a.candidates), a.include_all)
    runs = plan(
        usable,
        current_rows(arm_rows(), cands, since),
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
                i, agent, arm = futs[f]
                append(_p("arms.jsonl"), infra_row(i, cands[i], agent, arm, exc))
                print("run error", futs[f], str(exc)[:200], flush=True)
    print("\n".join(_report_lines(a, cands, controls)))
    return 0


def selftest() -> int:
    """Hermetic checks of the statistics, planning and validity rules: no GitHub, no agents."""
    checks = 0

    def ok(cond: bool, what: str) -> None:
        nonlocal checks
        if not cond:
            raise SystemExit(f"replay_trial selftest FAILED: {what}")
        checks += 1

    def r(key: str, caps: list[str], passed: bool, changed: bool = True, **kw: Any) -> dict:
        return {
            "key": key,
            "agent": "a",
            "arm": arm_name(caps),
            "pass": passed,
            "changed": changed,
            **kw,
        }

    ok(abs((sign_p(18, 21) or 0) - 0.000745) < 1e-6, "sign test")
    net = {"infra_error": "['git', 'fetch', '-q'] rc=128: error: RPC failed; curl 56 reset"}
    local = {"infra_error": "['git', 'fetch', '-q'] rc=128: fatal: unpack-objects failed"}
    ok(transport_failure(net) and not transport_failure(local), "only a network failure is exempt")
    rows = [r("o/r#1", [], False), {**r("o/r#1", ["x"], False, changed=False), **net}]
    cands = [(0, {"repo": "o/r", "issue": 1})]
    ok(
        bool(plan(cands, rows + rows[1:] * 3, [(), ("x",)], ["a"])),
        "network rows never exhaust",
    )
    spent = [rows[0]] + [{**rows[1], **local}] * MAX_ATTEMPTS
    ok(not plan(cands, spent, [(), ("x",)], ["a"]), "a local fetch failure still counts")
    ok(holm({"x": 0.03125, "y": None}) == {"x": 0.0625, "y": None}, "Holm keeps a tied candidate")
    ok(trial_arms(["b"], ["x", "y"], False) == [("b",), ("b", "x"), ("b", "y")], "shared baseline")
    rows = [r("o/r#1", [], False), r("o/r#1", ["x"], True)]
    ok(compare(rows, (), ("x",))["better"] == 1, "a discordant pair")
    ok(
        compare(rows + [r("o/r#1", [], True, infra_error="boom")], (), ("x",))["better"] == 1,
        "a crashed retry does not replace the scored run",
    )
    ok(not counts(r("o/r#1", [], False, scorer_error=True)), "a scorer failure is not evidence")
    ok(not counts(r("o/r#1", [], False, infra_error="x")), "a crash is not evidence")
    ok(
        test_files_named(["pytest tests/a.py", "pytest tests/b.py::t -q"])
        == ["tests/a.py", "tests/b.py"],
        "file-only and node references",
    )
    base = {"pass": False, "scorer_error": True, "nodes": {"c": {"rc": 3}}}
    merge = {"pass": True, "scorer_error": False, "nodes": {"c": {"rc": 0}}}
    ok(control_verdict(base, merge)[0] is False, "a scorer failure at base is not a rejection")
    base = {"pass": False, "scorer_error": False, "nodes": {"c": {"rc": 1}}}
    ok(control_verdict(base, merge) == (True, "ok"), "an ordinary failure at base qualifies")
    c = {"base": "b1", "merge": "m1", "commands": ["pytest t.py"]}
    ok(
        matches({"venv": "5", "fp": fingerprint(c)}, "5", fingerprint(c), 0.0),
        "same env and inputs",
    )
    ok(not matches({"venv": "4", "fp": fingerprint(c)}, "5", fingerprint(c), 0.0), "env rebuilt")
    ok(
        not matches(
            {"venv": "5", "fp": fingerprint(c)},
            "5",
            fingerprint({**c, "commands": ["pytest u.py"]}),
            0.0,
        ),
        "inputs re-selected",
    )
    ok(
        matches({"started": 10.0}, "5000000000", "f", 4.0, 5.0)
        and not matches({"started": 10.0}, "5000000000", "f", 6.0, 5.0)
        and not matches({"ts": 1e12}, "5000000000", "f", 0.0),
        "legacy rows need evidence of when they started",
    )
    st = environment_status(
        [{"repo": "o/r", "issue": 1}], [{"key": "o/r#1", "venv": "1"}], [], env_of=lambda _: None
    )
    ok(any("ENVIRONMENT MISSING o/r: 1 arm rows" in ln for ln in st), "a missing env is named")
    ok(VENVS.parent == DATA, "environments live with the trial's state, not in a cache")
    print(f"replay_trial selftest: {checks} checks passed")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(main())
