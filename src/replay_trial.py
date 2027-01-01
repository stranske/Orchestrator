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
  replay_trial.py preflight --baseline a,b --candidates x,y [--accept CAP:CHECK:REASON]
                                                        can each candidate give a real verdict?
                                                        (run calls it and stops on a refusal)
  replay_trial.py run --baseline-only --baseline a,b --agents p,q   the base rate preflight needs
  replay_trial.py report --baseline a,b --candidates x,y
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import stat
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

# Replay-trial retention configuration
REPLAY_TRIAL_RETENTION_DAYS_DEFAULT = 30.0
REPLAY_TRIAL_RETENTION_ENV = "ORCH_REPLAY_TRIAL_RETENTION_DAYS"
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
    # 2026-12-10 stall controls: every one of these arrived during one outage.
    r"error connecting to|Recv failure|Transferred a partial file|HTTP/2 stream \d+ was not closed|"
    r"HTTP2 framing layer|dns error|failed to lookup address|nodename nor servname|"
    # GitHub REFUSED to answer (the account's API budget, shared with every session): nothing about
    # the arm or the issue, no agent time spent. 2026-12-10 14:5xZ: 133 controls and 147 stall arms
    # in minutes. (the tail of GitHub's rate-limit reply, all an older overlay row kept of it)
    r"API rate limit exceeded|secondary rate limit|rate limit|on scraping GitHub|abuse detection",
    re.I,
)


def replay_trial_retention_days(env: dict | None = None) -> float | None:
    """Days a replay-trial venv is kept; None means retention is switched off (the kill switch)."""
    raw = (
        str((os.environ if env is None else env).get(REPLAY_TRIAL_RETENTION_ENV, ""))
        .strip()
        .lower()
    )
    if not raw:
        return REPLAY_TRIAL_RETENTION_DAYS_DEFAULT
    if raw in {"0", "off", "none", "false"}:
        return None
    try:
        days = float(raw)
    except ValueError:
        return REPLAY_TRIAL_RETENTION_DAYS_DEFAULT
    if not math.isfinite(days):
        return REPLAY_TRIAL_RETENTION_DAYS_DEFAULT
    return days if days > 0 else None


def _is_safe_replay_path(path: Path, root: Path) -> bool:
    """True iff `path` is not a symlink and resolves strictly inside `root`."""
    try:
        if path.is_symlink():
            return False
        resolved = path.resolve()
    except OSError:
        return False
    return resolved != root and resolved.is_relative_to(root)


def _replay_tree_max_mtime(path: Path) -> float | None:
    """Max mtime across `path` and its non-symlink descendants, or None if unreadable."""
    try:
        st = path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        return None
    max_mtime = st.st_mtime
    if stat.S_ISDIR(st.st_mode):
        for root, dirs, files in os.walk(path, followlinks=False):
            try:
                rst = os.lstat(root)
                if not stat.S_ISLNK(rst.st_mode):
                    max_mtime = max(max_mtime, rst.st_mtime)
            except OSError:
                pass
            for name in dirs + files:
                child = os.path.join(root, name)
                try:
                    cst = os.lstat(child)
                except OSError:
                    continue
                if stat.S_ISLNK(cst.st_mode):
                    continue
                max_mtime = max(max_mtime, cst.st_mtime)
    return max_mtime


def _replay_tree_size(path: Path) -> int:
    """Total byte size of non-symlink regular files under `path`, guarding OSError."""
    try:
        st = path.lstat()
    except OSError:
        return 0
    if stat.S_ISLNK(st.st_mode):
        return 0
    if stat.S_ISREG(st.st_mode):
        return st.st_size
    if not stat.S_ISDIR(st.st_mode):
        return 0
    total = 0
    for root, _dirs, files in os.walk(path, followlinks=False):
        for name in files:
            child = os.path.join(root, name)
            try:
                cst = os.lstat(child)
            except OSError:
                continue
            if stat.S_ISREG(cst.st_mode):
                total += cst.st_size
    return total


def repo_lock_path(repo: str) -> Path:
    """The flock file `repo_lock` and `prune_replay_trial` share (beside the venv, never inside it)."""
    return VENVS / f"{slug(repo)}.lock"


def _venv_lock_path(venv_dir: Path) -> Path:
    return repo_lock_path_from_slug(venv_dir.name)


def repo_lock_path_from_slug(repo_slug: str) -> Path:
    return VENVS / f"{repo_slug}.lock"


def _venv_lock_held(venv_dir: Path) -> bool:
    """True if the repo's lock file is currently flocked by another process (or unreadable)."""
    lock_path = _venv_lock_path(venv_dir)
    if not os.path.lexists(lock_path):
        return False
    if lock_path.is_symlink():
        return True
    try:
        with lock_path.open("rb") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                return True
            finally:
                with contextlib.suppress(OSError):
                    fcntl.flock(fh, fcntl.LOCK_UN)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return False


def _referenced_replay_venvs(now: float, retention_days: float) -> tuple[set[str], set[str]]:
    """Return `(protected_repo_slugs, protected_venv_ids)` referenced by trials or stored evidence."""
    protected_repos: set[str] = set()
    protected_venv_ids: set[str] = set()

    for kind in FILES:
        cands_path = _f(kind, "cands")
        if cands_path.exists():
            try:
                raw_cands = json.loads(cands_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"cannot read {cands_path.name}: {exc}") from exc
            if isinstance(raw_cands, list):
                for item in raw_cands:
                    if isinstance(item, dict) and item.get("repo"):
                        protected_repos.add(slug(str(item["repo"])))

        for what in ("controls", "arms"):
            rows_path = _f(kind, what)
            if not rows_path.exists():
                continue
            try:
                lines = rows_path.read_text(encoding="utf-8").splitlines()
            except OSError as exc:
                raise RuntimeError(f"cannot read {rows_path.name}: {exc}") from exc
            for line in lines:
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict) and row.get("venv"):
                    protected_venv_ids.add(str(row["venv"]))

        runs_dir = _f(kind, "runs")
        if runs_dir.is_dir() and not runs_dir.is_symlink():
            try:
                run_entries = list(runs_dir.iterdir())
            except OSError as exc:
                raise RuntimeError(f"cannot scan {runs_dir.name}: {exc}") from exc
            for run_entry in run_entries:
                if run_entry.is_symlink() or not run_entry.is_dir():
                    continue
                repo_slug = run_entry.name.split("#", 1)[0]
                if not repo_slug:
                    continue
                try:
                    children = list(run_entry.iterdir())
                except OSError:
                    protected_repos.add(repo_slug)
                    continue
                has_unfinished_tree = any(
                    not child.is_symlink() and child.is_dir() for child in children
                )
                if has_unfinished_tree:
                    protected_repos.add(repo_slug)
                    continue
                run_mtime = _replay_tree_max_mtime(run_entry)
                if run_mtime is None or (now - run_mtime) / 86400.0 < retention_days:
                    protected_repos.add(repo_slug)

    for legacy_name in ("results.jsonl", "infra-failures.jsonl"):
        legacy_path = _p(legacy_name)
        if not legacy_path.exists():
            continue
        try:
            lines = legacy_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise RuntimeError(f"cannot read {legacy_name}: {exc}") from exc
        for line in lines:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("venv"):
                protected_venv_ids.add(str(row["venv"]))

    return protected_repos, protected_venv_ids


def prune_replay_trial(
    *,
    retention_days: float | None = REPLAY_TRIAL_RETENTION_DAYS_DEFAULT,
    now: float | None = None,
    dry_run: bool = False,
) -> dict:
    """Delete unreferenced, finished trial virtual environments older than `retention_days`.

    Only removes virtual environments (venvs) that are older than the retention period,
    not locked, not referenced by current/active trials or stored evidence, and not
    symlinks outside `VENVS`. Takes each environment's repo lock without waiting before removal
    and holds it through `unseal()` and the delete; the lock file stays on disk after release.
    When `dry_run` is true, only measures and reports removable venvs — no repo lock for delete,
    no `unseal()`, and no `shutil.rmtree()`.

    The report carries: `bytes_found` (total size of venvs), `bytes_removable` (size of expired venvs),
    `bytes_removed`, `venvs_removed`, `venvs_protected`, and `dry_run` status."""
    now = time.time() if now is None else now
    report: dict = {
        "dir": str(DATA),
        "retention_days": retention_days,
        "bytes_found": 0,
        "bytes_removable": 0,
        "bytes_removed": 0,
        "venvs_found": 0,
        "venvs_protected": 0,
        "venvs_removable": 0,
        "venvs_removed": 0,
        "failed": 0,
        "blind": None,
        "dry_run": dry_run,
        "failures": [],
    }

    if not DATA.is_dir():
        return report

    if retention_days is None:
        report["blind"] = f"retention switched off ({REPLAY_TRIAL_RETENTION_ENV})"
        return report

    if not VENVS.is_dir() or VENVS.is_symlink():
        return report

    try:
        venvs_root = VENVS.resolve()
        venv_entries = sorted(VENVS.iterdir())
    except OSError as exc:
        report["blind"] = f"venvs scan unavailable, nothing removed: {exc}"
        return report

    try:
        protected_repos, protected_venv_ids = _referenced_replay_venvs(now, retention_days)
    except RuntimeError as exc:
        report["blind"] = f"trial/evidence check unavailable, nothing removed: {exc}"
        return report

    # Scan virtual environments
    for venv_dir in venv_entries:
        if (
            venv_dir.name.startswith(".")
            or not _is_safe_replay_path(venv_dir, venvs_root)
            or not venv_dir.is_dir()
        ):
            continue

        # Check if this is a venv (has python executable or similar, incl. symlinked python)
        is_venv = os.path.lexists(venv_dir / "bin" / "python") or os.path.lexists(
            venv_dir / "Scripts" / "python.exe"
        )
        if not is_venv:
            continue

        # Calculate size safely (ignoring symlinks and OSErrors)
        venv_size = _replay_tree_size(venv_dir)

        report["venvs_found"] += 1
        report["bytes_found"] += venv_size

        # Protect current/active trials and stored evidence; take the repo lock before delete.
        vid = venv_id(venv_dir)
        if venv_dir.name in protected_repos or (vid is not None and vid in protected_venv_ids):
            report["venvs_protected"] += 1
            continue

        lock_path = _venv_lock_path(venv_dir)
        if lock_path.is_symlink():
            report["venvs_protected"] += 1
            continue

        if dry_run:
            if _venv_lock_held(venv_dir):
                report["venvs_protected"] += 1
                continue
            max_mtime = _replay_tree_max_mtime(venv_dir)
            if max_mtime is None:
                continue
            age_days = (now - max_mtime) / 86400.0
            if age_days < retention_days:
                continue
            report["venvs_removable"] += 1
            report["bytes_removable"] += venv_size
            continue

        lock_fh = None
        try:
            lock_fh = lock_path.open("a")
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if lock_fh is not None:
                with contextlib.suppress(OSError):
                    lock_fh.close()
            report["venvs_protected"] += 1
            continue

        try:
            max_mtime = _replay_tree_max_mtime(venv_dir)
            if max_mtime is None:
                continue
            age_days = (now - max_mtime) / 86400.0
            if age_days < retention_days:
                continue

            report["venvs_removable"] += 1
            report["bytes_removable"] += venv_size

            errors: list[str] = []
            try:
                unseal(venv_dir)
                shutil.rmtree(venv_dir, onexc=lambda _fn, p, exc: errors.append(f"{p}: {exc}"))
            except Exception as exc:
                errors.append(str(exc))

            if os.path.lexists(venv_dir):
                report["failed"] += 1
                report["failures"].append(f"{venv_dir.name}: {'; '.join(errors[:2])}")
            else:
                report["venvs_removed"] += 1
                report["bytes_removed"] += venv_size
        finally:
            if lock_fh is not None:
                with contextlib.suppress(OSError):
                    fcntl.flock(lock_fh, fcntl.LOCK_UN)
                with contextlib.suppress(OSError):
                    lock_fh.close()

    return report


def format_replay_trial_retention(report: dict) -> str:
    """One line summary of replay-trial retention."""
    if report.get("blind"):
        return f"replay-trial retention: NOT MEASURED: {report['blind']}"

    head = (
        f"replay-trial retention ({report['retention_days']}d): "
        f"{report['venvs_found']} venvs, {report['bytes_found'] / (1024**3):.2f} GB found, "
        f"{report['venvs_removable']} venvs ({report['bytes_removable'] / (1024**3):.2f} GB) removable, "
        f"{report['venvs_removed']} venvs ({report['bytes_removed'] / (1024**3):.2f} GB) removed"
    )

    if report.get("dry_run"):
        return f"{head}; dry run"
    if report["failed"]:
        return f"{head}; {report['failed']} failures"
    return head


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


# Each situation kind keeps its own candidates, controls, arms and run directory, so a stall trial never
# pairs with, re-plans or overwrites the opener trial's evidence (and an opener re-run never overwrites a
# stored attempt a stall situation was built from: those are copied under stall-situations/).
FILES = {
    "opener": {
        "cands": "usable.json",
        "controls": "controls.jsonl",
        "arms": "arms.jsonl",
        "runs": "runs",
    },
    "stall": {
        "cands": "stalls.json",
        "controls": "stall-controls.jsonl",
        "arms": "stall-arms.jsonl",
        "runs": "stall-runs",
    },
    # The pre-merge sweep (owner decision 2026-12-15): named commands at the PR head that merged. Controls
    # only; no agent runs until it has found enough real failing heads (PREMERGE_SITUATIONS_NEEDED).
    "premerge": {
        "cands": "premerge-cands.json",
        "controls": "premerge-controls.jsonl",
        "arms": "premerge-arms.jsonl",
        "runs": "premerge-runs",
    },
}


def kind_of(c: dict) -> str:
    return str(c.get("kind") or "opener")


def _f(c_or_kind: dict | str, what: str) -> Path:
    kind = c_or_kind if isinstance(c_or_kind, str) else kind_of(c_or_kind)
    return _p(FILES[kind][what])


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


def arm_rows(kind: str = "opener") -> list[dict]:
    rows = load(_f(kind, "arms"))
    if kind != "opener":
        return rows  # the 2026-12-02 legacy pairs belong to the opener trial only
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


def counts(r: dict, *, count_no_change: bool = False) -> bool:
    """An arm run is evidence when the scorer itself worked and (unless `count_no_change`) the
    agent changed something."""
    failed = r.get("scorer_error") or scorer_error(
        r.get("nodes") or {}
    )  # rows from before the flag
    return (count_no_change or bool(r.get("changed"))) and not failed and not r.get("infra_error")


def fingerprint(c: dict, *, brief_inputs: bool = False) -> str:
    """The replay inputs a stored row was produced from. A re-selected issue whose commits or commands
    changed gets a new fingerprint, so its old control and arms stop counting. An ARM also depends on
    the issue text its brief is built from (`brief_inputs`, see `arm_fingerprint`); a control does not.
    """
    inputs = {"base": c.get("base"), "merge": c.get("merge"), "commands": c.get("commands")}
    if kind_of(c) != "opener":  # the previous attempt is part of the start tree (S2)
        inputs.update(kind=kind_of(c), attempt=c.get("attempt_sha"))
    if brief_inputs:
        inputs.update(title=c.get("title"), body=c.get("body"))
        if kind_of(c) != "opener":  # what the stall preparers read
            inputs.update(stall=c.get("stall"))
            overwritten = _overwritten_log_sha(c)
            if overwritten:
                inputs.update(stall_log=overwritten)
        if kind_of(c) == "stall":  # every stall arm runs under the gh block
            inputs.update(block=BLOCK_VERSION)
            if c.get("source") == "closer":  # served the stall-time PR
                inputs.update(frozen=SNAPSHOT_VERSION)
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()[:16]


def _overwritten_log_sha(c: dict) -> str | None:
    """The content hash of a real stall's log, only where a generated case once shared its folder.

    Until 2026-12-25 `select_attempt_stalls` wrote its files into the real stall's folder and replaced
    its log (#2100). An `attempt.diff` beside a real stall's log marks those folders, so their arms
    follow the log's content; every other fingerprint is unchanged and the trial is not reset.
    """
    log = (c.get("stall") or {}).get("log")
    if (
        kind_of(c) != "stall"
        or c.get("source") != "closer"
        or not log
        or not Path(log).with_name("attempt.diff").is_file()
    ):
        return None
    try:
        return hashlib.sha256(Path(log).read_bytes()).hexdigest()[:16]
    except OSError:
        return "unreadable"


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
    agent: str = "",
) -> str | None:
    """The agent's brief for this arm, or None when any capability in it has nothing to add here."""
    prep = preparers() if prep is None else prep
    if kind_of(c) == "stall":
        return stall_brief(c, caps, agent, prep, template=None if implement is None else "{brief}")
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
    baseline_only: bool = False,
    every_agent: bool = False,
    applicable: Callable[[dict, tuple[str, ...]], bool] = lambda c, a: True,
    avoid: Callable[[dict], set[str]] = lambda c: set(),
) -> list[tuple[int, str, tuple[str, ...]]]:
    """(candidate index, agent, arm) runs still needed. An issue keeps the agent it already ran with, so a
    new arm pairs with the stored ones; an issue whose agent is not offered now waits for a later run.
    A baseline-only run measures the base rate without requiring a comparison arm.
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
    min_arms = 1 if baseline_only else 2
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
            # Rotate, skipping an agent this situation must not get (a stall's previous worker).
            pool = [a for a in agents if a not in avoid(c)] or list(agents)
            mine, n = [pool[n % len(pool)]], n + 1
        live = [a for a in arms if applicable(c, a)]
        if len(live) < min_arms:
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
    *,
    count_no_change: bool = False,
) -> dict:
    """Pairs of (issue, agent) holding both arms with a change in each (or any scored run when
    `count_no_change` is true). With `valid_keys`, only issues whose current control is usable
    count: a pair on an issue whose control is stale is not evidence.
    """

    def _rank(r: dict) -> tuple[bool, bool]:
        return (counts(r), counts(r, count_no_change=count_no_change))

    by: dict[tuple[str, str], dict[str, dict]] = {}
    for r in rows:
        if valid_keys is not None and r["key"] not in valid_keys:
            continue  # a retried arm: prefer a changed run over a no-change run over infra/scorer failure
        slot = by.setdefault((r["key"], r["agent"]), {})
        if r["arm"] not in slot or _rank(r) > _rank(slot[r["arm"]]):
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
        if not (
            counts(rb, count_no_change=count_no_change)
            and counts(rc, count_no_change=count_no_change)
        ):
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
        with open(repo_lock_path(repo), "a") as fh:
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


# A tree from before its repo pinned pytest-asyncio's loop scope, run under the current plugin, warns
# at configure time; a repo that turns warnings into errors then stops pytest with an INTERNALERROR
# (exit 3) before collecting anything. Measured 2026-12-10: every Workflows stall control failed so,
# at the stall head AND at the merge. The option is set to the plugin's own current default, only
# where the plugin is installed (an unknown -o is itself a warning), and the same for every control
# and arm, so it changes no comparison.
ASYNCIO_SCOPE_OPT = "-o asyncio_default_fixture_loop_scope=function"


def has_pytest_asyncio(v: Path) -> bool:
    return any(v.glob("lib/python*/site-packages/pytest_asyncio"))


def env_for(v: Path, tree: Path) -> dict:
    e = sandboxed(dict(os.environ), tree)
    e["PATH"] = f"{v}/bin:" + e.get("PATH", "")
    e["VIRTUAL_ENV"] = str(v)
    e["PYTHONPATH"] = f"{tree}:{tree}/src"
    e.pop("PYTHONHOME", None)
    if has_pytest_asyncio(v) and "asyncio_default_fixture_loop_scope" not in e.get(
        "PYTEST_ADDOPTS", ""
    ):
        e["PYTEST_ADDOPTS"] = (e.get("PYTEST_ADDOPTS", "") + " " + ASYNCIO_SCOPE_OPT).strip()
    return e


def pr_test_files(repo: str, pr: int) -> list[str]:
    await_api_budget()
    spend_api_call()  # one page covers the 100 files a PR shows here (--paginate rarely adds one)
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


# The GitHub REST budget (5000/h) is shared with the production lanes on this machine. A replay keeps
# API_RESERVE of it for them and waits for the hourly reset below that. Drained by GitHub's own reset,
# which runs while the replay waits; the wait prints both the blocking count and when it clears.
API_RESERVE = 1500  # 1500: the lanes' floor asked for on 2026-12-10 after the 14:56Z exhaustion
RATE_CORE_TTL = 60.0  # gh_capacity.measure("core") spends a request: at most once a minute
RATE_CORE_SOURCE = 'gh_capacity.measure("core") real-call headers'
RATE_CORE_REFUSAL_SOURCE = 'gh_capacity.measure("core") real-call refusal'
_RATE_CORE_LOCK = threading.Lock()
_RATE_CORE_CACHE: tuple[float, tuple[int, float] | None, str] | None = None


class ApiBudgetExhausted(BaseException):
    """Raised when the core REST budget stays below API_RESERVE after all wait windows.

    Subclasses BaseException (a trial-stop control signal, like KeyboardInterrupt) so broad
    `except Exception` handlers that turn per-item failures into infra rows or skipped lookups
    cannot swallow the stop and let the trial keep running.
    """

    def __init__(self, message: str, *, partial: list[dict] | None = None) -> None:
        super().__init__(message)
        self.partial = partial


def _reset_rate_core_cache() -> None:
    global _RATE_CORE_CACHE
    with _RATE_CORE_LOCK:
        _RATE_CORE_CACHE = None


def _read_rate_core_with_source(
    *, now: float | None = None
) -> tuple[tuple[int, float] | None, str, bool, float]:
    """(reading, source, cached, measured_at) from `gh_capacity.measure("core")`, at most once a
    minute. Never calls `gh_capacity.probe()`. A refusal counts as 0 left until the time it names.
    """
    global _RATE_CORE_CACHE
    import gh_capacity

    ts = time.time() if now is None else now
    with _RATE_CORE_LOCK:
        if _RATE_CORE_CACHE is not None:
            cached_ts, cached_val, cached_src = _RATE_CORE_CACHE
            if cached_ts <= ts < cached_ts + RATE_CORE_TTL:
                return cached_val, cached_src, True, cached_ts
        try:
            measured = gh_capacity.measure("core", runner=subprocess.run, now=ts)
        except (
            Exception
        ):  # noqa: BLE001 - unknown budget: proceed; a refusal is a transport failure
            reading: tuple[int, float] | None = None
            source = RATE_CORE_SOURCE
        else:
            verdict = measured.get("verdict")
            row = measured.get("row") if isinstance(measured.get("row"), dict) else None
            if verdict == "rate_limited":
                reset_raw = (row or {}).get("limited_until")
                if reset_raw is None:
                    reset_raw = (row or {}).get("reset")
                reset = (
                    float(reset_raw)
                    if isinstance(reset_raw, (int, float))
                    else ts + gh_capacity.SECONDARY_WAIT_S
                )
                reading = (0, reset)
                detail = str(measured.get("detail") or "")
                source = (
                    RATE_CORE_SOURCE if detail.startswith("HTTP 200") else RATE_CORE_REFUSAL_SOURCE
                )
            elif verdict == "ok" and row is not None and row.get("remaining") is not None:
                reset_raw = row.get("reset")
                reset = (
                    float(reset_raw)
                    if isinstance(reset_raw, (int, float))
                    else ts + gh_capacity.SECONDARY_WAIT_S
                )
                reading = (int(row["remaining"]), reset)
                source = RATE_CORE_SOURCE
            else:
                reading = None
                source = RATE_CORE_SOURCE
        _RATE_CORE_CACHE = (ts, reading, source)
        return reading, source, False, ts


def _rate_core(*, now: float | None = None) -> tuple[int, float] | None:
    """(remaining, reset epoch) of the core REST budget from a real request's headers, at most once
    a minute; None when unreadable. A refusal counts as 0 left until the time it names."""
    reading, _, _, _ = _read_rate_core_with_source(now=now)
    return reading


_DEFAULT_RATE_CORE = _rate_core


def await_api_budget(
    read: Callable[[], tuple[int, float] | None] | None = None,
    sleep: Callable[[float], None] | None = None,
    now: Callable[[], float] | None = None,
    windows: int = 3,
) -> int | None:
    """Wait (at most `windows` hourly resets) until the core budget is at or above API_RESERVE.
    Prints which source the figure comes from. Stops the trial with ApiBudgetExhausted if the
    budget is still below API_RESERVE after `windows` waits. Returns the remaining count last read
    (None: unreadable, so it does not block)."""
    sleep_fn = time.sleep if sleep is None else sleep
    now_fn = time.time if now is None else now
    use_default = read is None and _rate_core is _DEFAULT_RATE_CORE
    reader = _rate_core if read is None else read
    for attempt in range(windows + 1):
        t = now_fn()
        if use_default:
            got, source, cached, measured_at = _read_rate_core_with_source(now=t)
        else:
            got = reader()
            name = getattr(reader, "__name__", "reader")
            source = "custom reader" if name == "<lambda>" else name
            cached = False
            measured_at = t
        if got is None:
            return None
        if got[0] >= API_RESERVE:
            if not cached:
                print(
                    f"github api ({source}): {got[0]} left (reserve {API_RESERVE})",
                    file=sys.stderr,
                    flush=True,
                )
            return got[0]
        if attempt == windows:
            msg = (
                f"github api ({source}): {got[0]} left after {windows} waits, still below the "
                f"lanes' reserve {API_RESERVE}; stopping trial and keeping what was read"
            )
            print(msg, file=sys.stderr, flush=True)
            raise ApiBudgetExhausted(msg)
        cache_wait = max(0.0, measured_at + RATE_CORE_TTL - t) if use_default else 0.0
        wait = min(max(5.0, cache_wait, got[1] - t + 5), 3700.0)
        print(
            f"github api ({source}): {got[0]} left, below the lanes' reserve {API_RESERVE}; clears "
            f"at the reset in {wait:.0f}s",
            file=sys.stderr,
            flush=True,
        )
        sleep_fn(wait)
    return None


# A replay's own REST calls are also capped per rolling hour, across every replay process on the machine
# (controls and arms run at once): one ledger of call times under DATA, read and appended under a lock.
# Drained by time (calls older than an hour fall out), which runs while the cap waits.
API_CALLS_PER_HOUR = 1000


def _spend_api_call(
    ledger: Path | None = None,
    now: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    cap: int | None = None,
) -> int:
    """Record one REST call, first waiting while the last hour already holds `cap` of them. Returns
    the calls in the window after this one."""
    import fcntl

    ledger = ledger or DATA / "api-calls.log"
    cap = API_CALLS_PER_HOUR if cap is None else cap
    ledger.parent.mkdir(parents=True, exist_ok=True)
    while True:
        with open(ledger, "a+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.seek(0)
            t = now()
            recent = [float(x) for x in fh.read().split() if x and float(x) > t - 3600]
            if len(recent) < cap:
                fh.seek(0)
                fh.truncate()
                fh.write("".join(f"{x:.0f}\n" for x in recent + [t]))
                return len(recent) + 1
            wait = recent[0] + 3600 - t + 1
        print(
            f"replay api cap: {len(recent)} of {cap} calls in the last hour; clears in {wait:.0f}s",
            file=sys.stderr,
            flush=True,
        )
        sleep(min(max(wait, 1.0), 600.0))


def spend_api_call() -> int:
    """The callers' entry (a test stubs this one; the selftest checks `_spend_api_call` itself)."""
    return _spend_api_call()


def blob_cache(repo: str, merge: str, path: str) -> Path:
    """A merged test file is immutable for (repo, merge commit, path): one download serves every arm."""
    return DATA / "blob-cache" / slug(repo) / merge / path


def fetch_files(repo: str, merge: str, files: list[str]) -> dict[str, bytes]:
    """The merged PR's test files, all of them or an error: a partial overlay would score a mix of
    base and merged tests, and a stalled download would hold the worker forever."""
    out = {}
    for path in files:
        cached = blob_cache(repo, merge, path)
        if cached.is_file():
            out[path] = cached.read_bytes()
            continue
        await_api_budget()
        spend_api_call()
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
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_name(cached.name + f".{os.getpid()}.tmp")
        tmp.write_bytes(raw.stdout)
        os.replace(tmp, cached)  # atomic: a reader never sees half a file
    return out


def write_files(tree: Path, blobs: dict[str, bytes]) -> None:
    for path, data in blobs.items():
        (tree / path).parent.mkdir(parents=True, exist_ok=True)
        (tree / path).write_bytes(data)


def overlay(tree: Path, repo: str, merge: str, files: list[str]) -> None:
    write_files(tree, fetch_files(repo, merge, files))


# `-p no:cov` (the PR-tests command, and many issue bodies) unloads pytest-cov, so a repo whose
# `addopts` carries `--cov=...` exits 4 on the unknown option before any test runs, at the stall head
# AND at the merge. 2026-12-12: 15 of the 39 real stalls dropped as "fails at the merged fix here
# (environment)" were this, every stall of Fine-Art-Archive, Inv-Man-Intake, learning-management-
# system, Ready and Deliverable-Render. Where the venv has pytest-cov, `--no-cov` turns coverage off
# the same way and accepts those options; where `-p no:cov` already worked it changes nothing (coverage
# was off either way). Without pytest-cov the command runs as written.
NO_COV = " -p no:cov"


def has_pytest_cov(v: Path) -> bool:
    return any((v / "lib").glob("python*/site-packages/pytest_cov"))


def scorer_command(cmd: str, cov: bool) -> str:
    return cmd.replace(NO_COV, " --no-cov") if cov else cmd


def score(tree: Path, commands: list[str], v: Path) -> dict:
    """Run the issue's commands. Exit 3 marks a scorer failure (not evidence, retried); a command past
    TEST_TIMEOUT is a failing result (see the module docstring). Results stay keyed by the command as
    selected; what runs is `scorer_command`'s form of it."""
    nodes = {}
    cov = has_pytest_cov(v)
    for cmd in commands:
        try:
            r = subprocess.run(
                scorer_command(cmd, cov),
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


def select(
    repos: list[str],
    since: str = SINCE,
    failed: list[str] | None = None,
    *,
    premerge: bool = False,
) -> list[dict]:
    """Closed-completed issues naming runnable test commands, closed by exactly one merged PR. An issue
    whose lookup fails is named on stderr and in `failed`, never dropped silently. With `premerge` the
    PR need not touch the named tests (the sweep runs them at the head that merged, whatever it holds)
    and each candidate carries that head (`head`, the PR's headRefOid) and kind "premerge"."""
    import lane_hooks

    q = """query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){issue(number:$n){body
     closedByPullRequestsReferences(first:5,includeClosedPrs:false){nodes{number merged headRefOid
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
            if premerge:
                spend_api_call()  # the sweep reads ~1,000 issues: it keeps to the shared hourly cap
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
            if premerge:
                if p.get("headRefOid") and files:
                    out.append(
                        {
                            "kind": "premerge",
                            "repo": repo,
                            "issue": it["n"],
                            "title": it["t"],
                            "closed": it["c"],
                            "pr": p["number"],
                            "head": p["headRefOid"],
                            "merge": p["mergeCommit"]["oid"],
                            "commands": cmds,
                            "test_files": files,
                            "tests_touched": all(f in touched for f in files),
                        }
                    )
                continue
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
    work = _f(c, "runs") / slug(key)
    scoring = False
    try:
        v = venv(c["repo"])
        row["venv"] = venv_id(v)
        files = pr_test_files(c["repo"], c["pr"])
        base = work / "control-base"
        start_tree(c, base)  # the issue's base, or a stall's head (+ its previous attempt)
        overlay(base, c["repo"], c["merge"], files)
        merged = provision(c["repo"], c["merge"], work / "control-merge")
        scoring = True
        at_base, at_merge = score(base, c["commands"], v), score(merged, c["commands"], v)
        row.update(test_files=files, base=at_base["pass"], merge=at_merge["pass"])
        row["base_nodes"] = {cmd: n["rc"] for cmd, n in at_base["nodes"].items()}
        row["merge_nodes"] = {cmd: n["rc"] for cmd, n in at_merge["nodes"].items()}
        row["usable"], row["why"] = control_verdict(at_base, at_merge)
    except ApiBudgetExhausted:
        raise
    except Exception as exc:  # noqa: BLE001 - a broken control drops the issue, named
        row.update(usable=False, infra_error=True, why=f"control error: {exc}"[:300])
        if not scoring and (isinstance(exc, TransportError) or is_network_failure(str(exc))):
            row["transport"] = True  # never reached GitHub: not an attempt (control_transport)
    finally:
        for d in ("control-base", "control-merge"):
            shutil.rmtree(work / d, ignore_errors=True)
            shutil.rmtree(state_dir(work / d), ignore_errors=True)
    append(_f(c, "controls"), row)
    return row


# --------------------------------------------------------------------------- pre-merge sweep
# Owner decision 2026-12-15 ("run a wide control sweep"). The runtime-ac-checks pre-merge arm acts only on
# a head whose issue's named checks FAIL; the replay design check found that rare (live 0 of 19, shadow
# 2 of 43, opener controls 3 of 99) and too rare to pair. The sweep measures it exactly over every closed
# issue with named commands: run them at the PR head that merged; a clean failure there is re-run at
# the repository's tip (one tip per repo for the whole sweep, premerge-tips.json), and only a failure
# the tip passes is REAL (the environment can pass those commands; that head did not). No agent runs:
# repair arms are planned only once PREMERGE_SITUATIONS_NEEDED real failures exist.
#
# Classes: pass | real_failure | fails_at_tip_too (environment, or never repaired) | node_absent (pytest
# exit 4/5: the named node is not in that tree) | collection_error (exit 2) | timeout | unrunnable
# (scorer failure) | infra (a clone or build crashed; retried, MAX_ATTEMPTS, transport not counted).
PREMERGE_SITUATIONS_NEEDED = 20  # a one-sided sign test with a near-zero hold arm needs ~20 pairs
PREMERGE_RUNNABLE = ("pass", "real_failure", "fails_at_tip_too")
PREMERGE_CLASSES = PREMERGE_RUNNABLE + (
    "node_absent",
    "collection_error",
    "timeout",
    "unrunnable",
    "infra",
)


def premerge_fp(c: dict) -> str:
    """The sweep row's inputs: a re-selected issue with another head or other commands is a new row."""
    raw = json.dumps([c.get("repo"), c.get("head"), list(c.get("commands") or [])])
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def premerge_class(at: dict) -> str:
    """How a head answered its named commands (one `score` result)."""
    if at["pass"]:
        return "pass"
    if at["scorer_error"]:
        return "unrunnable"
    bad = [n["rc"] for n in at["nodes"].values() if n["rc"] != 0]
    if "timeout" in bad:
        return "timeout"
    if bad and all(rc == 1 for rc in bad):
        return "fail"
    if any(rc in (4, 5) for rc in bad) and 1 not in bad:
        return "node_absent"
    if 2 in bad and 1 not in bad:
        return "collection_error"
    return "fail" if 1 in bad else "unrunnable"


_TIPS_LOCK = threading.Lock()


def premerge_tip(repo: str) -> str:
    """The repo's default-branch tip, fixed for the whole sweep at first use (premerge-tips.json)."""
    path = _p("premerge-tips.json")
    with _TIPS_LOCK:
        tips = json.loads(path.read_text()) if path.is_file() else {}
        if repo not in tips:
            spend_api_call()
            tips[repo] = sh(
                ["gh", "api", f"repos/{repo}/commits/HEAD", "--jq", ".sha"]
            ).stdout.strip()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(tips, indent=1, sort_keys=True))
        return tips[repo]


def _nodes(at: dict) -> dict:
    return {cmd: {"rc": n["rc"], "tail": str(n["tail"])[-300:]} for cmd, n in at["nodes"].items()}


def run_premerge_control(
    idx: int,
    c: dict,
    *,
    tip_of: Callable[[str], str] = premerge_tip,
    score_fn: Callable[[Path, list[str], Path], dict] | None = None,
    provision_fn: Callable[[str, str, Path], Path] | None = None,
    venv_fn: Callable[[str], Path] | None = None,
) -> dict:
    key = f"{c['repo']}#{c['issue']}"
    row: dict[str, Any] = {
        "idx": idx,
        "key": key,
        "kind": "premerge",
        "pr": c.get("pr"),
        "head": c.get("head"),
        "ts": time.time(),
        "fp": premerge_fp(c),
    }
    score_fn = score_fn or score
    provision_fn = provision_fn or provision
    work = _f("premerge", "runs") / slug(key)
    scoring = False
    try:
        v = (venv_fn or venv)(c["repo"])
        row["venv"] = venv_id(v)
        head_tree = provision_fn(c["repo"], c["head"], work / "head")
        scoring = True
        at_head = score_fn(head_tree, c["commands"], v)
        row["head_nodes"] = _nodes(at_head)
        cls = premerge_class(at_head)
        if cls == "fail":
            scoring = False
            tip = tip_of(c["repo"])
            row["tip"] = tip
            tip_tree = provision_fn(c["repo"], tip, work / "tip")
            scoring = True
            at_tip = score_fn(tip_tree, c["commands"], v)
            row["tip_nodes"] = _nodes(at_tip)
            cls = "real_failure" if at_tip["pass"] else "fails_at_tip_too"
        row["class"] = cls
    except Exception as exc:  # noqa: BLE001 - a broken control is an infra row, named and retried
        row.update({"class": "infra", "infra_error": f"control error: {exc}"[:300]})
        if not scoring and (isinstance(exc, TransportError) or is_network_failure(str(exc))):
            row["transport"] = True
    finally:
        for d in ("head", "tip"):
            shutil.rmtree(work / d, ignore_errors=True)
            shutil.rmtree(state_dir(work / d), ignore_errors=True)
    append(_f("premerge", "controls"), row)
    return row


def premerge_current(controls: list[dict], cands: list[dict]) -> dict[str, dict]:
    """The latest row per candidate whose inputs still match it (a re-selected head is a new row)."""
    fps = {f"{c['repo']}#{c['issue']}": premerge_fp(c) for c in cands}
    out: dict[str, dict] = {}
    for r in controls:
        if fps.get(str(r.get("key"))) == r.get("fp"):
            out[r["key"]] = r
    return out


def premerge_todo(controls: list[dict], cands: list[dict]) -> list[tuple[int, dict]]:
    """Candidates with no current row, or only infra rows with attempts left (transport is free)."""
    cur = premerge_current(controls, cands)
    fps = {f"{c['repo']}#{c['issue']}": premerge_fp(c) for c in cands}
    tries: dict[str, int] = {}
    for r in controls:
        if (
            r.get("class") == "infra"
            and not r.get("transport")
            and fps.get(r["key"]) == r.get("fp")
        ):
            tries[r["key"]] = tries.get(r["key"], 0) + 1
    out = []
    for i, c in enumerate(cands):
        key = f"{c['repo']}#{c['issue']}"
        last = cur.get(key)
        if last is None or (last.get("class") == "infra" and tries.get(key, 0) < MAX_ATTEMPTS):
            out.append((i, c))
    return out


def premerge_report(controls: list[dict], cands: list[dict]) -> list[str]:
    """The sweep's pass number: real failing merge heads of runnable ones, and whether the sweep is done
    (a current non-infra row, or an infra row out of attempts, for every candidate)."""
    cur = premerge_current(controls, cands)
    todo = {f"{c['repo']}#{c['issue']}" for _, c in premerge_todo(controls, cands)}
    counts = {k: 0 for k in PREMERGE_CLASSES}
    by_repo: dict[str, dict[str, int]] = {}
    for key, r in cur.items():
        cls = str(r.get("class"))
        counts[cls] = counts.get(cls, 0) + 1
        rr = by_repo.setdefault(key.split("#")[0], {"real": 0, "runnable": 0})
        rr["real"] += cls == "real_failure"
        rr["runnable"] += cls in PREMERGE_RUNNABLE
    real = counts["real_failure"]
    runnable = sum(counts[k] for k in PREMERGE_RUNNABLE)
    done = not todo
    rate = f"{real / runnable:.1%}" if runnable else "unmeasured (no runnable head)"
    lines = [
        f"premerge sweep: real failing merge heads {real} of {runnable} runnable ({rate}); "
        f"{'complete' if done else f'{len(todo)} of {len(cands)} candidates still to control'}; "
        f"repair arms need {PREMERGE_SITUATIONS_NEEDED}: "
        + (
            "enough"
            if real >= PREMERGE_SITUATIONS_NEEDED
            else (f"short by {PREMERGE_SITUATIONS_NEEDED - real}" + (" (final)" if done else ""))
        ),
        "  classes: " + ", ".join(f"{k} {v}" for k, v in counts.items()),
    ]
    for repo, rr in sorted(by_repo.items()):
        lines.append(f"  {repo}: real {rr['real']} of {rr['runnable']} runnable")
    for key, r in sorted(cur.items()):
        if r.get("class") == "real_failure":
            lines.append(f"  real failure: {key} PR #{r.get('pr')} head {str(r.get('head'))[:12]}")
    return lines


# A stall arm must not read how its stall really ended: its brief names the PR, and live GitHub holds the
# merged fix (2026-12-10 16:18-16:38Z: one codex arm ran `gh pr view` on the PR 62 times; 19 codex arm logs
# call gh). Every stall arm gets the same block, after the dispatcher's preludes: a `gh` that refuses,
# first on PATH (the guard's gh function reaches it through `command gh`), and an empty gh config with
# no token in the environment, so a real gh found another way is not logged in.
NET_BLOCK_NOTE = "gh disabled in replay arms"


def net_block_shell() -> str:
    root = DATA / "net-block"
    shim, config = root / "bin" / "gh", root / "gh-config"
    if not shim.is_file():
        shim.parent.mkdir(parents=True, exist_ok=True)
        tmp = shim.with_name(f"gh.{os.getpid()}.tmp")
        tmp.write_text(f'#!/bin/sh\necho "{NET_BLOCK_NOTE}" >&2\nexit 1\n')
        tmp.chmod(0o755)
        os.replace(tmp, shim)
    config.mkdir(parents=True, exist_ok=True)
    return _block_env(shim, config)


# A LOGIN shell (`zsh -lc`, `bash -lc`) re-reads the profile, which puts ~/.local/bin first again, and
# on this machine ~/.local/bin/gh is the owner's call logger (~/.codex/bin/gh-call-logger.sh), which
# execs `$GH_REAL_BIN`. So the shim was bypassed there: 2 of 15 frozen arm logs on 2026-12-11/12 got
# "not authenticated" from the real gh instead of the stall-time answer (nothing leaked: the config
# is empty). Naming the shim as GH_REAL_BIN makes the logger hand over to it, and GH_CALL_LOGGER=off
# keeps arm calls out of the owner's session pool attribution. BLOCK_VERSION enters the arm
# fingerprint, so rows run under the older block are never paired with rows run under this one.
BLOCK_VERSION = "2"  # 2: GH_REAL_BIN names the shim (login shells reach it)


def _block_env(shim: Path, config: Path) -> str:
    q = shlex.quote(str(shim))
    return (
        f'export PATH={shlex.quote(str(shim.parent))}:"$PATH" GH_CONFIG_DIR={shlex.quote(str(config))} '
        f"GH_REAL_BIN={q} GH_CALL_LOGGER=off; "
        "unset GH_TOKEN GITHUB_TOKEN GH_ENTERPRISE_TOKEN GITHUB_ENTERPRISE_TOKEN; "
    )


# A live GitHub read in an arm's log: a gh read command, or the REST host itself.
LIVE_READ = re.compile(r"\bgh\s+(?:pr|api|issue|run|repo|search|browse|release)\b|api\.github\.com")


def live_reads(
    runs: Path, blocked: set[tuple[str, str, str]] | None = None
) -> dict[str, tuple[int, int, int]]:
    """Per arm: (logs of UNBLOCKED runs that read live GitHub, their mentions, logs of BLOCKED runs that
    tried and were refused). `blocked` holds (key, agent, arm) of the net_block rows: a log is the latest
    run of its triple. Codex logs echo each command; cursor reports a refused `gh` in its summary; gemini
    and cursor otherwise record no tool calls, so their zero proves nothing."""
    blocked = blocked or set()
    out: dict[str, list[int]] = {}
    for log in runs.glob("*/*.log"):
        agent, _, arm = log.stem.partition("-")
        arm = arm or agent
        key = log.parent.name.replace("__", "/", 1)
        text = log.read_text(errors="replace")
        n = len(LIVE_READ.findall(text))
        t = out.setdefault(arm, [0, 0, 0])
        if (key, agent, arm) in blocked or NET_BLOCK_NOTE in text:
            t[2] += n > 0 or NET_BLOCK_NOTE in text
        else:
            t[0] += n > 0
            t[1] += n
    return {k: (v[0], v[1], v[2]) for k, v in sorted(out.items())}


def run_arm(idx: int, c: dict, agent: str, caps: tuple[str, ...], test_files: list[str]) -> dict:
    import adapters
    import dispatcher

    key = f"{c['repo']}#{c['issue']}"
    name = arm_name(caps)
    work = _f(c, "runs") / slug(key)
    started = time.time()
    tree = work / f"{agent}-{name}"  # removed in every case; its log and diff are kept beside it
    log = work / f"{agent}-{name}.log"
    frozen = kind_of(c) == "stall" and c.get("source") == "closer"
    try:
        v = venv(c["repo"])
        env = venv_id(v)
        # Only a stall brief depends on the agent (redirect-plan names the next worker).
        if frozen:
            capture_snapshot(c)  # before the brief: its criteria and CI line come from it
        text = brief(c, caps, agent=agent) if kind_of(c) == "stall" else brief(c, caps)
        if text is None:  # planned arms are applicable; a changed issue body is not
            raise RuntimeError(f"{name} has nothing to add to {key} now")
        tests = fetch_files(c["repo"], c["merge"], test_files)  # before the agent's half hour
        start = start_tree(c, tree)  # what the agent starts from; its diff is measured against it
        argv = adapters.build_command(
            agent, text, MODES[agent], cwd=tree, commits_in_worktree=True, record_use=False
        )
        block = frozen_shell(c) if frozen else (net_block_shell() if kind_of(c) == "stall" else "")
        # The dispatcher's launch path (exp_abcd._wrapped): its PATH, the agent's runtime and auth
        # preludes, with this repo's dependency environment first on PATH for every arm alike.
        cmd = (
            f'{dispatcher._path_prefix()}; export PATH={shlex.quote(str(v))}/bin:"$PATH" '
            f"VIRTUAL_ENV={shlex.quote(str(v))} PYTHONPATH={shlex.quote(f'{tree}:{tree}/src')}; "
            f"({dispatcher._agent_runtime_prelude(agent)}{dispatcher._auth_prelude(agent)}"
            f"{block}{shlex.join(argv)})"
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
            ["git", "diff", "--cached", "--binary", start], cwd=tree, capture_output=True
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
        # What was ASKED of the backend: its mode and any --model in its argv. Not a provider-resolved
        # model (CLAUDE.md §2); recorded so two trials on one agent can be told apart when its default
        # changes (the 2026-12-02 and 12-10 runtime-ac trials disagreed, p .004, with no field to check).
        "mode": MODES.get(agent),
        "argv_model": next(
            (argv[i + 1] for i, x in enumerate(argv[:-1]) if x in ("--model", "-m")), None
        ),
        "rc": rc,
        "minutes": minutes,
        "changed": changed,
        **s,
    }
    if block:
        row["net_block"] = True
    if frozen:
        row["pr_frozen"] = True
    append(_f(c, "arms"), row)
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


# --------------------------------------------------------------------------- stalled-PR situations

# closer:stall (2026-12-10). The four stall capabilities (lane_hooks: stall-watcher, redirect-policy,
# redirect-plan, live-keepalive-supervisor) add a block to the closer's CONTINUATION brief: an agent takes
# over an open PR whose previous worker stopped short. A stall situation replays that moment:
#   S1 closer   a PR the closer continued and that later merged: base = the PR head at that continuation,
#               the stall context rebuilt from the closer's records (rounds.jsonl, the previous dispatch's
#               log cut at the stall) and GitHub (the keepalive-state comment as it read at the stall).
#   S2 attempt  a generated stall: an opener-replay issue with a usable control and a stored FAILED arm;
#               base = the issue's base + that arm's diff, committed as the previous attempt, and its log
#               is the previous worker's log. Real stalls are too few for 30 pairs (2026-12-10 sizing: 50
#               candidates, 13 with a previous local log), so S2 supplies the power; see CHECKPOINT.md.
# Controls, arms, scoring and statistics are the opener trial's own, in the "stall" file set.

CLOSER_ROUNDS = Path.home() / ".codex" / "orchestrator" / "closer-core" / "rounds.jsonl"
CLOSER_CORE = Path(os.environ.get("ORCH_CLOSER_CORE", Path.home() / ".codex" / "closer-core"))
DISPATCH_LOGS = Path.home() / ".codex" / "handoff" / "dispatch-logs"
# closer-core's record starts 2026-11-01 (its first round). Widened from 2026-11-10 on 2026-12-10 when the
# constructed (S2) situations were dropped from grading: real stalls are the only population left.
STALL_SINCE = "2026-11-01T00:00:00Z"
# The repair-dispatch reasons that continue an OPEN PR's branch (closer_core.start_repair, open_pr).
CONTINUATION_REASONS = (
    "judge scoped a repair of the open PR",
    "continue the branch with the judge",
    "orphan PR judged wanted but not ready",
    "strong judge's repair",
    "judge scoped the fix merge_guard",
    "vibe dispatch failed",
)
REPLAY_REMOTE_NOTE = (
    "This checkout has no remote: commit your work on the current branch; do not push and do not "
    "open a pull request. The deliverable is your committed diff."
)
# Bars fixed in CHECKPOINT.md before any arm ran (2026-12-10).
MIN_PAIRS = 30
KEEP_UPLIFT = 0.10
ALPHA = 0.05


def start_tree(c: dict, dest: Path) -> str:
    """Provision what an arm or control STARTS from and return its commit: the candidate's base, plus,
    for an S2 stall, the previous attempt's stored diff committed on top (so the agent's own diff is
    measured against the attempt, not the issue's base)."""
    provision(c["repo"], c["base"], dest)
    diff = c.get("attempt_diff")
    if diff:
        patch = Path(diff)
        if hashlib.sha256(patch.read_bytes()).hexdigest()[:16] != c.get("attempt_sha"):
            raise RuntimeError(f"attempt diff changed since selection: {patch}")
        sh(["git", "apply", "--binary", "--index", "--whitespace=nowarn", str(patch)], cwd=dest)
        sh(["git", "commit", "-q", "--no-verify", "-m", "previous attempt (replay)"], cwd=dest)
    return sh(["git", "rev-parse", "HEAD"], cwd=dest).stdout.strip()


def continue_template(path: Path | None = None) -> str:
    """closer_core.CONTINUE_PROMPT, read as a constant (never imported: the module is a live lane)."""
    import ast

    src = (path or CLOSER_CORE / "closer_core.py").read_text(encoding="utf-8")
    for node in ast.parse(src).body:
        if (
            isinstance(node, ast.Assign)
            and any(getattr(t, "id", "") == "CONTINUE_PROMPT" for t in node.targets)
            and isinstance(node.value, ast.Constant)
        ):
            return str(node.value.value)
    raise RuntimeError(f"CONTINUE_PROMPT not found in {path or CLOSER_CORE / 'closer_core.py'}")


def _pr_only_stall(c: dict) -> bool:
    return c.get("source") == "closer" and c.get("issue") is not None and c.get("pr") == c["issue"]


def stall_context(c: dict, agent: str, snap: dict | None = None) -> dict:
    """The closer's `context` for closer:stall's preparers, as `start_repair` passes it."""
    stall = {**(c.get("stall") or {}), "next_agent": agent}
    if c.get("source") == "closer":
        labels = (snap or {}).get("labels") or []
        stall["pr_labels"] = labels
        stall.pop("keepalive_comment", None)  # old selections used the live keepalive label
        if "agents:keepalive" in labels:
            for comment in reversed((snap or {}).get("comments") or []):
                if "keepalive-state" in comment["body"]:
                    stall["keepalive_comment"] = comment["body"][-20000:]
                    break
        if snap is not None:
            stall["checks"] = snapshot_rollup(snap)
    return {
        "target": f"{c['repo']}#{c['issue']}",
        "issue_body": ((snap or {}).get("body") if _pr_only_stall(c) else c.get("body")) or "",
        "lane": "closer",
        "paths": [],
        "stall": stall,
    }


def stall_brief(
    c: dict,
    caps: Iterable[str],
    agent: str,
    prep: dict[str, Callable[[dict], str | None]] | None = None,
    template: str | None = None,
) -> str | None:
    """The continuation brief every arm shares, plus each capability's block (None when one has nothing
    to add here). The judge's plan is rebuilt from the issue and the stall-time PR snapshot. Only
    the capability's block differs between arms."""
    prep = preparers() if prep is None else prep
    template = continue_template() if template is None else template
    snap = load_snapshot(c)
    ctx = stall_context(c, agent or "replay", snap)
    pr_only = _pr_only_stall(c)
    commands = c.get("commands") or []
    if pr_only and c.get("commands_from") == "issue":
        commands = []  # legacy selections extracted these commands from the live PR body
    cmds = "\n".join(f"- [ ] `{cmd}` passes" for cmd in commands)
    if snap is not None:  # what the PR's own checklist still listed at the stall, then the tests
        cmds = "\n".join(unchecked_boxes(snap["body"]) + ([cmds] if cmds else []))
    subject = "The PR at the stall" if pr_only else "The issue this PR implements"
    title = (snap or {}).get("title") if pr_only else c.get("title")
    text = template.format(
        target=f"{c['repo']}#{c['issue']}",
        issue=c["issue"],
        pr=c.get("pr") or "?",
        done="the commits already on this branch (see `git log`): the previous worker's attempt",
        criteria=cmds or "- (see the issue)",
        brief=f"{subject}:\n{title or ''}\n\n{ctx['issue_body']}",
    )
    text += "\n\n" + ENV_NOTE + "\n" + REPLAY_REMOTE_NOTE
    if snap is not None:
        failing = [x["name"] for x in snap["checks"] if x["conclusion"] in FAILING_CONCLUSIONS]
        text += (
            f"\n\nThe pull request as it stood at the stall: `gh pr view`, `gh pr diff`, "
            f"`gh pr checks` and `gh run view --log-failed` answer from it. CI at this head: "
            f"{snapshot_rollup(snap) or 'no checks'}"
            + (f"; failing: {', '.join(failing[:8])}" if failing else "")
            + "."
        )
    for cap in sorted(set(caps)):
        fn = prep.get(cap)
        block = fn(ctx) if fn else None
        if not block:
            return None
        text += "\n\n" + block
    return text


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def log_before(text: str, before_iso: str) -> str:
    """A dispatch log cut to the sections written before the stall (one file per target and agent
    collects every later dispatch too: those are the future)."""
    out, keep = [], False
    for line in text.splitlines(keepends=True):
        head = re.match(r"=== (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ) dispatch ", line)
        if head:
            keep = head.group(1) < before_iso
        if keep:
            out.append(line)
    return "".join(out)


def comment_at(comment: dict, at_iso: str) -> str | None:
    """A comment's body as it read at `at_iso`, from its edit history; None when unknowable (written
    after, or edited with no revision at or before that time)."""
    if (comment.get("createdAt") or "9") > at_iso:
        return None
    edits = sorted(
        (
            e
            for e in (comment.get("userContentEdits") or {}).get("nodes") or []
            if e.get("editedAt")
        ),
        key=lambda e: e["editedAt"],
    )
    if not edits:
        return comment.get("body")
    before = [e for e in edits if e["editedAt"] <= at_iso and e.get("diff") is not None]
    return before[-1]["diff"] if before else None


def continuations(rounds: Path, since: str = STALL_SINCE) -> dict[tuple[str, int, str], list[dict]]:
    """(repo, pr, issue target) -> the closer's open-PR continuation dispatches, oldest first."""
    out: dict[tuple[str, int, str], list[dict]] = {}
    with rounds.open(encoding="utf-8") as fh:
        for line in fh:
            if '"repair-dispatch"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if str(r.get("ts") or "") < since:
                continue
            for it in r.get("items") or []:
                if it.get("action") != "repair-dispatch" or it.get("repair_pr"):
                    continue
                if not str(it.get("reason") or "").startswith(CONTINUATION_REASONS):
                    continue
                repo = str(it["target"]).split("#")[0]
                out.setdefault((repo, int(it["pr"]), str(it["target"])), []).append(
                    {"ts": r["ts"], "agent": (it.get("repair") or {}).get("agent") or ""}
                )
    for v in out.values():
        v.sort(key=lambda d: d["ts"])
    return out


STALL_PR_QUERY = """query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n){
 merged mergeCommit{oid} files(first:100){nodes{path}}
 commits(last:100){nodes{commit{oid committedDate}}}
 closingIssuesReferences(first:5){nodes{number title body}}}}}"""


# ---- the PR as it stood at the stall (2026-12-10)
# A takeover agent in production reads the stalled PR: its body (the keepalive checklist says what is
# left), comments, reviews, diff and CI. The replay serves that frozen at the stall: title and
# labels from the timeline, body and comments from edit history, reviews submitted before
# it, checks completed by it, the diff of the stall head, and the failing jobs' log tails. On the 14
# usable real stalls, 7 carried unchecked boxes at the stall and 2 a red test check. 4 bodies changed, so
# the live PR would leak the ending. Every arm of a situation gets the same snapshot.
SNAPSHOT_VERSION = "4"  # 4: the brief and gh also use the historical PR title
LABEL_EVENTS = """pageInfo{hasNextPage endCursor} nodes{__typename
 ... on LabeledEvent{createdAt label{name}} ... on UnlabeledEvent{createdAt label{name}}}"""
LABEL_TYPES = "[LABELED_EVENT,UNLABELED_EVENT]"
TITLE_RENAME_EVENTS = """pageInfo{hasNextPage endCursor}
 nodes{... on RenamedTitleEvent{createdAt previousTitle currentTitle}}"""
SNAPSHOT_QUERY = """query($o:String!,$r:String!,$n:Int!,$h:GitObjectID!){repository(owner:$o,name:$r){
 pullRequest(number:$n){number title body createdAt baseRefName baseRefOid headRefName url
  userContentEdits(first:100){nodes{editedAt diff}}
  comments(first:100){totalCount pageInfo{hasNextPage endCursor} nodes{author{login} body createdAt
   userContentEdits(first:50){nodes{editedAt diff}}}}
  reviews(first:100){nodes{author{login} state body submittedAt}}
  timelineItems(first:100,itemTypes:%s){%s}
  titleRenames:timelineItems(first:100,itemTypes:[RENAMED_TITLE_EVENT]){%s}}
 object(oid:$h){... on Commit{checkSuites(first:50){nodes{workflowRun{workflow{name}}
  checkRuns(first:80){nodes{name status conclusion startedAt completedAt databaseId title summary}}}}}}}}""" % (
    LABEL_TYPES,
    LABEL_EVENTS,
    TITLE_RENAME_EVENTS,
)
COMMENTS_PAGE_QUERY = """query($o:String!,$r:String!,$n:Int!,$after:String!){repository(owner:$o,name:$r){
 pullRequest(number:$n){comments(first:100,after:$after){pageInfo{hasNextPage endCursor}
  nodes{author{login} body createdAt userContentEdits(first:50){nodes{editedAt diff}}}}}}}"""
LABELS_PAGE_QUERY = """query($o:String!,$r:String!,$n:Int!,$after:String!){repository(owner:$o,name:$r){
 pullRequest(number:$n){timelineItems(first:100,after:$after,itemTypes:%s){%s}}}}""" % (
    LABEL_TYPES,
    LABEL_EVENTS,
)
TITLE_RENAMES_PAGE_QUERY = (
    """query($o:String!,$r:String!,$n:Int!,$after:String!){
 repository(owner:$o,name:$r){pullRequest(number:$n){
  titleRenames:timelineItems(first:100,after:$after,itemTypes:[RENAMED_TITLE_EVENT]){%s}}}}"""
    % TITLE_RENAME_EVENTS
)
MAX_COMMENT_PAGES = 10  # 1,000 comments before a stall; past that the snapshot says it is short
MAX_LABEL_PAGES = 10
FAILING_CONCLUSIONS = {"FAILURE", "TIMED_OUT", "CANCELLED", "STARTUP_FAILURE", "ACTION_REQUIRED"}
SNAPSHOT_LOGS, SNAPSHOT_LOG_TAIL, SNAPSHOT_DIFF_CAP = 3, 3000, 300_000


def snapshot_path(c: dict) -> Path:
    return DATA / "stall-situations" / slug(f"{c['repo']}#{c['issue']}") / "pr-snapshot.json"


def snapshot_from(d: dict, c: dict) -> dict:
    """The stall-time view of a PR from SNAPSHOT_QUERY's `repository` answer (pure)."""
    at, pr = c["stall_at"], d["pullRequest"]
    body = comment_at(pr, at)
    renames = (pr.get("titleRenames") or {}).get("nodes", [])
    title = next(
        (event["previousTitle"] for event in renames if event["createdAt"] > at),
        pr.get("title") or "",
    )
    comments = []
    nodes = pr["comments"]["nodes"]
    # The earliest 100 are read: everything before the stall is held unless more than 100 comments
    # came before it, which `comments_truncated` says rather than serving a silently short history.
    truncated = pr["comments"].get("totalCount", len(nodes)) > len(nodes) and bool(
        nodes and nodes[-1]["createdAt"] <= at
    )
    for cm in nodes:
        text = comment_at(cm, at)
        if text is not None:
            who = (cm.get("author") or {}).get("login")
            comments.append({"author": {"login": who}, "body": text, "createdAt": cm["createdAt"]})
    reviews = [r for r in pr["reviews"]["nodes"] if r.get("submittedAt") and r["submittedAt"] <= at]
    labels: set[str] = set()
    for event in (pr.get("timelineItems") or {}).get("nodes", []):
        name = (event.get("label") or {}).get("name")
        if not name or event["createdAt"] > at:
            continue
        if event["__typename"] == "LabeledEvent":
            labels.add(name)
        else:
            labels.discard(name)
    checks = []
    for suite in ((d.get("object") or {}).get("checkSuites") or {}).get("nodes") or []:
        wf = ((suite.get("workflowRun") or {}).get("workflow") or {}).get("name")
        for run in suite["checkRuns"]["nodes"]:
            started = run.get("startedAt") or ""
            if not started or started > at:
                continue  # not yet started at the stall
            done = bool(run.get("completedAt")) and run["completedAt"] <= at
            checks.append(
                {
                    "name": run["name"],
                    "workflow": wf,
                    "status": "COMPLETED" if done else "IN_PROGRESS",
                    "conclusion": run.get("conclusion") if done else None,
                    "completedAt": run.get("completedAt") if done else None,
                    "id": run.get("databaseId"),
                    "title": run.get("title") if done else None,
                }
            )
    return {
        "version": SNAPSHOT_VERSION,
        "at": at,
        "head": c["base"],
        "number": pr["number"],
        "title": title,
        "body": body or "",
        "body_known": body is not None,
        "baseRefName": pr.get("baseRefName"),
        "baseRefOid": pr.get("baseRefOid"),
        "headRefName": pr.get("headRefName"),
        "url": pr.get("url"),
        "labels": sorted(labels),
        "comments": comments,
        "comments_truncated": truncated,
        "reviews": reviews,
        "checks": checks,
        "diff": None,
        "logs": {},
    }


def snapshot_rollup(snap: dict | None) -> str | None:
    """The closer's `checks` value (statusCheckRollup.state) as it read at the stall."""
    checks = (snap or {}).get("checks") or []
    if not checks:
        return None
    if any(x["conclusion"] in FAILING_CONCLUSIONS for x in checks):
        return "FAILURE"
    if any(x["status"] != "COMPLETED" for x in checks):
        return "PENDING"
    return "SUCCESS"


def unchecked_boxes(body: str) -> list[str]:
    """The checklist items still open in a PR body (the keepalive checklist: what was left)."""
    return [ln.strip() for ln in (body or "").splitlines() if re.match(r"\s*- \[ \] ", ln)]


def load_snapshot(c: dict) -> dict | None:
    if kind_of(c) != "stall" or c.get("source") != "closer":
        return None
    try:
        snap = json.loads(snapshot_path(c).read_text())
    except (OSError, ValueError):
        return None
    same = (
        snap.get("version") == SNAPSHOT_VERSION
        and snap.get("number") == c.get("pr")
        and snap.get("head") == c.get("base")
        and snap.get("at") == c.get("stall_at")
        # captured before comment paging and cut short: re-read it (an untruncated one is the same
        # either way, so it is kept, and with it the arm rows already scored on it)
        and not (snap.get("comments_truncated") and not snap.get("comments_paged"))
    )  # the cache is keyed by repo#issue: a later selection may pick another PR or stall of it
    return snap if same else None


PERMANENT_HTTP = re.compile(r"HTTP (?:404|410|422)\b")


def _gh_bytes(argv: list[str], what: str) -> bytes | None:
    """One REST read for a snapshot: its bytes; None when GitHub says the thing is gone (404/410/422,
    recorded as unavailable); TransportError for a timeout or a network/5xx/rate-limit failure, so a
    transient failure is never cached and never counts as an attempt."""
    await_api_budget()
    spend_api_call()
    try:
        r = subprocess.run(["gh", "api", *argv], capture_output=True, timeout=FETCH_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise TransportError(f"overlay: snapshot {what} timed out after {FETCH_TIMEOUT}s") from exc
    if r.returncode == 0:
        return r.stdout
    err = r.stderr.decode("utf-8", "replace")[-300:]
    if PERMANENT_HTTP.search(err):
        return None
    kind = (
        TransportError if is_network_failure(err) or re.search(r"HTTP 5\d\d", err) else RuntimeError
    )
    raise kind(f"overlay: snapshot {what}: {err[-200:]}")


def _graphql(query: str, ints: dict, strings: dict, what: str) -> dict:
    """One GraphQL read for a snapshot (GraphQL has its own budget; the REST reads keep the lanes'
    floor): its `repository`; a network failure is TransportError, never an attempt."""
    argv = ["gh", "api", "graphql", "-f", f"query={query}"]
    argv += [x for k, v in ints.items() for x in ("-F", f"{k}={v}")]
    argv += [x for k, v in strings.items() for x in ("-f", f"{k}={v}")]
    try:
        return json.loads(sh(argv, timeout=180).stdout)["data"]["repository"]
    except Exception as exc:  # noqa: BLE001 - a network failure is not an attempt (TransportError)
        text = f"{exc} {getattr(exc, 'stderr', '') or ''}"  # a process error keeps stderr apart
        transient = is_network_failure(text) or re.search(r"HTTP 5\d\d", text)
        kind = TransportError if transient else RuntimeError
        raise kind(f"overlay: snapshot {what}: {text[-200:]}") from exc


def capture_snapshot(c: dict) -> dict:
    """The stall-time snapshot of a real stall's PR, read once and kept beside the situation."""
    have = load_snapshot(c)
    if have is not None:
        return have
    owner, name = c["repo"].split("/")
    pr_args = {"o": owner, "r": name, "n": c["pr"]}
    repo_d = _graphql(
        SNAPSHOT_QUERY,
        pr_args,
        {"h": c["base"]},
        f"{c['repo']}#{c['pr']}",
    )
    comments = repo_d["pullRequest"]["comments"]
    for _ in range(MAX_COMMENT_PAGES - 1):  # read on until the comments pass the stall
        page = comments.get("pageInfo") or {}
        nodes = comments["nodes"]
        if not page.get("hasNextPage") or not nodes or nodes[-1]["createdAt"] > c["stall_at"]:
            break
        more = _graphql(
            COMMENTS_PAGE_QUERY,
            pr_args,
            {"after": page["endCursor"]},
            f"comments {c['repo']}#{c['pr']}",
        )["pullRequest"]["comments"]
        comments["nodes"] = nodes + more["nodes"]
        comments["pageInfo"] = more["pageInfo"]
    timeline = repo_d["pullRequest"].get("timelineItems") or {}
    page_info = timeline.get("pageInfo") or {}
    nodes = timeline.get("nodes") or []
    for page_index in range(MAX_LABEL_PAGES):
        if not page_info.get("hasNextPage") or (nodes and nodes[-1]["createdAt"] > c["stall_at"]):
            break
        if page_index == MAX_LABEL_PAGES - 1:
            raise RuntimeError(
                f"snapshot label history does not reach the stall for {c['repo']}#{c['pr']}"
            )
        page = _graphql(
            LABELS_PAGE_QUERY,
            pr_args,
            {"after": page_info["endCursor"]},
            f"labels {c['repo']}#{c['pr']}",
        )["pullRequest"]["timelineItems"]
        nodes = page["nodes"]
        timeline["nodes"].extend(nodes)
        page_info = page["pageInfo"]
    renames = repo_d["pullRequest"].get("titleRenames") or {}
    page = renames
    while (page.get("pageInfo") or {}).get("hasNextPage") and not any(
        event["createdAt"] > c["stall_at"] for event in page["nodes"]
    ):
        page = _graphql(
            TITLE_RENAMES_PAGE_QUERY,
            pr_args,
            {"after": page["pageInfo"]["endCursor"]},
            f"title renames {c['repo']}#{c['pr']}",
        )["pullRequest"]["titleRenames"]
        renames["nodes"].extend(page["nodes"])
    snap = snapshot_from(repo_d, c)
    snap["comments_paged"] = True
    # The base as a commit, never the branch: a merged PR's base branch now contains the stall head,
    # and a branch-to-head compare is then empty. Three dots diff from their merge base.
    base = snap.get("baseRefOid") or snap.get("baseRefName") or "main"
    diff = _gh_bytes(
        [
            "-H",
            "Accept: application/vnd.github.diff",
            f"repos/{c['repo']}/compare/{base}...{c['base']}",
        ],
        f"diff {c['repo']}#{c['pr']}",
    )
    snap["diff"] = (
        "(diff unavailable: GitHub no longer has it)"
        if diff is None
        else diff[:SNAPSHOT_DIFF_CAP].decode("utf-8", "replace")
    )
    failing = [x for x in snap["checks"] if x["conclusion"] in FAILING_CONCLUSIONS and x["id"]]
    for x in failing[:SNAPSHOT_LOGS]:
        log = _gh_bytes([f"repos/{c['repo']}/actions/jobs/{x['id']}/logs"], f"log {x['name']}")
        text = "" if log is None else log.decode("utf-8", "replace")
        snap["logs"][x["name"]] = text[-SNAPSHOT_LOG_TAIL:] or "(log unavailable: GitHub has none)"
    path = snapshot_path(c)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(snap, indent=1))
    os.replace(tmp, path)
    return snap


PR_FIELDS = (
    "number title body state url headRefOid headRefName baseRefName labels comments reviews "
    "statusCheckRollup"
).split()


def _pr_json(snap: dict, fields: list[str]) -> dict:
    full = {
        "number": snap["number"],
        "title": snap["title"],
        "body": snap["body"],
        "state": "OPEN",
        "url": snap.get("url"),
        "headRefOid": snap["head"],
        "headRefName": snap.get("headRefName"),
        "baseRefName": snap.get("baseRefName"),
        "labels": [{"name": n} for n in snap.get("labels") or []],
        "comments": snap.get("comments") or [],
        "reviews": snap.get("reviews") or [],
        "statusCheckRollup": [
            {"name": x["name"], "status": x["status"], "conclusion": x["conclusion"]}
            for x in snap.get("checks") or []
        ],
    }
    return {f: full.get(f) for f in fields}


def gh_answer(argv: list[str], snap: dict) -> tuple[int, str]:
    """What the stall-time `gh` answers (pure): `pr view|diff|checks` and `run view --log[-failed]`
    from the snapshot; anything else is refused, as in every stall arm."""
    args, i = [], 0
    while i < len(argv):  # -R/--repo names the same repository; drop it with its value
        if argv[i] in ("-R", "--repo"):
            i += 2
            continue
        args.append(argv[i])
        i += 1
    refuse = (
        1,
        f"{NET_BLOCK_NOTE}: only `gh pr view|diff|checks` and `gh run view --log-failed` "
        "answer here, from the pull request as it stood at the stall\n",
    )
    if args[:2] == ["pr", "view"]:
        if "--json" in args:
            k = args.index("--json")
            want = (args[k + 1] if k + 1 < len(args) else "").split(",")
            return 0, json.dumps(_pr_json(snap, [f for f in want if f]), indent=2) + "\n"
        out = f"{snap['title']} #{snap['number']}\nstate: OPEN\n\n{snap['body']}\n"
        if "--comments" in args:
            if snap.get("comments_truncated"):
                out += f"\n(only the first {len(snap.get('comments') or [])} comments are shown)\n"
            for cm in snap.get("comments") or []:
                out += f"\n--- {cm['author']['login']} ({cm['createdAt']})\n{cm['body']}\n"
        return 0, out
    if args[:2] == ["pr", "diff"]:
        return 0, (snap.get("diff") or "(no diff)") + "\n"
    if args[:2] == ["pr", "checks"]:
        rows, failed, pending = [], False, False  # gh: 1 when any check failed, else 8 if pending
        for x in snap.get("checks") or []:
            if x["status"] != "COMPLETED":
                state, pending = "pending", True
            elif x["conclusion"] in FAILING_CONCLUSIONS:
                state, failed = "fail", True
            elif x["conclusion"] in ("SKIPPED", "NEUTRAL"):
                state = "skipping"
            else:
                state = "pass"
            rows.append(f"{x['name']}\t{state}\t{x.get('completedAt') or ''}")
        rc = 1 if failed else (8 if pending else 0)
        return rc, ("\n".join(rows) or "no checks reported at the stall") + "\n"
    if args[:2] == ["run", "view"] and ("--log-failed" in args or "--log" in args):
        logs = snap.get("logs") or {}
        return 0, "".join(f"=== {k}\n{v}\n" for k, v in logs.items()) or "no failed job logs\n"
    return refuse


def frozen_shell(c: dict) -> str:
    """The stall arm's block when its situation has a snapshot: the same isolation as
    `net_block_shell` (empty gh config, no token), with a `gh` that answers from the snapshot."""
    root = DATA / "net-block" / "frozen" / slug(f"{c['repo']}#{c['issue']}")
    shim = root / "bin" / "gh"
    root.joinpath("bin").mkdir(parents=True, exist_ok=True)
    script = (
        f"#!{sys.executable}\nimport json, sys\nsys.path.insert(0, {str(Path(__file__).parent)!r})\n"
        "import replay_trial as rt\n"
        f"rc, out = rt.gh_answer(sys.argv[1:], json.load(open({str(snapshot_path(c))!r})))\n"
        "sys.stdout.write(out)\nsys.exit(rc)\n"
    )
    tmp = shim.with_name(f"gh.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(script)
    tmp.chmod(0o755)
    os.replace(tmp, shim)
    config = DATA / "net-block" / "gh-config"
    config.mkdir(parents=True, exist_ok=True)
    return _block_env(shim, config)


def stall_population(cands: list[dict], constructed: bool = False) -> list[dict]:
    """The stall situations run and graded. Real stalls only (owner, 2026-12-10): in 5 of 5 probed
    constructed (S2) situations the named commands PASS at the stall tree; only the merged PR's later
    tests fail, which no agent at the stall could know. Their rows stay on file (this filters the
    situations, never the stored rows); --constructed brings them back."""
    out = []
    for c in cands:
        if not constructed and c.get("source") == "attempt":
            continue
        if _pr_only_stall(c) and c.get("commands_from") == "issue":
            # Reuse the touched tests in saved selections without running commands from the live PR.
            cmds, files, why = pr_test_command(c.get("test_files") or [])
            if not cmds:
                print(f"reselect stall {c['repo']}#{c['pr']}: {why}", file=sys.stderr)
                continue
            c = {**c, "commands": cmds, "test_files": files, "commands_from": "pr-tests"}
        out.append(c)
    return out


def closer_stall(
    repo: str, pr: int, target: str, dispatches: list[dict], d: dict, issue: dict
) -> tuple[dict | None, str]:
    """One S1 situation from a continued PR's GitHub record, or (None, why it is not one)."""
    import lane_hooks

    if not d.get("merged") or not (d.get("mergeCommit") or {}).get("oid"):
        return None, "not merged"
    cmds = lane_hooks._issue_commands({"target": target, "issue_body": issue.get("body") or ""})
    files = test_files_named(cmds)
    touched = {f["path"] for f in d["files"]["nodes"]}
    commands_from = "issue"
    if not cmds or not files or not all(f in touched for f in files):
        # The issue names no usable test, so score with the test files the merged PR touched: the
        # control still requires them to fail at the stall head (merged versions overlaid) and pass at
        # the merge, so only a situation they discriminate is kept. 2026-12-10: 118 of 256 continued
        # PRs were dropped here (80 no runnable command, 38 the PR does not touch the named tests).
        cmds, files, why = pr_test_command(touched)
        if not cmds:
            return None, why
        commands_from = "pr-tests"
    commits = [n["commit"] for n in d["commits"]["nodes"]]
    chosen = None  # the LATEST continuation that left work behind it (a commit after it)
    for i, disp in enumerate(dispatches):
        before = [x for x in commits if x["committedDate"] <= disp["ts"]]
        if before and before[-1]["oid"] != commits[-1]["oid"]:
            chosen = (i, before[-1]["oid"])
    if chosen is None:
        return None, "no continuation left work after it"
    i, head = chosen
    at = dispatches[i]["ts"]
    stall: dict[str, Any] = {
        "pr": f"{repo}#{pr}",
        "attempt": i,
        "agents": [x["agent"] for x in dispatches[:i]],
        "stage": None,
        "checks": None,
        "head_moved": False,
    }
    key = f"{repo}#{target.split('#')[1]}"
    if i:
        prev = DISPATCH_LOGS / f"{slug(repo)}_{pr}.{dispatches[i - 1]['agent']}.log"
        try:
            cut = log_before(prev.read_text(encoding="utf-8", errors="replace"), at)
        except OSError:
            cut = ""
        if cut.strip():
            own = DATA / "stall-situations" / slug(key) / "previous.log"
            own.parent.mkdir(parents=True, exist_ok=True)
            own.write_text(cut, encoding="utf-8")
            stall["log"] = str(own)
    return {
        "kind": "stall",
        "source": "closer",
        "repo": repo,
        "issue": int(target.split("#")[1]),
        "title": issue.get("title") or "",
        "body": issue.get("body") or "",
        "pr": pr,
        "base": head,
        "merge": d["mergeCommit"]["oid"],
        "commands": cmds,
        "commands_from": commands_from,
        "test_files": files,
        "stall_at": at,
        "stall": stall,
    }, "ok"


MAX_PR_TEST_FILES = 12
PY_TEST_FILE = re.compile(r"(?:^|/)(?:test_[^/]+|[^/]+_test)\.py$")


def pr_test_files_touched(touched: Iterable[str]) -> list[str]:
    """The Python test files among the paths a PR touched."""
    return sorted(p for p in touched if PY_TEST_FILE.search(p))


def pr_test_command(touched: Iterable[str]) -> tuple[list[str], list[str], str]:
    """The fallback scorer from a PR's touched test files: (commands, files, "") or ([], [], why).
    Each path is shell-quoted: `score` runs commands through the shell."""
    files = pr_test_files_touched(touched)
    if not files:
        return [], [], "no usable test: the issue names none and the PR touches no test file"
    if len(files) > MAX_PR_TEST_FILES:
        return [], [], f"the PR touches {len(files)} test files (more than {MAX_PR_TEST_FILES})"
    return ["python3 -m pytest -p no:cov " + shlex.join(files)], files, ""


def select_closer_stalls(
    rounds: Path = CLOSER_ROUNDS, since: str = STALL_SINCE, why: dict | None = None
) -> list[dict]:
    """S1: every merged continued PR whose issue names runnable tests the PR touched (read-only)."""
    out: list[dict] = []
    for (repo, pr, target), dispatches in continuations(rounds, since).items():
        owner, name = repo.split("/")
        try:
            d = json.loads(
                sh(
                    ["gh", "api", "graphql", "-f", f"query={STALL_PR_QUERY}"]
                    + ["-F", f"o={owner}", "-F", f"r={name}", "-F", f"n={pr}"],
                    timeout=180,
                ).stdout
            )["data"]["repository"]["pullRequest"]
            number = int(target.split("#")[1])
            # GitHub's issues endpoint also accepts PR numbers and would return the live PR body.
            # PR-only targets use the touched tests for scoring and the snapshot for brief text.
            issue = (
                {}
                if number == pr
                else next(
                    (x for x in d["closingIssuesReferences"]["nodes"] if x["number"] == number),
                    None,
                )
            )
            if issue is None:
                await_api_budget()
                spend_api_call()
                issue = json.loads(
                    sh(
                        ["gh", "api", f"repos/{repo}/issues/{number}"]
                        + ["--jq", "{number:.number,title:.title,body:.body}"]
                    ).stdout
                )
            got, reason = closer_stall(repo, pr, target, dispatches, d, issue)
        except ApiBudgetExhausted as exc:
            exc.partial = out
            raise
        except Exception as exc:  # noqa: BLE001 - an unreadable PR is named, never guessed
            got, reason = None, f"lookup failed: {str(exc)[:120]}"
            print(f"select-stalls: {repo}#{pr}: {reason}", file=sys.stderr)
        if why is not None:
            why[reason] = why.get(reason, 0) + 1
        if got:
            out.append(got)
    return out


def select_attempt_stalls(why: dict | None = None) -> list[dict]:
    """S2: one generated stall per opener-replay issue with a usable control and a stored failed arm
    (changed something, scored failing). The baseline arm's attempt is preferred (a plain attempt);
    its diff and log are copied beside the situation."""
    cands = {f"{c['repo']}#{c['issue']}": c for c in load_json(_f("opener", "cands"))}
    usable = {r["key"] for r in load(_f("opener", "controls")) if r.get("usable")}
    failed: dict[str, dict] = {}
    for r in load(_f("opener", "arms")):
        if r["key"] not in usable or r["key"] not in cands or r.get("pass") or not counts(r):
            continue
        if r["key"] not in failed or (r["arm"] == "none" and failed[r["key"]]["arm"] != "none"):
            failed[r["key"]] = r
    out = []
    for key, r in failed.items():
        src = _f("opener", "runs") / slug(key) / f"{r['agent']}-{r['arm']}"
        diff, log = Path(f"{src}.diff"), Path(f"{src}.log")
        if not (diff.is_file() and diff.stat().st_size and log.is_file()):
            if why is not None:
                why["stored diff or log missing"] = why.get("stored diff or log missing", 0) + 1
            continue
        # Its own folder: closer_stall keeps a real stall's log for the same issue one level up (#2100).
        own = DATA / "stall-situations" / slug(key) / "attempt"
        own.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(diff, own / "attempt.diff")
        shutil.copyfile(log, own / "previous.log")
        c = cands[key]
        out.append(
            {
                "kind": "stall",
                "source": "attempt",
                **{k: c[k] for k in ("repo", "issue", "title", "body", "pr", "base", "merge")},
                "commands": c["commands"],
                "test_files": c.get("test_files") or test_files_named(c["commands"]),
                "attempt_diff": str(own / "attempt.diff"),
                "attempt_sha": hashlib.sha256((own / "attempt.diff").read_bytes()).hexdigest()[:16],
                "stall": {
                    "pr": key,
                    "attempt": 1,
                    "agents": [r["agent"]],
                    "log": str(own / "previous.log"),
                    "pr_labels": [],
                    "stage": None,
                    "checks": None,
                    "head_moved": False,
                },
            }
        )
        if why is not None:
            why["ok"] = why.get("ok", 0) + 1
    return out


def merge_sources(closer: list[dict], attempt: list[dict]) -> list[dict]:
    """One situation per issue: a real stall wins over a generated one for the same issue."""
    seen = {f"{c['repo']}#{c['issue']}" for c in closer}
    return closer + [c for c in attempt if f"{c['repo']}#{c['issue']}" not in seen]


def load_json(path: Path) -> list[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def avoid_previous(c: dict) -> set[str]:
    """The closer never hands a continuation back to the agent that just stalled it."""
    agents = (c.get("stall") or {}).get("agents") or []
    return {agents[-1]} if agents else set()


# Candidates whose UNBLOCKED pairs cannot grade them, with the reason printed beside their all-pairs line.
# redirect-plan (2026-12-10, before any net-blocked pair existed): live GitHub reads in 13 candidate-arm
# logs against 3 baseline logs, a one-sided leak of how the stall really ended.
# Since SNAPSHOT_VERSION 1 every current real-stall arm is served the stall-time PR (pr_frozen) and the
# pre-snapshot rows no longer match their fingerprint, so neither list below holds anything: kept as
# parameters for the next design that needs one. (redirect-plan was in both, 2026-12-10, before the
# snapshot: its candidate arms read the live PR, 10 unblocked logs against 3 baseline.)
CONTAMINATED: dict[str, str] = {}
# Candidates neither view can grade: printed REDIRECTED with the design that would give a real verdict.
# redirect-plan (2026-12-10): in production a takeover agent legitimately reads the PR AS IT STOOD AT
# THE STALL; the blocked replay refuses that read (underrates) and the unblocked one shows the future
# (overrates). The valid design serves a frozen stall-time snapshot.
REDIRECTED: dict[str, str] = {}

SOURCE_LABELS = {
    "closer": "real stalls (S1)",
    "attempt": "constructed situations from stored failed attempts, not stalls that happened (S2)",
}


def verdict(r: dict, adjusted: float | None) -> str:
    """The bar from CHECKPOINT.md (fixed 2026-12-10 before any arm ran)."""
    n = r["pairs"]
    if n < MIN_PAIRS:
        return f"SHORT ({n} of {MIN_PAIRS} pairs)"
    uplift = (r["cand_passed"] - r["base_passed"]) / n
    if uplift >= KEEP_UPLIFT and adjusted is not None and adjusted < ALPHA:
        return f"KEEP/BIND (uplift {uplift * 100:+.1f} points, Holm p {adjusted:.4f})"
    if uplift <= 0:
        # Named for what it measured, never for a decision: this replay's arm added nothing. It is not
        # a retirement verdict (CLAUDE.md §6). "RETIRE-ARGUING" was read as a recommendation to retire
        # (2026-12-12) for three capabilities whose replays had tested something else (A8, A9).
        return f"NO UPLIFT IN THIS REPLAY (uplift {uplift * 100:+.1f} points)"
    shown = "n/a" if adjusted is None else f"{adjusted:.4f}"
    return f"INCONCLUSIVE (uplift {uplift * 100:+.1f} points, Holm p {shown})"


def stall_report(
    rows: list[dict],
    cands: list[dict],
    candidates: Iterable[str],
    valid_keys: set[str] | None = None,
    contaminated: dict[str, str] | None = None,
    redirected: dict[str, str] | None = None,
) -> list[str]:
    """Each candidate against the shared baseline, with its verdict, per-source pairs and no-change
    rates (stall-watcher's block tells an agent to change nothing when the cause is outside the code).
    """
    arms = trial_arms((), candidates, False)
    base, rest = arms[0], arms[1:]
    source = {f"{c['repo']}#{c['issue']}": c.get("source") or "?" for c in cands}
    lines = []
    # Each verdict twice: all pairs, and the pairs whose both runs had live GitHub blocked (net_block).
    # Stall verdicts count scored runs that changed nothing (`count_no_change=True`), since the advice
    # under test can tell an agent not to edit; the changed-only figure is printed beside each verdict.
    # A candidate in CONTAMINATED takes its verdict from the net-blocked pairs only; its all-pairs line is
    # printed beside it, labelled, and never grades it. Holm runs over the verdict sources.
    blocked = [r for r in rows if r.get("net_block")]
    views = {}
    changed_views = {}
    for label, use in (("all pairs", rows), ("net-blocked pairs only", blocked)):
        res_ = {arm_name(a): compare(use, base, a, valid_keys, count_no_change=True) for a in rest}
        views[label] = (res_, holm({k: v["p"] for k, v in res_.items()}))
        ch_ = {arm_name(a): compare(use, base, a, valid_keys) for a in rest}
        changed_views[label] = (ch_, holm({k: v["p"] for k, v in ch_.items()}))
    contaminated = CONTAMINATED if contaminated is None else contaminated
    redirected = REDIRECTED if redirected is None else redirected
    chosen = {
        n: "net-blocked pairs only" if n in contaminated else "all pairs"
        for n in views["all pairs"][0]
    }
    graded = {n: views[chosen[n]][0][n] for n in chosen}
    graded_adj = holm({n: r["p"] for n, r in graded.items()})
    changed_graded = {n: changed_views[chosen[n]][0][n] for n in chosen}
    changed_adj = holm({n: r["p"] for n, r in changed_graded.items()})
    for name, src in chosen.items():
        if name in redirected:
            lines.append(f"closer:stall replay {name}: REDIRECTED ({redirected[name]})")
            lines.append(
                f"  {src} (refuses the stall-time PR read a takeover agent makes in production; "
                f"not graded): {verdict(graded[name], graded_adj[name])}"
            )
        else:
            lines.append(
                f"closer:stall replay {name} [{src}]: {verdict(graded[name], graded_adj[name])}"
            )
        other = "all pairs" if src != "all pairs" else "net-blocked pairs only"
        tag = (
            f"contaminated: {contaminated[name]}" if name in contaminated else "beside, not graded"
        )
        res_, adj_ = views[other]
        lines.append(f"  {other} ({tag}): {verdict(res_[name], adj_[name])}")
        lines.append(
            f"  changed pairs only (beside, not graded): "
            f"{verdict(changed_graded[name], changed_adj[name])}"
        )
    for name in chosen:
        lines.append(f"closer:stall replay {name} by source (all pairs):")
        # The bar is judged on the pooled pairs; each source's tally is printed under it, and the S2
        # situations are named for what they are: constructed from a stored failed attempt, not a
        # stall that happened.
        for src, label in SOURCE_LABELS.items():
            keys = {k for k, v in source.items() if v == src}
            if valid_keys is not None:
                keys &= valid_keys
            part = compare(rows, base, tuple(name.split("+")), keys, count_no_change=True)
            lines.append(
                f"  {label}: pairs {part['pairs']}; passed {part['cand_passed']} against "
                f"{part['base_passed']}; better {part['better']}, worse {part['worse']}"
            )
    lines += report(rows, (), candidates, valid_keys=valid_keys)
    for arm in [base] + rest:
        mine = [r for r in rows if r["arm"] == arm_name(arm) and not r.get("infra_error")]
        quiet = sum(1 for r in mine if not r.get("changed"))
        lines.append(f"  no change: {arm_name(arm)} {quiet} of {len(mine)} scored runs")
    nb = {(r["key"], r["agent"], r["arm"]) for r in rows if r.get("net_block")}
    for arm_n, (logs, mentions, hit) in live_reads(_f("stall", "runs"), nb).items():
        lines.append(
            f"  live GitHub reads in arm logs: {arm_n}: unblocked runs {logs} logs, {mentions} "
            f"mentions; blocked runs that called gh (refused, or answered from the stall-time "
            f"snapshot) {hit} logs"
        )
    return lines


# --------------------------------------------------------------------------- preflight (owner, 2026-12-12)
# A replay costs hours of agent seats; whether it CAN give a verdict is knowable from its own inputs
# before any agent starts. The 2026-12-10 trials skipped that question and three of the four verdicts
# said nothing about their capabilities (read-only assessments, 2026-12-12):
#   * deliberate-break-verifier: the treatment was already in the control. 292 of the 327 usable issue
#     bodies carry a "Deliberate break" task, because the issue format requires one, so the trial
#     compared the instruction twice with the instruction once.
#   * deliberate-break-verifier and runtime-ac-checks: the arm appended a paragraph ABOUT the
#     capability, while the capability is a machine check (local_verify.py, runtime_ac_gate.py) the
#     arm never ran.
#   * repo-playbook: 43 pairs could not show the bar at its base rate; nothing said so before the run.
# `preflight` measures each of those from the trial's own data and REFUSES a candidate that cannot
# give a real verdict, printing the numbers. `run` calls it and stops on a refusal; `--accept
# CAP:CHECK:REASON` lets a person proceed past one refusal with the reason printed beside the result.
# It decides from inputs present before the run, so it can never latch on its own output: a refusal
# is cleared by changing the design (the arm, the population, the bar) or by an accepted reason.
PREFLIGHT_CONTAMINATED = 0.5  # share of situations whose control already carries the treatment
PREFLIGHT_POWER = 0.8  # chance of KEEP/BIND when the true uplift is PREFLIGHT_EFFECT
# Power is asked at a true uplift ABOVE the bar. KEEP/BIND needs the OBSERVED uplift to reach
# KEEP_UPLIFT, so a capability whose true uplift is exactly the bar is kept about half the time at any
# sample size (measured 2026-12-12: power 0.50 at 96 pairs and at 1,000). The trial is sized to find
# an effect worth binding, twice the bar.
PREFLIGHT_EFFECT = 0.20
PREFLIGHT_MIN_BASE = 10  # judged baseline runs before the base rate counts as measured
PREFLIGHT_MIN_DISCORDANCE_PAIRS = 20  # pairs before the background discordance counts as measured
# Background discordance when unmeasured: 21 discordant of 159 pairs in the 2026-12-02 trial
# (results.jsonl, runtime-ac-checks). Printed as ASSUMED wherever it is used.
ASSUMED_DISCORDANCE = 21 / 159
PREFLIGHT_CHECKS = ("contamination", "mechanism", "reachability")
# A regex matching text that already carries a capability's INSTRUCTION. Optional: without one the
# contamination check falls back to the treatment's content (its `code` spans) and says so.
TREATMENT_MARKERS: dict[str, str] = {
    "deliberate-break-verifier": r"(?i)deliberate[- ]?break",
    "runtime-ac-checks": r"(?i)\b(run|execute)\b[^\n]{0,120}\bbefore\b[^\n]{0,30}\bpush",
}


class InspectionError(Exception):
    """A sibling module the mechanism check had to read could not be read or parsed."""


def _modules_used(fn: Callable) -> set[str]:
    """Find module imports and attribute loads, following calls at most four levels deep."""
    import ast
    import inspect
    import textwrap
    import types
    from functools import cache

    here = Path(__file__).resolve().parent
    used: set[str] = set()
    seen: dict[object, int] = {}
    Function = ast.FunctionDef | ast.AsyncFunctionDef

    def imported_names(node: ast.AST) -> dict[str, tuple[str, str | None]]:
        if isinstance(node, ast.Import):
            return {
                a.asname
                or a.name.partition(".")[0]: (
                    a.name if a.asname else a.name.partition(".")[0],
                    None,
                )
                for a in node.names
            }
        if isinstance(node, ast.ImportFrom) and node.module and not node.level:
            return {a.asname or a.name: (node.module, a.name) for a in node.names}
        return {}

    @cache
    def source(path: Path) -> ast.Module:
        # A sibling that is absent is not a module of this tree: nothing to follow. One that EXISTS
        # and cannot be read or parsed is an inspection failure, which must never read as "imports
        # none of them" (brief-only); mechanism_check reports it as unknown.
        if not path.exists():
            return ast.Module(body=[], type_ignores=[])
        try:
            return ast.parse(path.read_bytes())
        except (OSError, SyntaxError) as exc:
            raise InspectionError(f"could not read {path.name}: {exc}") from exc

    def visit_source(module: str, symbol: str, depth: int) -> None:
        if depth > 4:
            return
        # Siblings are flat source files. Resolving the path also rejects links outside this tree.
        path = (here / f"{module}.py").resolve()
        if path.parent != here:
            return
        body = source(path).body
        for node in reversed(body):
            if isinstance(node, Function) and node.name == symbol:
                imports = {name: ref for stmt in body for name, ref in imported_names(stmt).items()}
                visit(node, (path, symbol), depth, imports, {}, module)
                return

    def visit_live(callee: object, depth: int, home: Path | None = None) -> None:
        if not inspect.isfunction(callee) or depth >= seen.get(callee, 5):
            return
        path = Path(callee.__code__.co_filename).resolve()
        if depth and path != home and path.parent != here:
            return
        try:
            tree = ast.parse(textwrap.dedent(inspect.getsource(callee)))
        except (OSError, TypeError, SyntaxError):
            return
        if tree.body and isinstance(tree.body[0], Function):
            visit(tree.body[0], callee, depth, {}, callee.__globals__, home=path)

    def bind_target(
        target: ast.AST,
        shadowed: set[str],
        imports: dict[str, tuple[str, str | None]],
    ) -> None:
        if isinstance(target, ast.Name):
            shadowed.add(target.id)
            imports.pop(target.id, None)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                bind_target(elt, shadowed, imports)
        elif isinstance(target, ast.Starred):
            bind_target(target.value, shadowed, imports)

    def module_stem(
        name_id: str,
        imports: dict[str, tuple[str, str | None]],
        shadowed: set[str],
        bindings: dict[str, object],
    ) -> str | None:
        if name_id in shadowed:
            bound = bindings.get(name_id)
            return bound.__name__.partition(".")[0] if isinstance(bound, types.ModuleType) else None
        ref = imports.get(name_id)
        if ref and ref[1] is None:
            return ref[0].partition(".")[0]
        bound = bindings.get(name_id)
        if ref is None and isinstance(bound, types.ModuleType):
            return bound.__name__.partition(".")[0]
        return None

    def walk_call(
        target: ast.AST,
        imports: dict[str, tuple[str, str | None]],
        shadowed: set[str],
        bindings: dict[str, object],
        module: str | None,
        home: Path | None,
        depth: int,
    ) -> None:
        if isinstance(target, ast.Name):
            if target.id not in shadowed and target.id in imports:
                name, symbol = imports[target.id]
                used.add(name.partition(".")[0])
                if symbol is not None:
                    visit_source(name, symbol, depth + 1)
            elif module is not None and target.id not in shadowed:
                visit_source(module, target.id, depth + 1)
            else:
                visit_live(bindings.get(target.id), depth + 1, home)
        elif isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name):
            name_id = target.value.id
            if name_id not in shadowed:
                ref = imports.get(name_id)
                if ref and ref[1] is None:
                    used.add(ref[0].partition(".")[0])
                    visit_source(ref[0], target.attr, depth + 1)
                    return
            bound = bindings.get(name_id)
            if isinstance(bound, types.ModuleType):
                used.add(bound.__name__.partition(".")[0])
                visit_live(vars(bound).get(target.attr), depth + 1, home)

    def walk_expr(
        node: ast.AST,
        imports: dict[str, tuple[str, str | None]],
        shadowed: set[str],
        bindings: dict[str, object],
        module: str | None,
        home: Path | None,
        depth: int,
    ) -> None:
        if isinstance(node, ast.Call):
            for arg in node.args:
                walk_expr(arg, imports, shadowed, bindings, module, home, depth)
            for kw in node.keywords:
                if kw.value is not None:
                    walk_expr(kw.value, imports, shadowed, bindings, module, home, depth)
            walk_call(node.func, imports, shadowed, bindings, module, home, depth)
            return
        if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            walk_expr(node.value, imports, shadowed, bindings, module, home, depth)
            if isinstance(node.value, ast.Name):
                stem = module_stem(node.value.id, imports, shadowed, bindings)
                if stem:
                    used.add(stem)
            return
        for child in ast.iter_child_nodes(node):
            walk_expr(child, imports, shadowed, bindings, module, home, depth)

    def process_stmts(
        stmts: list[ast.stmt],
        imports: dict[str, tuple[str, str | None]],
        shadowed: set[str],
        bindings: dict[str, object],
        module: str | None,
        home: Path | None,
        depth: int,
    ) -> None:
        for stmt in stmts:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    name = alias.asname or alias.name.partition(".")[0]
                    if name not in shadowed:
                        bound = alias.name if alias.asname else alias.name.partition(".")[0]
                        imports[name] = (bound, None)
                continue
            if isinstance(stmt, ast.ImportFrom) and stmt.module and not stmt.level:
                for alias in stmt.names:
                    name = alias.asname or alias.name
                    if name not in shadowed:
                        imports[name] = (stmt.module, alias.name)
                continue
            if isinstance(stmt, ast.Assign):
                walk_expr(stmt.value, imports, shadowed, bindings, module, home, depth)
                for target in stmt.targets:
                    bind_target(target, shadowed, imports)
                continue
            if isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None:
                    walk_expr(stmt.value, imports, shadowed, bindings, module, home, depth)
                bind_target(stmt.target, shadowed, imports)
                continue
            if isinstance(stmt, ast.AugAssign):
                walk_expr(stmt.target, imports, shadowed, bindings, module, home, depth)
                walk_expr(stmt.value, imports, shadowed, bindings, module, home, depth)
                bind_target(stmt.target, shadowed, imports)
                continue
            if isinstance(stmt, ast.Return) and stmt.value is not None:
                walk_expr(stmt.value, imports, shadowed, bindings, module, home, depth)
                continue
            if isinstance(stmt, ast.Expr):
                walk_expr(stmt.value, imports, shadowed, bindings, module, home, depth)
                continue
            if isinstance(stmt, ast.For):
                walk_expr(stmt.iter, imports, shadowed, bindings, module, home, depth)
                bind_target(stmt.target, shadowed, imports)
                process_stmts(stmt.body, imports, shadowed, bindings, module, home, depth)
                process_stmts(stmt.orelse, imports, shadowed, bindings, module, home, depth)
                continue
            if isinstance(stmt, ast.With):
                for item in stmt.items:
                    if item.context_expr is not None:
                        walk_expr(
                            item.context_expr, imports, shadowed, bindings, module, home, depth
                        )
                    if item.optional_vars is not None:
                        bind_target(item.optional_vars, shadowed, imports)
                process_stmts(stmt.body, imports, shadowed, bindings, module, home, depth)
                continue
            if isinstance(stmt, ast.While):
                walk_expr(stmt.test, imports, shadowed, bindings, module, home, depth)
                process_stmts(stmt.body, imports, shadowed, bindings, module, home, depth)
                process_stmts(stmt.orelse, imports, shadowed, bindings, module, home, depth)
                continue
            if isinstance(stmt, ast.If):
                walk_expr(stmt.test, imports, shadowed, bindings, module, home, depth)
                process_stmts(stmt.body, imports, shadowed, bindings, module, home, depth)
                process_stmts(stmt.orelse, imports, shadowed, bindings, module, home, depth)
                continue
            if isinstance(stmt, ast.Assert) and stmt.msg is not None:
                walk_expr(stmt.test, imports, shadowed, bindings, module, home, depth)
                walk_expr(stmt.msg, imports, shadowed, bindings, module, home, depth)
                continue
            if isinstance(stmt, ast.Assert):
                walk_expr(stmt.test, imports, shadowed, bindings, module, home, depth)
                continue
            # Every other statement (try/except/finally, match, raise, del, ...): read its
            # expressions and the statement lists nested in it, so a call inside a try block
            # still counts.
            for _field, value in ast.iter_fields(stmt):
                items = value if isinstance(value, list) else [value]
                nested = [v for v in items if isinstance(v, ast.stmt)]
                if nested:
                    process_stmts(nested, imports, shadowed, bindings, module, home, depth)
                for v in items:
                    if isinstance(v, ast.expr):
                        walk_expr(v, imports, shadowed, bindings, module, home, depth)
                    elif isinstance(v, (ast.ExceptHandler, ast.match_case)):
                        process_stmts(v.body, imports, shadowed, bindings, module, home, depth)

    def visit(
        function: ast.FunctionDef | ast.AsyncFunctionDef,
        key: object,
        depth: int,
        imports: dict[str, tuple[str, str | None]],
        bindings: dict[str, object],
        module: str | None = None,
        home: Path | None = None,
    ) -> None:
        if depth >= seen.get(key, 5):
            return
        seen[key] = depth
        args = function.args
        shadowed = {
            a.arg
            for a in (
                *args.posonlyargs,
                *args.args,
                *([args.vararg] if args.vararg else []),
                *args.kwonlyargs,
                *([args.kwarg] if args.kwarg else []),
            )
        }
        scope_imports = dict(imports)
        process_stmts(function.body, scope_imports, shadowed, bindings, module, home, depth)

    visit_live(fn, 0)
    return used


def capability_entrypoints() -> dict[str, str]:
    """Each capability's declared entrypoint, from the ledger (read only, never created). Empty when
    the ledger is not on this machine: the mechanism check then says it cannot tell."""
    try:
        import capabilities

        rows = capabilities.load(create=False)
    except Exception:  # noqa: BLE001 - an unreadable ledger is reported as unknown, never as "runs"
        return {}
    return {name: str(r.get("entrypoint") or "") for name, r in (rows or {}).items()}


def mechanism_check(
    cap: str,
    prep: dict[str, Callable[[dict], str | None]],
    runners: Iterable[str],
    entrypoints: dict[str, str],
) -> dict:
    """Does the INVOKE arm run the capability's own code, or only tell the agent about it?

    `runs`: the capability has an arm runner, or its preparer imports its entrypoint module.
    `brief-only`: its preparer imports none of them, so the arm tests a paragraph about it.
    `unknown`: no preparer, or no declared entrypoint to compare with."""
    if cap in set(runners):
        return {"status": "runs", "detail": "an arm runner executes it on the invoke arm"}
    fn = prep.get(cap)
    entry = entrypoints.get(cap, "")
    stems = set(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\.py", entry))
    if fn is None or not stems:
        why = "no preparer" if fn is None else "no declared entrypoint (ledger absent or row empty)"
        return {"status": "unknown", "detail": why}
    try:
        used = _modules_used(fn)
    except InspectionError as exc:
        return {"status": "unknown", "detail": f"inspection incomplete: {exc}"}
    hit = sorted(stems & used)
    if hit:
        return {"status": "runs", "detail": f"its preparer imports {', '.join(hit)}"}
    return {
        "status": "brief-only",
        "detail": f"its preparer imports none of {', '.join(sorted(stems))} (entrypoint {entry})",
    }


def contamination_check(
    cap: str,
    situations: list[dict],
    base_caps: Iterable[str],
    prep: dict[str, Callable],
    markers: dict[str, str],
) -> dict:
    """How many applicable situations' CONTROL brief already carries the treatment.

    Instruction: the capability's marker matches the control brief. Content: every `code` span of
    the treatment block is already in the control brief. A situation counts as contaminated when the
    instruction is there, or, with no marker declared, when all of its content is."""
    marker = markers.get(cap)
    out: dict[str, Any] = {
        "applicable": 0,
        "instruction": 0,
        "content": 0,
        "contaminated": 0,
        "marker": marker,
    }
    applicable = instruction = content = contaminated = 0
    fn = prep.get(cap)
    if fn is None:
        return out
    for c in situations:
        target = f"{c['repo']}#{c['issue']}"
        block = fn({"target": target, "issue_body": c.get("body") or "", "lane": "opener"})
        control = brief(c, base_caps, prep, implement=lambda s: s)
        if not block or control is None:
            continue
        applicable += 1
        has_instruction = bool(marker and re.search(marker, control))
        spans = re.findall(r"`([^`\n]+)`", block)
        has_content = bool(spans) and all(s in control for s in spans)
        instruction += int(has_instruction)
        content += int(has_content)
        contaminated += int(has_instruction or (marker is None and has_content))
    out.update(
        applicable=applicable, instruction=instruction, content=content, contaminated=contaminated
    )
    return out


def keep_power(
    n: int,
    p0: float,
    q: float,
    k: int = 1,
    effect: float = PREFLIGHT_EFFECT,
    bar: float = KEEP_UPLIFT,
    alpha: float = ALPHA,
) -> float:
    """P(KEEP/BIND) for n pairs when the true uplift is `effect`.

    Pairs are discordant at rate q (the background), better-only minus worse-only = effect; a
    discordance below the effect is raised to it. KEEP needs (better - worse) / n >= bar and the
    one-sided sign test below alpha / k (Holm's first step, the most lenient it can be for k
    candidates). The ceiling 1 - p0 caps any uplift: an effect or a bar above it gives 0."""
    from math import exp, lgamma, log

    if n <= 0 or max(effect, bar) > 1 - p0 + 1e-12:
        return 0.0
    q = min(1.0, max(q, effect))
    r = (q + effect) / (2 * q)  # P(better | discordant)
    a = alpha / max(1, k)

    def log_binom(m: int, j: int, p: float) -> float:
        if p <= 0:
            return 0.0 if j == 0 else float("-inf")
        if p >= 1:
            return 0.0 if j == m else float("-inf")
        return lgamma(m + 1) - lgamma(j + 1) - lgamma(m - j + 1) + j * log(p) + (m - j) * log(1 - p)

    total = 0.0
    for d in range(n + 1):
        pd = exp(log_binom(n, d, q))
        if pd < 1e-12:
            continue
        need = -(-(d + bar * n) // 2)  # ceil: better - (d - better) >= bar * n
        need = max(int(need), 0)
        while need <= d and (sign_p(need, d) or 1.0) >= a:
            need += 1
        if need > d:
            continue
        total += pd * sum(exp(log_binom(d, b, r)) for b in range(need, d + 1))
    return total


def pairs_needed(p0: float, q: float, k: int = 1, target: float = PREFLIGHT_POWER) -> int | None:
    """The fewest pairs (in steps of 10) that reach `target` power at PREFLIGHT_EFFECT; None above
    1,000 or past the ceiling."""
    if max(KEEP_UPLIFT, PREFLIGHT_EFFECT) > 1 - p0:
        return None
    for n in range(MIN_PAIRS, 1001, 10):
        if keep_power(n, p0, q, k) >= target:
            return n
    return None


def preflight(
    usable: list[dict],
    rows: list[dict],
    baseline: Iterable[str],
    candidates: Iterable[str],
    *,
    kind: str = "opener",
    prep: dict[str, Callable] | None = None,
    runners: Iterable[str] | None = None,
    entrypoints: dict[str, str] | None = None,
    markers: dict[str, str] | None = None,
    accepted: dict[tuple[str, str], str] | None = None,
) -> tuple[list[str], dict[str, list[str]]]:
    """Lines to print, and per candidate the checks that refused it and were not accepted."""
    hooks: dict[str, Callable[[dict], str | None]] = preparers() if prep is None else prep
    if runners is None:
        import lane_hooks

        runners = list(getattr(lane_hooks, "ARM_RUNNERS", {}))
    entrypoints = capability_entrypoints() if entrypoints is None else entrypoints
    markers = TREATMENT_MARKERS if markers is None else markers
    accepted = accepted or {}
    arms = trial_arms(baseline, candidates, False)
    base = arms[0]
    keys = {f"{c['repo']}#{c['issue']}" for c in usable}
    judged = [r for r in rows if r["arm"] == arm_name(base) and r["key"] in keys and counts(r)]
    p0 = sum(bool(r["pass"]) for r in judged) / len(judged) if judged else None
    pairs = disc = 0
    for arm in {r["arm"] for r in rows} - {arm_name(base)}:
        caps = tuple(arm.split("+")) if arm != "none" else ()
        got = compare(rows, base, caps, keys)
        pairs, disc = pairs + got["pairs"], disc + got["discordant"]
    measured_q = pairs >= PREFLIGHT_MIN_DISCORDANCE_PAIRS
    q = disc / pairs if measured_q else ASSUMED_DISCORDANCE
    k = max(1, len(arms) - 1)
    lines = [
        f"preflight vs {arm_name(base)}: {len(usable)} usable situations; base rate "
        + (
            f"{p0:.2f} from {len(judged)} judged baseline runs"
            if p0 is not None and len(judged) >= PREFLIGHT_MIN_BASE
            else f"UNMEASURED ({len(judged)} of {PREFLIGHT_MIN_BASE} judged baseline runs)"
        )
        + f"; background discordance {q:.3f} "
        + (f"measured over {pairs} pairs" if measured_q else f"ASSUMED ({pairs} pairs measured)")
    ]
    refused: dict[str, list[str]] = {}
    for arm in arms[1:]:
        (cap,) = sorted(set(arm) - set(base))
        why: dict[str, str] = {}
        mech = mechanism_check(cap, hooks, runners, entrypoints)
        if mech["status"] != "runs":
            why["mechanism"] = f"{mech['status']}: {mech['detail']}"
        applicable = (
            [c for c in usable if brief(c, arm, hooks, implement=lambda s: s) is not None]
            if kind == "opener"
            else list(usable)
        )
        if kind == "opener":
            con = contamination_check(cap, applicable, base, hooks, markers)
            share = con["contaminated"] / con["applicable"] if con["applicable"] else 0.0
            con_line = (
                f"control already carries it in {con['contaminated']} of {con['applicable']} "
                f"(instruction {con['instruction']}, content {con['content']}; marker "
                f"{'declared' if con['marker'] else 'NOT declared'})"
            )
            if share >= PREFLIGHT_CONTAMINATED:
                why["contamination"] = con_line
        else:
            con_line = "control contamination not measured for stall briefs"
        n = len(applicable)
        if p0 is None or len(judged) < PREFLIGHT_MIN_BASE:
            power_line = (
                "base rate unmeasured: run `replay_trial.py run --baseline-only` on at least "
                f"{PREFLIGHT_MIN_BASE} situations first"
            )
            why["reachability"] = power_line
        else:
            power = keep_power(n, p0, q, k)
            need = pairs_needed(p0, q, k)
            power_line = (
                f"{n} applicable pairs at most; ceiling {(1 - p0) * 100:.0f} points against a bar of "
                f"{KEEP_UPLIFT * 100:.0f}; power {power:.3f} at a true +{PREFLIGHT_EFFECT * 100:.0f} "
                f"(needs {PREFLIGHT_POWER:.2f}"
                + (f", reached at ~{need} pairs)" if need else ", unreachable at any size)")
            )
            if power < PREFLIGHT_POWER:
                why["reachability"] = power_line
        open_ = [c for c in why if (cap, c) not in accepted]
        verdict_word = "REFUSE" if open_ else "PASS"
        lines.append(f"  {cap}: {verdict_word}")
        lines.append(f"    mechanism: {mech['status']} ({mech['detail']})")
        lines.append(f"    contamination: {con_line}")
        lines.append(f"    reachability: {power_line}")
        for check in why:
            if (cap, check) in accepted:
                lines.append(f"    ACCEPTED {check}: {accepted[(cap, check)]}")
        if open_:
            refused[cap] = open_
    return lines, refused


def parse_accepted(values: Iterable[str]) -> dict[tuple[str, str], str]:
    """`--accept CAP:CHECK:REASON`. The reason is printed beside every later result, so it must say
    something: at least 20 characters, and CHECK one of PREFLIGHT_CHECKS."""
    out: dict[tuple[str, str], str] = {}
    for v in values or []:
        cap, _, rest = v.partition(":")
        check, _, reason = rest.partition(":")
        if check not in PREFLIGHT_CHECKS or len(reason.strip()) < 20:
            raise SystemExit(
                f"--accept {v!r}: use CAP:CHECK:REASON with CHECK in {PREFLIGHT_CHECKS} and a "
                "reason of at least 20 characters"
            )
        out[(cap, check)] = reason.strip()
    return out


# --------------------------------------------------------------------------- CLI


def _caps(text: str) -> list[str]:
    return [c for c in (text or "").split(",") if c]


def inputs_since(kind: str = "opener") -> float:
    """When usable.json was last written: rows from before fingerprints existed are trusted after it.
    Stall rows always carry fingerprints, so their candidate file's write time never decides."""
    if kind != "opener":
        return 0.0
    try:
        return _p("usable.json").stat().st_mtime
    except OSError:
        return 0.0


def _report_lines(a: argparse.Namespace, cands: list[dict], controls: list[dict]) -> list[str]:
    kind = "stall" if a.stalls else "opener"
    since = inputs_since(kind)
    now = current_controls(controls, cands, since)
    if a.stalls:
        lines = stall_report(
            current_rows(arm_rows(kind), cands, since),
            cands,
            _caps(a.candidates),
            {k for k, r in now.items() if r.get("usable")},
        )
        usable = [k for k, r in now.items() if r.get("usable")]
        by = {f"{c['repo']}#{c['issue']}": c.get("source") for c in cands}
        per = {s: sum(1 for k in usable if by.get(k) == s) for s in ("closer", "attempt")}
        return (
            lines
            + [
                f"stall controls: {len(usable)} usable of {len(now)} checked "
                f"(closer {per['closer']}, attempt {per['attempt']}); situations {len(cands)}"
            ]
            + environment_status(cands, arm_rows(kind), controls)
        )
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
    # A replay is reconstructed work: it never credits a capability (redirect_policy.decide and the
    # keepalive supervisor emit heartbeats into the live ledger when this is "1"; CLAUDE.md §2).
    os.environ.pop("ORCH_CAPABILITY_HEARTBEATS", None)
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("select")
    s.add_argument("--repos", required=True, help="comma-separated owner/name")
    s.add_argument("--since", default=SINCE)
    st = sub.add_parser("select-stalls", help="stalled-PR situations (S1 closer + S2 attempt)")
    st.add_argument("--since", default=STALL_SINCE)
    st.add_argument("--rounds", default=str(CLOSER_ROUNDS))
    ps = sub.add_parser(
        "premerge-select", help="the pre-merge sweep's candidates (read-only GitHub)"
    )
    ps.add_argument("--repos", required=True, help="comma-separated owner/name")
    ps.add_argument("--since", default="2026-07-01T00:00:00Z")
    pc = sub.add_parser(
        "premerge-controls", help="named commands at each merged PR head (no agents)"
    )
    pc.add_argument("--jobs", type=int, default=4)
    pc.add_argument("--limit", type=int, default=0)
    sub.add_parser("premerge-report", help="the sweep's pass number")
    c = sub.add_parser("controls")
    c.add_argument("--jobs", type=int, default=4)
    c.add_argument("--stalls", action="store_true")
    c.add_argument("--constructed", action="store_true")
    for name in ("run", "report", "preflight"):
        p = sub.add_parser(name)
        p.add_argument("--baseline", default="")
        p.add_argument("--candidates", required=name != "run")
        p.add_argument("--include-all", action="store_true")
        p.add_argument("--stalls", action="store_true")
        p.add_argument("--constructed", action="store_true")
        if name in ("run", "preflight"):
            p.add_argument(
                "--accept",
                action="append",
                default=[],
                help="CAP:CHECK:REASON - proceed past one preflight refusal, reason printed",
            )
        if name == "run":
            p.add_argument("--agents", required=True)
            p.add_argument("--jobs", type=int, default=3)
            p.add_argument("--every-agent", action="store_true")
            p.add_argument("--limit", type=int, default=0)
            p.add_argument(
                "--baseline-only",
                action="store_true",
                help="run only the baseline arm (measures the base rate preflight needs)",
            )
    # Retention command
    pr = sub.add_parser("prune", help="prune old virtual environments from replay-trial")
    pr.add_argument("--dry-run", action="store_true")
    pr.add_argument("--json", action="store_true", help="print the report as JSON")
    a = ap.parse_args(argv)
    if a.cmd == "prune":
        report = prune_replay_trial(retention_days=replay_trial_retention_days(), dry_run=a.dry_run)
        print(json.dumps(report, indent=2) if a.json else format_replay_trial_retention(report))
        if a.json:
            print(format_replay_trial_retention(report), file=sys.stderr)
        return 1 if report["failed"] else 0
    if a.cmd == "select-stalls":
        why: dict[str, int] = {}
        try:
            closer = select_closer_stalls(Path(a.rounds), a.since, why)
        except ApiBudgetExhausted as exc:
            closer = list(exc.partial or [])
            old = load_json(_f("stall", "cands"))
            old_closer = [c for c in old if c.get("source") == "closer"]
            merged = merge_sources(merge_sources(closer, old_closer), old)
            _f("stall", "cands").parent.mkdir(parents=True, exist_ok=True)
            if merged != old:
                _f("stall", "cands").write_text(json.dumps(merged, indent=1))
            print(f"select-stalls stopped: {exc}", file=sys.stderr, flush=True)
            return 2
        stopped = ""
        try:
            attempt = select_attempt_stalls(why)
        except (
            ApiBudgetExhausted
        ) as exc:  # keep the closer's stalls, and what an earlier read stored
            stopped, attempt = str(exc), load_json(_f("stall", "cands"))
        found = merge_sources(closer, attempt)
        old = load_json(_f("stall", "cands"))
        _f("stall", "cands").parent.mkdir(parents=True, exist_ok=True)
        if found != old:
            _f("stall", "cands").write_text(json.dumps(found, indent=1))
        print(
            f"stall situations {len(found)} (closer {len(closer)}, attempt {len(found) - len(closer)})"
        )
        for reason, n in sorted(why.items(), key=lambda kv: -kv[1]):
            print(f"  {n:4d}  {reason}")
        if stopped:
            print(f"select-stalls stopped: {stopped}", file=sys.stderr, flush=True)
            return 2
        return 0
    if a.cmd.startswith("premerge-"):
        pcands = load_json(_f("premerge", "cands"))
        if a.cmd == "premerge-select":
            pfailed: list[str] = []
            found = select(a.repos.split(","), a.since, pfailed, premerge=True)
            _f("premerge", "cands").parent.mkdir(parents=True, exist_ok=True)
            if found != pcands:
                _f("premerge", "cands").write_text(json.dumps(found, indent=1))
            print(f"premerge candidates {len(found)}; lookups failed {len(pfailed)}")
            for lookup in pfailed:
                print(f"  {lookup}")
            return 0
        pcontrols = load(_f("premerge", "controls"))
        if a.cmd == "premerge-controls":
            todo = premerge_todo(pcontrols, pcands)
            todo = todo[: a.limit] if a.limit else todo
            for repo in dict.fromkeys(x["repo"] for _, x in todo):
                try:  # one repo's environment never stops the others' controls
                    venv(repo)
                except Exception as exc:  # noqa: BLE001 - its controls record the error themselves
                    print(f"venv {repo}: {str(exc)[:200]}", file=sys.stderr)
            with cf.ThreadPoolExecutor(a.jobs) as ex:
                for row in ex.map(lambda t: run_premerge_control(*t), todo):
                    print(row["key"], row["class"], flush=True)
            pcontrols = load(_f("premerge", "controls"))
        print("\n".join(premerge_report(pcontrols, pcands)))
        return 0
    kind = "stall" if getattr(a, "stalls", False) else "opener"
    cands = load_json(_f(kind, "cands"))
    if kind == "stall":
        cands = stall_population(cands, getattr(a, "constructed", False))
    if a.cmd == "select":
        failed: list[str] = []
        found = select(a.repos.split(","), a.since, failed)
        _p("usable.json").parent.mkdir(parents=True, exist_ok=True)
        if found != cands:  # an unchanged selection keeps its write time, and with it older rows
            _p("usable.json").write_text(json.dumps(found, indent=1))
        print(f"candidates {len(found)}; lookups failed {len(failed)}")
        return 0
    controls = load(_f(kind, "controls"))
    if a.cmd == "controls":
        todo = controls_todo(controls, cands, inputs_since(kind))
        for repo in dict.fromkeys(x["repo"] for _, x in todo):
            try:  # one repo's environment never stops the others' controls
                venv(repo)
            except Exception as exc:  # noqa: BLE001 - its controls record the error themselves
                print(f"venv {repo}: {str(exc)[:200]}", file=sys.stderr)
        with cf.ThreadPoolExecutor(a.jobs) as ex:
            control_futs = [ex.submit(run_controls, *t) for t in todo]
            try:
                for f in cf.as_completed(control_futs):
                    row = f.result()
                    print(row["key"], row["usable"], row["why"], flush=True)
            except ApiBudgetExhausted as exc:
                for f in control_futs:
                    f.cancel()
                print(f"controls stopped: {exc}", file=sys.stderr, flush=True)
                return 2
        return 0
    if a.cmd == "report":
        print("\n".join(_report_lines(a, cands, controls)))
        return 0
    since = inputs_since(kind)
    if a.cmd == "run" and not a.baseline_only and not _caps(a.candidates):
        ap.error("run: --candidates is required unless --baseline-only")
    if a.cmd == "preflight" or not a.baseline_only:
        ready = current_controls(controls, cands, since)
        pool = [x for x in cands if (ready.get(f"{x['repo']}#{x['issue']}") or {}).get("usable")]
        lines, refused = preflight(
            pool,
            current_rows(arm_rows(kind), cands, since),
            _caps(a.baseline),
            _caps(a.candidates),
            kind=kind,
            accepted=parse_accepted(a.accept),
        )
        print("\n".join(lines), flush=True)
        if refused:
            print(
                "preflight REFUSED: "
                + "; ".join(f"{c} ({', '.join(w)})" for c, w in sorted(refused.items()))
                + ". Change the design, or proceed past one refusal with --accept CAP:CHECK:REASON.",
                flush=True,
            )
            return 3
        if a.cmd == "preflight":
            return 0
    print("\n".join(environment_status(cands, arm_rows(kind), controls)), flush=True)
    ok = {k: r for k, r in current_controls(controls, cands, since).items() if r.get("usable")}
    usable = [(i, x) for i, x in enumerate(cands) if f"{x['repo']}#{x['issue']}" in ok]
    arms = trial_arms(_caps(a.baseline), _caps(a.candidates), a.include_all)
    if a.baseline_only:
        arms = arms[:1]
    if kind == "stall":  # the brief and the preparers read the snapshot: capture it before planning
        for _, x in usable:
            if x.get("source") == "closer":
                try:
                    capture_snapshot(x)
                except ApiBudgetExhausted as exc:
                    print(f"run stopped: {exc}", file=sys.stderr, flush=True)
                    return 2
                except Exception as exc:  # noqa: BLE001 - its arms record the failure themselves
                    print(f"snapshot {x['repo']}#{x['issue']}: {str(exc)[:200]}", file=sys.stderr)
    runs = plan(
        usable,
        current_rows(arm_rows(kind), cands, since),
        arms,
        _caps(a.agents),
        baseline_only=a.baseline_only,
        every_agent=a.every_agent,
        applicable=lambda x, arm: brief(x, arm, implement=lambda s: s) is not None,
        avoid=avoid_previous if kind == "stall" else (lambda c: set()),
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
            except ApiBudgetExhausted as exc:
                for pending in futs:
                    pending.cancel()
                print(f"run stopped: {exc}", file=sys.stderr, flush=True)
                print("\n".join(_report_lines(a, cands, controls)))
                return 2
            except Exception as exc:  # noqa: BLE001 - one broken run never stops the trial
                i, agent, arm = futs[f]
                append(_f(kind, "arms"), infra_row(i, cands[i], agent, arm, exc))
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
    ok(
        _venv_lock_path(Path("owner__repo")) == repo_lock_path_from_slug("owner__repo"),
        "prune resolves the flock file from the venv slug beside VENVS",
    )
    ok(
        repo_lock_path("owner/repo") == repo_lock_path_from_slug(slug("owner/repo")),
        "prune and repo_lock share one lock path per repo",
    )
    import tempfile

    with tempfile.TemporaryDirectory() as prune_tmp:
        global DATA, VENVS
        prune_data = Path(prune_tmp)
        prune_venvs = prune_data / "venvs"
        prune_venvs.mkdir(parents=True)
        old_data, old_venvs = DATA, VENVS
        DATA, VENVS = prune_data, prune_venvs
        try:
            now_ts = 1_700_000_000.0
            old_ts = now_ts - 45 * 86400
            v = prune_venvs / slug("owner/dry-selftest")
            (v / "bin").mkdir(parents=True)
            (v / "lib" / "python3.13" / "site-packages").mkdir(parents=True)
            (v / "bin" / "python").write_text("#!/bin/sh\n")
            (v / ".replay-ready").write_text("pytest\n")
            for root, dirs, files in os.walk(v, topdown=False):
                for name in dirs + files:
                    path = Path(root) / name
                    if not path.is_symlink():
                        os.utime(path, (old_ts, old_ts))
            os.utime(v, (old_ts, old_ts))
            seal(v)
            g = globals()
            saved_unseal, saved_rmtree = g["unseal"], shutil.rmtree

            def dry_run_forbids_unseal(_path: Path) -> None:
                raise AssertionError("dry_run must not call unseal")

            def dry_run_forbids_rmtree(_path, *_args, **_kwargs):
                raise AssertionError("dry_run must not call shutil.rmtree")

            g["unseal"] = dry_run_forbids_unseal
            shutil.rmtree = dry_run_forbids_rmtree  # type: ignore[assignment]  # deliberate selftest monkeypatch
            try:
                dry_report = prune_replay_trial(retention_days=30.0, now=now_ts, dry_run=True)
            finally:
                g["unseal"] = saved_unseal
                shutil.rmtree = saved_rmtree
            ok(dry_report.get("dry_run") is True, "prune dry_run sets dry_run on the report")
            ok(dry_report["venvs_removable"] == 1, "prune dry_run counts removable venvs")
            ok(
                dry_report["venvs_removed"] == 0 and dry_report["bytes_removed"] == 0,
                "prune dry_run removes nothing",
            )
            ok(v.exists(), "prune dry_run leaves expired venv on disk")
            ok(
                not repo_lock_path("owner/dry-selftest").exists(),
                "prune dry_run does not create the repo lock file",
            )
        finally:
            DATA, VENVS = old_data, old_venvs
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
    # A control that could not reach GitHub is retried; one that crashed locally uses an attempt.
    cand = [{"repo": "o/r", "issue": 1, "base": "b", "merge": "m", "commands": ["pytest t.py"]}]
    reset = {
        "key": "o/r#1",
        "usable": False,
        "infra_error": True,
        "fp": fingerprint(cand[0]),
        "why": "control error: ['gh', 'api'] rc=1: error connecting to api.github.com",
    }
    crash = {**reset, "why": "control error: ['git', 'apply'] rc=1: patch does not apply"}
    global venv_id
    saved_id, venv_id = venv_id, lambda v: "5"  # type: ignore[assignment]
    try:
        reset, crash = {**reset, "venv": "5"}, {**crash, "venv": "5"}
        ok(controls_todo([reset] * 5, cand) == [(0, cand[0])], "network control rows never exhaust")
        ok(controls_todo([crash] * MAX_ATTEMPTS, cand) == [], "a local crash still uses an attempt")
    finally:
        venv_id = saved_id
    # The lanes' share of the GitHub budget: wait for the reset below the reserve, never block unknown.
    waits: list[float] = []
    budget = iter([(10, 1060.0), (4999, 4660.0)])
    ok(
        await_api_budget(lambda: next(budget), waits.append, lambda: 1000.0) == 4999
        and waits == [65.0],
        "below the reserve: one wait until the reset, then go",
    )
    ok(await_api_budget(lambda: None, waits.append) is None and len(waits) == 1, "unknown: go")
    exhausted_waits: list[float] = []
    try:
        await_api_budget(lambda: (10, 1060.0), exhausted_waits.append, lambda: 1000.0, windows=3)
        ok(False, "exhausted budget stops after third wait")
    except ApiBudgetExhausted:
        ok(len(exhausted_waits) == 3, "exhausted budget stops after third wait")
    ok(
        is_network_failure("overlay: t.py rc=1: gh: API rate limit exceeded for user ID 1"),
        "a rate-limit refusal is not an attempt",
    )
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        clock, slept = [5000.0], []
        led = Path(tmp) / "calls.log"

        def snooze(s: float) -> None:
            slept.append(s)
            clock[0] += s

        spends = [_spend_api_call(led, lambda: clock[0], snooze, cap=2) for _ in range(2)]
        clock[0] += 10
        third = _spend_api_call(led, lambda: clock[0], snooze, cap=2)
        ok(
            spends == [1, 2] and sum(slept) == 3591.0 and max(slept) <= 600 and third == 1,
            "the replay's own calls: the third in an hour waits until the first falls out",
        )
    # A contaminated candidate is graded on its net-blocked pairs only.
    crow = [
        {**r(f"o/r#{i}", c_, ok_), "agent": "a", **({"net_block": True} if nb else {})}
        for i, nb in ((1, False), (2, True))
        for c_, ok_ in (([], False), (["redirect-plan"], True))
    ]
    cout = stall_report(
        crow,
        [],
        ["redirect-plan"],
        contaminated={"redirect-plan": "candidate arm read the live PR"},
        redirected={"redirect-plan": "needs a frozen-PR shim"},
    )
    ok(
        cout[0].startswith("closer:stall replay redirect-plan: REDIRECTED (needs a frozen-PR shim")
        and "not graded): SHORT (1 of" in cout[1]
        and cout[2].startswith(
            "  all pairs (contaminated: candidate arm read the live PR): SHORT (2 of"
        )
        and cout[3].startswith("  changed pairs only (beside, not graded): SHORT (1 of"),
        "redirect-plan is REDIRECTED; both views and changed-only printed under it, none graded",
    )
    nc_rows = [
        r("o/r#1", [], False),
        r("o/r#1", ["stall-watcher"], True),
        r("o/r#2", [], True),
        r("o/r#2", ["stall-watcher"], False, changed=False),
        r("o/r#3", [], True),
        r("o/r#3", ["stall-watcher"], False, changed=False, infra_error="boom"),
    ]
    nc_out = stall_report(nc_rows, [], ["stall-watcher"])
    ok(
        nc_out[0].startswith("closer:stall replay stall-watcher [all pairs]: SHORT (2 of 30")
        and nc_out[2].startswith("  changed pairs only (beside, not graded): SHORT (1 of 30"),
        "stall_report counts scored no-change runs in its verdict and prints changed pairs only beside it",
    )
    # The PR as it stood at the stall: body and comments as they read then, nothing after.
    fz_c = {
        "stall_at": "2026-11-10T05:00:00Z",
        "base": "h1",
    }
    fz_d: dict[str, Any] = {
        "pullRequest": {
            "number": 7,
            "title": "T",
            "body": "- [x] a\n- [x] b",
            "createdAt": "2026-11-09T00:00:00Z",
            "userContentEdits": {
                "nodes": [
                    {"editedAt": "2026-11-09T01:00:00Z", "diff": "- [x] a\n- [ ] b"},
                    {"editedAt": "2026-11-11T00:00:00Z", "diff": "- [x] a\n- [x] b"},
                ]
            },
            "timelineItems": {
                "nodes": [
                    {
                        "__typename": "LabeledEvent",
                        "createdAt": "2026-11-09T01:00:00Z",
                        "label": {"name": "agents:keepalive"},
                    },
                    {
                        "__typename": "UnlabeledEvent",
                        "createdAt": "2026-11-11T00:00:00Z",
                        "label": {"name": "agents:keepalive"},
                    },
                ]
            },
            "comments": {
                "nodes": [
                    {
                        "author": {"login": "u"},
                        "body": "early",
                        "createdAt": "2026-11-09T02:00:00Z",
                    },
                    {"author": {"login": "u"}, "body": "late", "createdAt": "2026-11-12T00:00:00Z"},
                ]
            },
            "reviews": {
                "nodes": [
                    {"state": "COMMENTED", "body": "r1", "submittedAt": "2026-11-09T03:00:00Z"},
                    {"state": "APPROVED", "body": "r2", "submittedAt": "2026-11-12T00:00:00Z"},
                ]
            },
        },
        "object": {
            "checkSuites": {
                "nodes": [
                    {
                        "workflowRun": {"workflow": {"name": "CI"}},
                        "checkRuns": {
                            "nodes": [
                                {
                                    "name": "t1",
                                    "conclusion": "FAILURE",
                                    "databaseId": 9,
                                    "startedAt": "2026-11-10T04:00:00Z",
                                    "completedAt": "2026-11-10T04:30:00Z",
                                },
                                {
                                    "name": "t2",
                                    "conclusion": "SUCCESS",
                                    "databaseId": 10,
                                    "startedAt": "2026-11-10T04:50:00Z",
                                    "completedAt": "2026-11-10T06:00:00Z",
                                },
                                {
                                    "name": "t3",
                                    "conclusion": "SUCCESS",
                                    "databaseId": 11,
                                    "startedAt": "2026-11-10T07:00:00Z",
                                    "completedAt": "2026-11-10T07:30:00Z",
                                },
                            ]
                        },
                    }
                ]
            }
        },
    }
    snap = snapshot_from(fz_d, fz_c)
    ok(
        snap["body"] == "- [x] a\n- [ ] b"
        and [x["body"] for x in snap["comments"]] == ["early"]
        and [x["body"] for x in snap["reviews"]] == ["r1"]
        and [(x["name"], x["status"]) for x in snap["checks"]]
        == [("t1", "COMPLETED"), ("t2", "IN_PROGRESS")]
        and snapshot_rollup(snap) == "FAILURE"
        and unchecked_boxes(snap["body"]) == ["- [ ] b"],
        "the snapshot holds the PR as it read at the stall: no later edit, comment, review or run",
    )
    snap["diff"], snap["logs"] = "D", {"t1": "boom"}
    rc_v, out_v = gh_answer(["pr", "view", "7", "-R", "o/r", "--json", "body,state,labels"], snap)
    ok(
        rc_v == 0
        and json.loads(out_v)
        == {"body": "- [x] a\n- [ ] b", "state": "OPEN", "labels": [{"name": "agents:keepalive"}]}
        and gh_answer(["pr", "checks"], snap)[0] == 1
        and "t1\tfail" in gh_answer(["pr", "checks"], snap)[1]
        and gh_answer(["pr", "diff"], snap) == (0, "D\n")
        and "boom" in gh_answer(["run", "view", "9", "--log-failed"], snap)[1]
        and gh_answer(["api", "repos/o/r/pulls/7"], snap)[0] == 1
        and gh_answer(["pr", "merge", "7"], snap)[0] == 1,
        "the stall-time gh answers view/diff/checks/logs from the snapshot and refuses the rest",
    )
    ok(
        pr_test_files_touched(["src/a.py", "tests/test_a.py", "pkg/b_test.py", "docs/test.md"])
        == ["pkg/b_test.py", "tests/test_a.py"],
        "a PR's Python test files",
    )
    ok(
        not snap["comments_truncated"]
        and snapshot_from(
            {
                **fz_d,
                "pullRequest": {
                    **fz_d["pullRequest"],
                    "comments": {
                        "totalCount": 150,
                        "nodes": fz_d["pullRequest"]["comments"]["nodes"][:1],
                    },
                },
            },
            fz_c,
        )["comments_truncated"],
        "a stall with more comments before it than were read says its history is short",
    )
    ok(
        pr_test_command(["tests/test_a b.py", "src/x.py"])
        == (["python3 -m pytest -p no:cov 'tests/test_a b.py'"], ["tests/test_a b.py"], "")
        and pr_test_command(["src/x.py"])[0] == []
        and len(pr_test_command([f"t/test_{i}.py" for i in range(MAX_PR_TEST_FILES)])[1])
        == MAX_PR_TEST_FILES
        and pr_test_command([f"t/test_{i}.py" for i in range(MAX_PR_TEST_FILES + 1)])[0] == [],
        "the PR-tests fallback quotes each path and keeps the file bound",
    )
    pop = [{"source": "closer"}, {"source": "attempt"}]
    ok(
        stall_population(pop) == pop[:1] and stall_population(pop, constructed=True) == pop,
        "real stalls by default; --constructed brings the constructed ones back",
    )
    real = {"kind": "stall", "source": "closer", "base": "b", "merge": "m", "commands": ["x"]}
    ok(
        arm_fingerprint(real) != arm_fingerprint({**real, "source": "attempt"})
        and fingerprint(real) == fingerprint({**real, "source": "attempt"}),
        "a real stall's arms are a new population under the snapshot; its control is unchanged",
    )
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "o__r#7"
        d.mkdir()
        p_log = d / "previous.log"
        p_log.write_text("log-a\n", encoding="utf-8")
        with_log = {**real, "stall": {"log": str(p_log)}}
        clean_fp = arm_fingerprint(with_log)
        clean_ctl = fingerprint(with_log)
        p_log.write_text("log-b\n", encoding="utf-8")
        ok(
            arm_fingerprint(with_log) == clean_fp,
            "without attempt.diff, a real stall's arm fingerprint is unchanged by log content",
        )
        (d / "attempt.diff").write_text("diff\n", encoding="utf-8")
        over_b = arm_fingerprint(with_log)
        p_log.write_text("log-a\n", encoding="utf-8")
        over_a = arm_fingerprint(with_log)
        ok(
            over_b != clean_fp
            and over_a != clean_fp
            and over_a != over_b
            and fingerprint(with_log) == clean_ctl,
            "with attempt.diff beside the log, arm_fingerprint follows log content; control stays unchanged",
        )
    # Live GitHub reads in arm logs, and the block every stall arm gets.
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp) / "o__r#1"
        d.mkdir()
        (d / "codex-redirect-plan.log").write_text(
            "exec gh pr view 626 --json\nexec gh api pulls/571\n"
        )
        (d / "codex-none.log").write_text(f"exec gh pr view 626\n{NET_BLOCK_NOTE}\n")
        (d / "cursor-none.log").write_text("edited src/a.py\n")
        ok(
            live_reads(Path(tmp)) == {"none": (0, 0, 1), "redirect-plan": (1, 2, 0)}
            and live_reads(Path(tmp), {("o/r#1", "codex", "redirect-plan")})["redirect-plan"]
            == (0, 0, 1),
            "a gh call in an unblocked run is a live read; in a blocked run, a refused attempt",
        )
    blk = net_block_shell()
    ok(
        blk.index("export PATH=") < blk.index("GH_CONFIG_DIR=") < blk.index("unset GH_TOKEN")
        and (DATA / "net-block" / "bin" / "gh").read_text().count(NET_BLOCK_NOTE) == 1,
        "the stall arms' block: a refusing gh first on PATH, an empty gh config, no token",
    )
    ok(
        blk.count("GH_REAL_BIN=") == 1 and blk.count("GH_CALL_LOGGER=off") == 1,
        "a login shell's gh logger hands over to the block's shim, and does not log arm calls",
    )
    # ---- stalled-PR situations (closer:stall, 2026-12-10)
    cm: dict[str, Any] = {
        "createdAt": "2026-12-01T00:00:00Z",
        "body": "now",
        "userContentEdits": {
            "nodes": [
                {"editedAt": "2026-12-03T06:00:00Z", "diff": "later"},
                {"editedAt": "2026-12-01T00:00:00Z", "diff": "first"},
            ]
        },
    }
    ok(comment_at(cm, "2026-12-02T00:00:00Z") == "first", "a comment as it read at the stall")
    ok(comment_at(cm, "2026-11-30T00:00:00Z") is None, "a comment written after the stall")
    ok(comment_at({**cm, "userContentEdits": {"nodes": []}}, "2026-12-09") == "now", "never edited")
    log = "=== 2026-12-01T00:00:00Z dispatch a ===\nold\n=== 2026-12-05T00:00:00Z dispatch b ===\nnew\n"
    ok(
        log_before(log, "2026-12-02T00:00:00Z") == "=== 2026-12-01T00:00:00Z dispatch a ===\nold\n",
        "a dispatch log is cut at the stall (later sections are the future)",
    )
    stub = {"x": lambda ctx: "X for " + ctx["stall"]["next_agent"], "n": lambda ctx: None}
    sc = {
        "kind": "stall",
        "repo": "o/r",
        "issue": 7,
        "pr": 9,
        "title": "t",
        "body": "b",
        "commands": ["pytest t.py"],
        "stall": {"agents": ["vibe"], "attempt": 1},
    }
    text = stall_brief(sc, ["x"], "cursor", stub, template="{target} {pr} {criteria} {brief}")
    ok(
        text is not None and "X for cursor" in text and "`pytest t.py` passes" in text,
        "the continuation brief plus the block, built for the arm's agent",
    )
    ok(stall_brief(sc, ["n"], "cursor", stub, template="{brief}") is None, "nothing to add: no arm")
    ok(
        brief(sc, ["x"], stub, implement=lambda s: s, agent="gemini") is not None,
        "brief routes stalls",
    )
    one = [(0, {**sc})]
    got = plan(one, [], [(), ("x",)], ["vibe", "cursor"], avoid=avoid_previous)
    ok(
        bool(got) and all(agent == "cursor" for _, agent, _ in got),
        "a stall never goes back to its last worker",
    )
    ok(
        fingerprint({**sc, "base": "b"}) != fingerprint({**sc, "base": "b", "attempt_sha": "z"}),
        "the previous attempt is a replay input",
    )
    ok(
        arm_fingerprint(sc) != arm_fingerprint({**sc, "stall": {"agents": ["muse"]}}),
        "what the preparers read is an arm input",
    )
    ok(
        _f(sc, "arms").name == "stall-arms.jsonl" and _f({}, "arms").name == "arms.jsonl",
        "stall evidence is kept apart from the opener trial's",
    )
    rp = {"pairs": 30, "base_passed": 10, "cand_passed": 14}
    ok(verdict(rp, 0.01).startswith("KEEP/BIND"), "keep: 30 pairs, +13 points, p .01")
    ok(verdict(rp, 0.2).startswith("INCONCLUSIVE"), "uplift without significance")
    ok(verdict({**rp, "cand_passed": 10}, None).startswith("NO UPLIFT"), "no uplift")
    ok(verdict({**rp, "pairs": 29}, 0.0).startswith("SHORT"), "29 pairs is no verdict")
    ok(
        verdict({**rp, "cand_passed": 12}, 0.01).startswith("INCONCLUSIVE"),
        "+6.7 points is not keep",
    )
    gh = {
        "merged": True,
        "mergeCommit": {"oid": "M"},
        "files": {"nodes": [{"path": "tests/test_a.py"}]},
        "commits": {
            "nodes": [
                {"commit": {"oid": "c1", "committedDate": "2026-12-01T00:00:00Z"}},
                {"commit": {"oid": "c2", "committedDate": "2026-12-02T12:00:00Z"}},
                {"commit": {"oid": "c3", "committedDate": "2026-12-04T00:00:00Z"}},
            ]
        },
    }
    issue = {
        "title": "t",
        "body": "## Acceptance Criteria\n- [ ] `pytest tests/test_a.py` passes\n",
    }
    disp = [
        {"ts": "2026-12-02T00:00:00Z", "agent": "vibe"},
        {"ts": "2026-12-03T00:00:00Z", "agent": "codex"},
        {"ts": "2026-12-05T00:00:00Z", "agent": "muse"},
    ]
    import lane_hooks

    # Asserted, never an `if`: a fixture the parser stops reading would otherwise skip these silently.
    ok(
        bool(lane_hooks._issue_commands({"target": "o/r#7", "issue_body": issue["body"]})),
        "the S1 fixture names a command",
    )
    global DISPATCH_LOGS
    saved, DISPATCH_LOGS = DISPATCH_LOGS, Path("/nonexistent-replay-selftest")
    try:
        sit, why = closer_stall("o/r", 9, "o/r#7", disp, gh, issue)
    finally:
        DISPATCH_LOGS = saved
    ok(
        sit is not None and sit["base"] == "c2" and sit["stall"]["attempt"] == 1,
        f"the latest continuation that left work: head c2 at attempt 1 ({why})",
    )
    ok(
        sit is not None and sit["stall"]["agents"] == ["vibe"] and "log" not in sit["stall"],
        "prior agents named; a log that is gone is left out (stall-watcher not applicable)",
    )
    historical = {**snap, "comments": [{"body": "<!-- keepalive-state:v1 {} --> first"}]}
    ok(
        sit is not None
        and stall_context(sit, "cursor", historical)["stall"]
        .get("keepalive_comment", "")
        .endswith("first"),
        "the keepalive state as it read at the stall",
    )
    ok(
        closer_stall("o/r", 9, "o/r#7", disp, {**gh, "merged": False}, issue)[0] is None,
        "an unmerged PR has no passing control",
    )
    srows = [
        {**r("o/r#1", [], False), "agent": "a"},
        {**r("o/r#1", ["x"], True), "agent": "a"},
        {**r("o/r#2", [], True), "agent": "a"},
        {**r("o/r#2", ["x"], True), "agent": "a"},
    ]
    scands = [
        {"repo": "o/r", "issue": 1, "source": "closer"},
        {"repo": "o/r", "issue": 2, "source": "attempt"},
    ]
    out = stall_report(srows, scands, ["x"])
    ok(
        any(ln.startswith("  real stalls (S1): pairs 1; passed 1 against 0") for ln in out)
        and any(
            "constructed situations" in ln and "pairs 1; passed 1 against 1" in ln for ln in out
        )
        and out[0].startswith("closer:stall replay x [all pairs]: SHORT (2 of 30 pairs)")
        and out[1].startswith("  net-blocked pairs only (beside, not graded): SHORT (0 of 30")
        and out[2].startswith("  changed pairs only (beside, not graded): SHORT (2 of 30"),
        "the verdict is pooled; each source's tally is printed under it, S2 named as constructed",
    )
    ok(
        merge_sources(
            [{"repo": "o/r", "issue": 1}],
            [{"repo": "o/r", "issue": 1}, {"repo": "o/r", "issue": 2}],
        )
        == [{"repo": "o/r", "issue": 1}, {"repo": "o/r", "issue": 2}],
        "a real stall wins",
    )
    print(f"replay_trial selftest: {checks} checks passed")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    raise SystemExit(main())
