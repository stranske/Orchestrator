#!/usr/bin/env python3
"""provision.py — ensure a LOCAL-DISK git worktree for a target so the dispatcher's
agent has a real checkout to work in AND can push.

CRITICAL (lane memory, 2026-06): `git worktree add` and `git push` from the Dropbox-backed
canonical checkouts (~/Library/CloudStorage/Dropbox/.../Code/<Repo>) FAIL —
  - worktree add: ".git/worktrees/... Operation not permitted" (Dropbox rejects the write)
  - push:        "mmap failed: Resource deadlock avoided" (can't mmap the Dropbox objects)
So we keep a LOCAL-disk canonical clone per repo under ~/.codex/orchestrator/repos/ (normal
fs) and add worktrees off THAT — both worktree add and push work on normal fs.

A linked worktree's git dir lives in that clone, outside the worktree, and codex >= 0.158 refuses
writes there under `--sandbox workspace-write`. A codex run that commits is therefore granted
exactly that dir plus the clone's objects/, refs/ and logs/ (adapters.codex_worktree_git_roots).
The clone's config and hooks stay read-only. A standalone clone per target would not avoid it:
codex protects a clone's own `.git` too, and only a grant of all of it would let the run commit.

  - closer target (PR repo#N): worktree on the PR's head branch (push updates the PR).
  - opener target (issue repo#N): worktree on a NEW branch off the repo's live default branch,
    unless that repo has an explicit non-default base override.

Pure helpers are selftested offline; `--smoke owner/repo#N opener|closer` provisions one
target live (clone + worktree) to verify the normal-fs path works, then cleans up.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ORCH = Path(__file__).resolve().parent
# Git checkouts MUST live on LOCAL disk: Dropbox rejects `git worktree add` ("Operation not permitted")
# and `git push` deadlocks ("mmap: Resource deadlock avoided"). The CODE now lives in the Dropbox
# Code/Orchestrator project dir, but these default to a fixed LOCAL runtime path regardless. Env-overridable.
LOCAL_RUNTIME = Path(os.environ.get("ORCH_LOCAL_RUNTIME", Path.home() / ".codex" / "orchestrator"))
REPOS_DIR = Path(
    os.environ.get("ORCH_REPOS_DIR", LOCAL_RUNTIME / "repos")
)  # local canonical clones
WORKTREES_DIR = Path(
    os.environ.get("ORCH_WORKTREE_BASE", LOCAL_RUNTIME / "worktrees")
)  # per-target worktrees
PROVISION_EVENTS_PATH = Path(
    os.environ.get("ORCH_PROVISION_EVENTS_PATH", LOCAL_RUNTIME / "provision-events.ndjson")
)

# Base branch a NEW opener branch is cut from only when it intentionally differs from the repo's
# default. Repos that follow their default must stay absent: default_branch() queries GitHub, while
# a redundant registration can outlive a branch rename and make every opener worktree fail.
BASE_BRANCH_OVERRIDES: dict[str, str] = {}


def parse_target(target: str) -> tuple[str, int | None]:
    """'stranske/Repo#123' -> ('stranske/Repo', 123); 'stranske/Repo' -> (..., None)."""
    if "#" in target:
        repo, num = target.split("#", 1)
        return repo.strip(), (int(num) if num.strip().isdigit() else None)
    return target.strip(), None


def repo_slug(repo: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", repo.replace("/", "__"))


def worktree_name(target: str, lane: str) -> str:
    repo, num = parse_target(target)
    return f"{repo_slug(repo)}__{num if num is not None else 'repo'}__{lane}"


def worktree_path(target: str, lane: str) -> Path:
    return WORKTREES_DIR / worktree_name(target, lane)


def canonical_path(repo: str) -> Path:
    return REPOS_DIR / repo_slug(repo)


# --- live git/gh ops --------------------------------------------------------
def _run(
    args: list[str], cwd: Path | None = None, check: bool = True, timeout: int | None = None
) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=check,
        timeout=timeout,
    )


def _wt_git(wt: Path, args: list[str], *, text: bool = True) -> subprocess.CompletedProcess:
    """git in an existing dispatch worktree, whose git dir an earlier agent could write (#452)."""
    import worktree_git  # lazy: worktree_git imports this module

    return worktree_git.run(wt, args, text=text)


def _fast_forward_if_only_behind(wt: Path) -> bool:
    """A clean worktree that is only BEHIND its upstream holds no work: fast-forward it and reuse it."""
    status = _wt_git(wt, ["status", "--porcelain"])
    if status.returncode != 0 or status.stdout.strip():
        return False
    upstream = _wt_git(
        wt, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]
    ).stdout.strip()
    if not upstream or "/" not in upstream:
        return False
    remote, _, branch = upstream.partition("/")
    _wt_git(wt, ["fetch", remote, branch])
    counts = _wt_git(wt, ["rev-list", "--left-right", "--count", f"{upstream}...HEAD"])
    try:
        behind, ahead = [int(part) for part in counts.stdout.split()[:2]]
    except Exception:
        return False
    if ahead:
        return False
    if behind:
        return _wt_git(wt, ["merge", "--ff-only", upstream]).returncode == 0
    return True


# Regenerable ignored content: dropped with the worktree. Anything else ignored is moved out first.
_REGENERABLE_IGNORED = {
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".hypothesis",
    ".tox",
    ".nox",
    ".venv",
    "venv",
    "node_modules",
    ".pytest-mplconfig",
}


def _regenerable(rel: str) -> bool:
    parts = Path(rel).parts
    return any(p in _REGENERABLE_IGNORED or p.endswith(".egg-info") for p in parts) or (
        Path(rel).name.startswith(".coverage")
    )


# ONE retention constant for the set-aside folder: both the age that makes an entry prunable and the prune itself.
SET_ASIDE_KEEP_DAYS = 30
_SET_ASIDE_STAMP = re.compile(r"-(\d{8}T\d{6}Z)$")


def _set_aside_dir() -> Path:
    return WORKTREES_DIR.parent / "set-aside"


def _set_aside_age(entry: Path) -> float:
    """When the entry was set aside: its name stamp, or its mtime when the name has no valid stamp."""
    match = _SET_ASIDE_STAMP.search(entry.name)
    if match:
        try:
            stamped = datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ")
            return stamped.replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass  # e.g. month 13: fall back to mtime, or the entry would never expire
    return entry.stat().st_mtime


def _prune_set_aside(event: dict, now: float | None = None) -> None:
    """Drain for <runtime>/set-aside/: entries older than SET_ASIDE_KEEP_DAYS are deleted. It runs on every
    set-aside, the only thing that adds entries, so the folder cannot grow without this running. Records the
    counts on the event, zero included, and never refuses: any failure, including an unreadable folder, is
    recorded in set_aside_prune_error and provisioning continues."""
    root = _set_aside_dir()
    now = time.time() if now is None else now
    cutoff = now - SET_ASIDE_KEEP_DAYS * 86400
    pruned: list[str] = []
    failed: list[str] = []
    try:
        entries = sorted(root.iterdir()) if root.is_dir() else []
    except OSError as exc:
        entries, failed = [], [f"{root}: {exc}"[:200]]
    for entry in entries:
        try:
            if _set_aside_age(entry) < cutoff:
                shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
                pruned.append(entry.name)
        except OSError as exc:
            failed.append(f"{entry.name}: {exc}"[:200])
    event["set_aside_prune"] = {
        "keep_days": SET_ASIDE_KEEP_DAYS,
        "entries": len(entries),
        "pruned": len(pruned),
        "remaining": len(entries) - len(pruned),
    }
    if pruned:
        print(
            f"provision: pruned {len(pruned)} of {len(entries)} set-aside entries older than "
            f"{SET_ASIDE_KEEP_DAYS}d from {root}"
        )
    if failed:
        event["set_aside_prune_error"] = "; ".join(failed[:5])


def _keep_ignored_files(wt: Path, name: str, event: dict) -> None:
    """Git-ignored files are in neither the preserved branch nor `git stash create`, and the worktree is
    force-removed next. Move ignored non-cache paths (agent outputs: on 2026-12-01 the 38 live opener
    worktrees held artifacts/ in 8, outputs/ in 2, analysis/ in 1) to <runtime>/set-aside/<name>/ first, kept
    SET_ASIDE_KEEP_DAYS. Never refuses:
    a refusal here would bring back the latch the set-aside exists to drain; a failure is recorded.
    """
    _prune_set_aside(event)
    listing = _wt_git(
        wt, ["ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z"]
    )
    if listing.returncode != 0:
        event["ignored_kept_error"] = (listing.stderr or "ls-files failed").strip()[:300]
        return
    dest_root = _set_aside_dir() / name
    kept, failed = [], []
    for rel in sorted({r.rstrip("/") for r in listing.stdout.split("\0") if r.strip("/")}):
        if _regenerable(rel):
            continue
        dest = dest_root / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(wt / rel), str(dest))
            kept.append(rel)
        except OSError as exc:
            failed.append(f"{rel}: {exc}"[:200])
    if kept:
        event.update(ignored_kept_dir=str(dest_root), ignored_kept=kept[:50])
        print(f"provision: kept {len(kept)} ignored path(s) from {wt} in {dest_root}")
    if failed:
        event["ignored_kept_error"] = "; ".join(failed[:5])


_GIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_IN_PROGRESS = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply")


def _save_leftovers(wt: Path, name: str, event: dict, *, patch: bool, why: str) -> None:
    """Keep what neither a branch nor `git stash create` can hold, in <runtime>/set-aside/<name>/_leftovers/:
    untracked files under untracked/, and (when `patch`) leftover.patch, `git diff --binary HEAD` of staged and
    unstaged changes, conflict markers included. STATE.txt records HEAD, the operation in progress and `git status`.
    The preserved branch keeps HEAD. Until 2026-12-05 an unfinished merge (unmerged paths: "Cannot save the current
    index state") or any untracked file refused every later dispatch with no drain: trip-planner#2121, 18 repair
    dispatches refused from 2026-12-05. Raises only when the patch cannot be written. An untracked file that cannot
    be moved is recorded as `leftovers_error`, and the caller then keeps the whole worktree instead of removing it.
    """
    dest = _set_aside_dir() / name / "_leftovers"
    dest.mkdir(parents=True, exist_ok=True)
    listing = _wt_git(wt, ["ls-files", "--others", "--exclude-standard", "-z"])
    moved, failed = [], []
    for rel in sorted(r for r in listing.stdout.split("\0") if r):
        target = dest / "untracked" / rel
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(wt / rel), str(target))
            moved.append(rel)
        except OSError as exc:
            failed.append(f"{rel}: {exc}"[:200])
    if patch:
        # Bytes, never text: text mode turns CRLF into LF, and the saved patch then no longer applies to HEAD.
        diff = _wt_git(wt, ["diff", "--binary", "HEAD"], text=False)
        if diff.returncode != 0:
            err = (diff.stderr or b"").decode("utf-8", "replace").strip()[:200]
            raise RuntimeError(
                f"cannot preserve uncommitted work in {wt}: git diff failed ({err}) "
                "(blocking 1, drainable 0: inspect the worktree)"
            )
        (dest / "leftover.patch").write_bytes(diff.stdout)
    git_dir = _wt_git(wt, ["rev-parse", "--absolute-git-dir"]).stdout.strip()
    ops = [op for op in _IN_PROGRESS if git_dir and (Path(git_dir) / op).exists()]
    head = _wt_git(wt, ["rev-parse", "HEAD"]).stdout.strip()
    status = _wt_git(wt, ["status", "--porcelain=v1"]).stdout
    (dest / "STATE.txt").write_text(
        f"worktree: {wt}\nHEAD: {head}\nin progress: {', '.join(ops) or 'none'}\nwhy set aside: {why}\n"
        f"patch: {'leftover.patch' if patch else 'none (changes are on the preserved branch)'}\n"
        f"untracked kept: {len(moved)}\n\ngit status --porcelain:\n{status}"
    )
    event.update(
        leftovers_dir=str(dest),
        leftovers_patch=patch,
        leftovers_untracked=moved[:50],
        leftovers_in_progress=ops,
    )
    if failed:
        event["leftovers_error"] = "; ".join(failed[:5])
    print(f"provision: kept leftovers of {wt} in {dest} (patch {patch}, {len(moved)} untracked)")


def _set_aside_worktree(canon: Path, wt: Path, target: str, lane: str, event: dict) -> str:
    """Owner decision 2026-11-05: a worktree holding a previous agent's unpushed or uncommitted work no longer
    blocks every later dispatch (359 refusals across 27 issues, 2026-11-03..05). Its work is kept on a
    `preserved/...` branch (uncommitted changes committed onto it), the worktree is removed, and the dispatch
    provisions fresh. A worktree a live process is still using is never touched: that refusal clears when the
    process exits. Returns the preserved branch name."""
    try:
        live = _live_holder_pids(wt)
    except ProbeBlindError:
        event.update(outcome="failed", cause="probe-blind")
        raise
    if live:
        raise RuntimeError(
            f"refusing to set aside worktree {wt} for {target} ({lane}): live pid {', '.join(sorted(live))} "
            "(blocking 1, drainable 1: clears when that process exits)"
        )
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    preserved = f"preserved/{worktree_name(target, lane)}-{stamp}"
    switched = _wt_git(wt, ["switch", "-c", preserved])
    if switched.returncode != 0:
        # An earlier agent can leave a cherry-pick, merge or rebase in progress, where git refuses to switch
        # branches (2026-11-05, Orchestrator#1129). Keep the work WITHOUT switching: the preserved branch takes
        # HEAD, and `git stash create` captures staged and unstaged changes as a commit on top of it without
        # touching the worktree. What that commit cannot hold (untracked files; every change when unmerged paths
        # make the stash fail) goes to the set-aside folder as files and a patch (_save_leftovers).
        if _wt_git(wt, ["branch", preserved, "HEAD"]).returncode != 0:
            raise RuntimeError(f"cannot preserve {wt}: {switched.stderr.strip()[:300]}")
        stash = _wt_git(wt, ["stash", "create", f"provision: preserve work from {wt.name}"])
        wip = stash.stdout.strip()
        stashed = stash.returncode == 0 and (
            not wip
            or (
                _GIT_SHA.fullmatch(wip) is not None
                and _wt_git(wt, ["branch", "-f", preserved, wip]).returncode == 0
            )
        )
        untracked = _wt_git(wt, ["ls-files", "--others", "--exclude-standard"]).stdout.strip()
        if not stashed or untracked:
            _save_leftovers(
                wt,
                f"{worktree_name(target, lane)}-{stamp}",
                event,
                patch=not stashed,
                why=(
                    switched.stderr.strip()[:200]
                    + (
                        "; stash failed: " + (wip or stash.stderr.strip())[:200]
                        if not stashed
                        else ""
                    )
                ),
            )
        event.update(preserved_without_switch=True)
    elif _wt_git(wt, ["status", "--porcelain"]).stdout.strip():
        _wt_git(wt, ["add", "-A"])
        committed = _wt_git(
            wt,
            [
                "-c",
                "user.name=orchestrator-provision",
                "-c",
                "user.email=orchestrator-provision@localhost",
                "commit",
                "--no-verify",
                "-m",
                f"provision: preserve uncommitted work from {wt.name} before re-provisioning",
            ],
        )
        if committed.returncode != 0:
            raise RuntimeError(
                f"cannot preserve uncommitted work in {wt}: {committed.stderr.strip()[:300]}"
            )
    _keep_ignored_files(wt, f"{worktree_name(target, lane)}-{stamp}", event)
    if event.get("leftovers_error"):
        # An untracked file could not be moved out, so removing the worktree would delete its only copy. The whole
        # worktree goes to the set-aside folder instead, and the dispatch still provisions fresh.
        kept_tree = _set_aside_dir() / f"{worktree_name(target, lane)}-{stamp}" / "_worktree"
        kept_tree.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(wt), str(kept_tree))
        except OSError as exc:
            raise RuntimeError(
                f"cannot set aside {wt}: untracked files could not be saved ({event['leftovers_error'][:200]}) "
                f"and the worktree could not be moved ({exc}) (blocking 1, drainable 0: inspect the worktree)"
            ) from exc
        event["leftovers_worktree"] = str(kept_tree)
    else:
        _run(["git", "-C", str(canon), "worktree", "remove", "--force", str(wt)])
    _run(["git", "-C", str(canon), "worktree", "prune"])
    event.update(set_aside=str(wt), preserved_branch=preserved)
    print(f"provision: set aside stale worktree {wt}; its work is on branch {preserved}")
    return preserved


def _existing_worktree_reuse_error(wt: Path) -> str | None:
    """Return a reason an existing worktree is unsafe to reuse for a fresh dispatch."""
    status = _wt_git(wt, ["status", "--porcelain"])
    if status.returncode != 0:
        detail = (status.stderr or status.stdout or "git status failed").strip()
        return f"existing worktree status failed: {detail[:300]}"
    changed = [line for line in status.stdout.splitlines() if line.strip()]
    if changed:
        preview = "; ".join(changed[:5])
        suffix = "..." if len(changed) > 5 else ""
        return f"existing worktree has uncommitted changes: {preview}{suffix}"

    upstream = _wt_git(
        wt, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"]
    ).stdout.strip()
    if not upstream:
        return None
    counts = _wt_git(wt, ["rev-list", "--left-right", "--count", f"{upstream}...HEAD"])
    if counts.returncode != 0:
        detail = (counts.stderr or counts.stdout or "rev-list failed").strip()
        return f"existing worktree divergence check failed: {detail[:300]}"
    try:
        behind, ahead = [int(part) for part in counts.stdout.split()[:2]]
    except Exception:
        return f"existing worktree divergence check returned unexpected output: {counts.stdout.strip()!r}"
    if ahead or behind:
        return f"existing worktree diverges from {upstream}: ahead={ahead} behind={behind}"
    return None


def default_branch(repo: str) -> str:
    try:
        out = _run(
            [
                "gh",
                "repo",
                "view",
                repo,
                "--json",
                "defaultBranchRef",
                "-q",
                ".defaultBranchRef.name",
            ],
            check=False,
        ).stdout.strip()
        return out or "main"
    except Exception:
        return "main"


def base_branch(repo: str) -> str:
    return BASE_BRANCH_OVERRIDES.get(repo) or default_branch(repo)


def ensure_canonical(repo: str) -> Path:
    """Clone the repo to a local-disk canonical mirror (once), else fetch --prune."""
    path = canonical_path(repo)
    if (path / ".git").is_dir():
        _run(["git", "-C", str(path), "fetch", "--prune", "origin"], check=False)
        return path
    REPOS_DIR.mkdir(parents=True, exist_ok=True)
    _run(["gh", "repo", "clone", repo, str(path)])  # uses gh auth; normal-fs => push works
    return path


def exact_head_worktree(target: str, head: str, *, purpose: str = "panel") -> str:
    """Share exact-commit provisioning without sharing a caller's mutable branch tree."""
    if not re.fullmatch(r"[0-9a-fA-F]{40}", head or ""):
        raise RuntimeError("exact checkout requires a full commit SHA")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", purpose):
        raise RuntimeError("invalid exact checkout purpose")
    repo, num = parse_target(target)
    canon = ensure_canonical(repo)
    WORKTREES_DIR.mkdir(parents=True, exist_ok=True)
    wt = WORKTREES_DIR / f"{purpose}-{repo_slug(repo)}-{num}-{head[:12]}"
    if wt.exists():
        current = _run(["git", "-C", str(wt), "rev-parse", "HEAD"], check=False, timeout=60)
        status = _run(
            ["git", "-C", str(wt), "status", "--porcelain", "--untracked-files=all"],
            check=False,
            timeout=60,
        )
        if (
            current.returncode == status.returncode == 0
            and current.stdout.strip() == head
            and not status.stdout.strip()
        ):
            return str(wt)
        raise RuntimeError("existing exact worktree is dirty or at another head; refusing reuse")
    fetched = _run(
        ["git", "-C", str(canon), "fetch", "-q", "origin", head], check=False, timeout=60
    )
    if fetched.returncode != 0:
        raise RuntimeError("cannot fetch exact checkout commit")
    added = _run(
        ["git", "-C", str(canon), "worktree", "add", "-q", "--detach", str(wt), head],
        check=False,
        timeout=60,
    )
    if added.returncode != 0:
        raise RuntimeError(
            f"cannot check out {head[:12]} for {target}: {added.stderr.strip()[:300]}"
        )
    return str(wt)


@contextmanager
def temporary_exact_head_worktree(target: str, head: str):
    """Remove only this invocation's disposable checkout, including test-created caches."""
    wt = exact_head_worktree(target, head, purpose=f"runtime-ac-{uuid.uuid4().hex}")
    try:
        yield wt
    finally:
        body_error = sys.exc_info()[1]
        canon = canonical_path(parse_target(target)[0])
        removed = _run(
            ["git", "-C", str(canon), "worktree", "remove", "--force", wt],
            check=False,
            timeout=60,
        )
        prune_error = ""
        if removed.returncode != 0:
            shutil.rmtree(wt, ignore_errors=True)
            pruned = _run(["git", "-C", str(canon), "worktree", "prune"], check=False, timeout=60)
            if pruned.returncode != 0:
                prune_error = f"git worktree prune failed: {pruned.stderr.strip()[:300]}"
        if Path(wt).exists() or prune_error:
            cleanup_err = RuntimeError(
                f"cannot remove runtime-AC checkout {wt}: "
                f"{prune_error or removed.stderr.strip()[:300]}"
            )
            # Retain both failures rather than silently hiding cleanup behind verification.
            raise cleanup_err from body_error


def _pr_head_branch(repo: str, num: int) -> str:
    out = _run(
        ["gh", "pr", "view", str(num), "-R", repo, "--json", "headRefName", "-q", ".headRefName"],
        check=False,
    ).stdout.strip()
    if not out:
        raise RuntimeError(f"could not resolve head branch for {repo}#{num}")
    return out


class ProbeBlindError(RuntimeError):
    """Process inspection cannot establish its own visibility."""


def _pgrep_base() -> list[str]:
    """BSD/macOS pgrep excludes itself AND all of its ancestors unless `-a` is given, so without it
    the self-visibility check can never see the calling process and every reclaim is refused as
    probe-blind on the machine the dispatcher runs on. Linux procps pgrep uses `-a` for "print the
    full command line" instead, which would break the pid parsing, so add it only on Darwin."""
    return ["pgrep", "-a"] if sys.platform == "darwin" else ["pgrep"]


def _live_holder_pids(holder: Path) -> set[str]:
    """Inspect cwd and argv using canonical path components, never string prefixes."""
    root = Path(os.path.realpath(holder))
    roots = {holder, root}

    def within(path: str) -> bool:
        candidate = Path(os.path.realpath(path))
        return candidate == root or root in candidate.parents

    def probe(args: list[str], *, no_matches: bool = False) -> str:
        try:
            result = _run(args, check=False)
        except OSError as exc:
            raise RuntimeError(
                f"cannot check live processes for {holder}: {args[0]}: {exc}"
            ) from exc
        # lsof/pgrep use 1 for no matches; diagnostics make that an inspection failure.
        if result.returncode != 0 and not (
            no_matches
            and result.returncode == 1
            and not result.stdout.strip()
            and not result.stderr.strip()
        ):
            raise RuntimeError(
                f"cannot check live processes for {holder}: {args[0]} "
                f"exited {result.returncode}: {result.stderr.strip()}"
            )
        return result.stdout

    def require_visible(visible: bool, mechanism: str) -> None:
        if not visible:
            raise ProbeBlindError(
                f"cannot verify that no process holds {holder}: "
                f"process listing cannot see this process ({mechanism})"
            )

    self_pid = str(os.getpid())
    cwd_visible = False
    pids = set()
    # One scan for all processes, on macOS and Linux; -F also emits p<pid> records.
    pid = None
    for line in probe(["lsof", "-a", "-d", "cwd", "-Fn"], no_matches=True).splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("n") and pid:
            if pid == self_pid and Path(os.path.realpath(line[1:])) == Path.cwd().resolve():
                cwd_visible = True
            if within(line[1:]):
                pids.add(pid)
    if pids:
        return pids
    # pgrep is only a candidate search: its regex also finds sibling prefixes such
    # as wt__10 for wt__1. Validate every candidate through the argv scan below.
    # Scan all ps rows as well, since aliases need not contain either holder spelling.
    for spelling in sorted(roots):
        probe([*_pgrep_base(), "-f", re.escape(str(spelling))], no_matches=True)
    argv_visible = False
    # -ww prevents terminal/pipe width from silently cutting off path arguments.
    for line in probe(["ps", "-axww", "-o", "pid=,command="]).splitlines():
        fields = line.strip().split(None, 1)
        if len(fields) != 2:
            continue
        pid, command = fields
        if pid == self_pid and command.strip():
            argv_visible = True
        try:
            args = shlex.split(command)
        except ValueError:
            args = command.split()
        # ps does not quote argv elements containing spaces. Preserve literal holder
        # spellings too, with component boundaries so wt__1 never matches wt__10.
        literal_holder = any(
            re.search(r"(?:^|[\s=\"'])" + re.escape(str(spelling)) + r"(?=$|[\s/\"'])", command)
            for spelling in roots
        )
        if literal_holder or any(within(arg.split("=", 1)[-1]) for arg in args if "/" in arg):
            pids.add(pid)
    if not pids:
        require_visible(cwd_visible, "lsof")
        require_visible(
            self_pid in probe([*_pgrep_base(), "-f", "."], no_matches=True).split(), "pgrep"
        )
        require_visible(argv_visible, "ps")
    return pids


def _preserve_dirty_holder(holder: Path, branch: str, event: dict) -> None:
    """Free an idle branch in place; retain every tracked, untracked and ignored byte."""
    import claims

    repo, _ = parse_target(event["target"])
    prefix = repo_slug(repo) + "__"
    number = (
        re.match(r"(\d+)__", holder.name[len(prefix) :]) if holder.name.startswith(prefix) else None
    )
    holder_target = f"{repo}#{number[1]}" if number else event["target"]
    claim_path = claims._claims_dir() / claims._slug(holder_target)
    if claim_path.exists() and (claims._read_meta(claim_path) or {}).get("pid") != os.getpid():
        raise RuntimeError(
            f"native holder claim for {holder_target} remains; blocking 1, drainable 1: "
            "its original owner must reconcile and relay terminal custody"
        )
    try:
        live = _live_holder_pids(holder)
    except ProbeBlindError:
        event.update(outcome="failed", cause="probe-blind")
        raise
    if live:
        raise RuntimeError(
            f"refusing to preserve dirty worktree {holder}: live pid {', '.join(sorted(live))} "
            "(blocking 1, drainable 1: clears when that process exits)"
        )
    head = _wt_git(holder, ["rev-parse", "HEAD"])
    status = _wt_git(
        holder, ["--no-optional-locks", "status", "--porcelain", "--untracked-files=all"]
    )
    if head.returncode or status.returncode:
        raise RuntimeError(f"cannot bind dirty holder state {holder}; preserve it")
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    holder_slug = re.sub(r"[^A-Za-z0-9_-]+", "_", holder.name).strip("_") or "holder"
    preserved = f"preserved/{holder_slug}-{stamp}"
    created = _wt_git(holder, ["branch", preserved, "HEAD"])
    if created.returncode:
        raise RuntimeError(f"cannot preserve holder ref {holder}: {created.stderr.strip()}")
    rebound = _wt_git(
        holder,
        [
            "symbolic-ref",
            "-m",
            "provision: preserve dirty holder in place",
            "HEAD",
            f"refs/heads/{preserved}",
        ],
    )
    if rebound.returncode:
        raise RuntimeError(f"cannot preserve holder in place {holder}: {rebound.stderr.strip()}")
    after_head = _wt_git(holder, ["rev-parse", "HEAD"])
    after_status = _wt_git(
        holder, ["--no-optional-locks", "status", "--porcelain", "--untracked-files=all"]
    )
    if (
        after_head.returncode
        or after_status.returncode
        or after_head.stdout != head.stdout
        or after_status.stdout != status.stdout
    ):
        raise RuntimeError(
            f"preserved holder state changed {holder}; inspect without reset or removal"
        )
    event.update(
        cause="dirty-holder-preserved",
        preserved_worktree=str(holder),
        preserved_branch=preserved,
        preserved_head=head.stdout.strip(),
        original_branch=branch,
    )
    print(f"provision: preserved dirty holder {holder} in place on {preserved}")


# A process left in a holder by a parent that died ends nowhere: 2026-11-11, `unzip -p artifact.zip .coverage`
# sat in stranske__Workflows__4635__opener for 11 h at 0.00 s CPU with launchd as its parent, and every closer
# reclaim of that worktree refused "live pid" (36 of 60 rounds). A holder process is a STALE ORPHAN only when
# all of these hold: its cwd is inside the holder, its parent is pid 1, it has lived at least
# ORPHAN_MIN_AGE_SECONDS, and it has used at most ORPHAN_MAX_CPU_SECONDS of CPU. A detached agent also has
# parent 1, but a working one uses CPU; one that used none in two hours is hung either way.
ORPHAN_MIN_AGE_SECONDS = int(os.environ.get("ORCH_ORPHAN_HOLDER_MIN_AGE", "7200"))
ORPHAN_MAX_CPU_SECONDS = float(os.environ.get("ORCH_ORPHAN_HOLDER_MAX_CPU", "5"))


def _ps_seconds(text: str) -> float:
    """`ps` etime/time ([[dd-]hh:]mm:ss[.ff]) as seconds."""
    days, _, rest = text.strip().rpartition("-")
    total = 0.0
    for part in rest.split(":"):
        total = total * 60 + float(part)
    return total + (int(days) * 86400 if days else 0)


def _holder_process(pid: str, holder: Path) -> dict | None:
    """ppid/age/cpu of a pid whose cwd is inside `holder`, or None when it cannot be shown to be."""
    shown = _run(["ps", "-o", "ppid=,etime=,time=,comm=", "-p", pid], check=False)
    fields = shown.stdout.split(None, 3)
    if shown.returncode or len(fields) < 3:
        return None
    cwd = _run(["lsof", "-a", "-p", pid, "-d", "cwd", "-Fn"], check=False)
    root = Path(os.path.realpath(holder))
    paths = [
        Path(os.path.realpath(line[1:])) for line in cwd.stdout.splitlines() if line.startswith("n")
    ]
    if not any(path == root or root in path.parents for path in paths):
        return None
    try:
        return {
            "pid": pid,
            "ppid": fields[0],
            "age_s": _ps_seconds(fields[1]),
            "cpu_s": _ps_seconds(fields[2]),
            "comm": fields[3].strip() if len(fields) > 3 else "",
        }
    except ValueError:
        return None


def _stale_orphans(pids: set[str], holder: Path) -> dict[str, dict]:
    found = {}
    for pid in pids:
        proc = _holder_process(pid, holder)
        if (
            proc
            and proc["ppid"] == "1"
            and proc["age_s"] >= ORPHAN_MIN_AGE_SECONDS
            and proc["cpu_s"] <= ORPHAN_MAX_CPU_SECONDS
        ):
            found[pid] = proc
    return found


def _end_stale_orphans(orphans: dict[str, dict]) -> list[dict]:
    """SIGTERM, then SIGKILL after 5 s; returns what was ended, for the provision event."""
    import signal

    for pid in orphans:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.time() + 5
    while time.time() < deadline and any(_pid_alive(pid) for pid in orphans):
        time.sleep(0.2)
    for pid in orphans:
        if _pid_alive(pid):
            try:
                os.kill(int(pid), signal.SIGKILL)
            except ProcessLookupError:
                pass
    return list(orphans.values())


def _pid_alive(pid: str) -> bool:
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _reclaim_branch_holder(canon: Path, branch: str, wt: Path, event: dict) -> None:
    """Remove only a clean, idle holder of this branch, never the requested checkout."""
    _run(["git", "-C", str(canon), "worktree", "prune", "--expire", "now"])
    listed = _run(["git", "-C", str(canon), "worktree", "list", "--porcelain"])
    for record in listed.stdout.strip().split("\n\n"):
        fields = {}
        for line in record.split("\n"):
            parts = line.split(None, 1)
            if len(parts) == 2:
                fields[parts[0]] = parts[1]
        if fields.get("branch") != f"refs/heads/{branch}":
            continue
        holder = Path(fields["worktree"])
        if holder.resolve() == wt.resolve():
            continue
        event.update(cause="branch-held", holder_path=str(holder))
        status = _wt_git(
            holder, ["--no-optional-locks", "status", "--porcelain", "--untracked-files=all"]
        )
        if status.returncode != 0:
            raise RuntimeError(f"cannot inspect holder {holder}: {status.stderr.strip()}")
        if status.stdout.strip():
            if (
                event.get("lane") == "closer"
                and os.environ.get("ORCH_PRESERVE_IDLE_DIRTY_HOLDER") == "1"
            ):
                _preserve_dirty_holder(holder, branch, event)
                continue
            raise RuntimeError(
                f"refusing to reclaim dirty worktree {holder}: {status.stdout.strip()}"
            )
        try:
            live = _live_holder_pids(holder)
        except ProbeBlindError:
            event.update(outcome="failed", cause="probe-blind")
            raise
        stale = _stale_orphans(live, holder) if live else {}
        if live and set(stale) == live:
            event["stale_orphans_ended"] = _end_stale_orphans(stale)
            print(f"provision: ended {len(stale)} stale orphan(s) in {holder}: {sorted(stale)}")
            live = _live_holder_pids(holder)
        if live:
            raise RuntimeError(
                f"refusing to reclaim worktree {holder}: live pid {', '.join(sorted(live))} "
                f"(stale orphans {len(set(stale) & live)} of {len(live)})"
            )
        _run(["git", "-C", str(canon), "worktree", "remove", "--force", str(holder)])
        _run(["git", "-C", str(canon), "worktree", "prune"])
        event["outcome"] = "reclaimed"
        print(f"provision: reclaimed stale worktree {holder} holding {branch}")


def _add_opener_worktree(canon: Path, wt: Path, branch: str, base: str) -> None:
    """Retry an existing branch once after pruning dead registrations; never reset its commits."""
    git = ["git", "-C", str(canon)]
    try:
        _run([*git, "worktree", "add", "-b", branch, str(wt), f"origin/{base}"])
    except subprocess.CalledProcessError as exc:
        detail = exc.stderr or ""
        branch_exists = f"a branch named '{branch}' already exists" in detail
        if not branch_exists:
            raise
        print(
            f"provision: {branch} already exists; pruning stale worktree registrations "
            "and retrying once without resetting the branch",
            file=sys.stderr,
        )
        _run([*git, "worktree", "prune", "--expire", "now"])
        # Git still refuses a branch checked out in a live/locked worktree. No -B or --force.
        _run([*git, "worktree", "add", str(wt), branch])


def _provision(target: str, lane: str, event: dict, branch: str | None = None) -> Path:
    """Ensure a local-disk worktree for the target; return its path (idempotent)."""
    repo, num = parse_target(target)
    canon = ensure_canonical(repo)
    wt = worktree_path(target, lane)
    if (wt / ".git").exists() and branch is not None and lane != "closer":
        current = _wt_git(wt, ["branch", "--show-current"])
        name = current.stdout.strip()
        if current.returncode or not (name == branch or name.startswith(f"{branch}-")):
            # A retry on another agent finds the previous agent's worktree (gemini/issue-N when the router now
            # picks claude/issue-N). Reusing it would put the new agent's work on the old agent's branch, so it is
            # never reused; until 2026-11-30 it was refused with "inspect or remove" and nothing ever removed it
            # (359 refusals across 4 issues, trip-planner#2082 alone 250). It now drains through the same
            # set-aside as any other stale worktree: its work is kept on a preserved/ branch, a live process
            # still refuses (blocking 1, drainable 1), and the dispatch provisions fresh below.
            # Provenance lives in its own fields: `cause` is the final branch-selection result below
            # (new-worktree, branch-exists, branch-resume, branch-reset) and overwrites anything put there.
            event.update(set_aside_cause="branch-mismatch", previous_branch=name or None)
            _set_aside_worktree(canon, wt, target, lane, event)
    if (wt / ".git").exists():
        if os.environ.get("ORCH_ALLOW_STALE_WORKTREE_REUSE") == "1":
            event.update(outcome="reused", cause="existing-worktree")
            return wt
        reuse_error = _existing_worktree_reuse_error(wt)
        if reuse_error and _fast_forward_if_only_behind(wt):
            reuse_error = None
            event.update(cause="fast-forwarded")
        if not reuse_error:
            if event.get("cause") != "fast-forwarded":
                event["cause"] = "existing-worktree"
            event.update(outcome="reused")
            return wt  # already provisioned and clean (fast-forwarded if it was only behind)
        # unpushed or uncommitted work from an earlier agent: keep it on a branch, then provision fresh
        event.update(cause="set-aside", reuse_error=reuse_error[:300])
        _set_aside_worktree(canon, wt, target, lane, event)
    WORKTREES_DIR.mkdir(parents=True, exist_ok=True)

    if lane == "closer" and num is not None:
        head = _pr_head_branch(repo, num)
        _run(["git", "-C", str(canon), "fetch", "origin", head], check=False)
        _reclaim_branch_holder(canon, head, wt, event)
        # worktree tracking origin/<head> so the agent's push updates the PR
        _run(
            [
                "git",
                "-C",
                str(canon),
                "worktree",
                "add",
                "--checkout",
                "-B",
                head,
                str(wt),
                f"origin/{head}",
            ]
        )
    else:  # opener (issue) or repo-level: new branch off the base
        base = base_branch(repo)
        branch = branch or (
            f"orchestrator/issue-{num}" if num is not None else f"orchestrator/{lane}"
        )
        _run(["git", "-C", str(canon), "fetch", "origin", base], check=False)
        _reclaim_branch_holder(canon, branch, wt, event)
        exists = _run(
            ["git", "-C", str(canon), "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
            check=False,
        )
        if exists.returncode not in (0, 1):
            exists.check_returncode()
        if exists.returncode == 0:
            if event["outcome"] != "reclaimed":
                event.update(outcome="reused", cause="branch-exists")
            ancestor = _run(
                ["git", "-C", str(canon), "merge-base", "--is-ancestor", f"origin/{base}", branch],
                check=False,
            )
            if ancestor.returncode == 0:
                _run(["git", "-C", str(canon), "worktree", "add", str(wt), branch])
            else:
                if ancestor.returncode != 1:
                    ancestor.check_returncode()
                unique = _run(
                    ["git", "-C", str(canon), "rev-list", branch, "--not", "--remotes"]
                ).stdout.strip()
                if unique:
                    # Resume this issue's own committed work without moving its
                    # ref. A new checkout is atomic: Git still refuses if a
                    # holder appeared, and dirty/live holders were checked above.
                    # Custom branch ownership remains ambiguous and fail-closed.
                    owned = num is not None and branch in {
                        f"orch/issue-{num}",
                        f"orchestrator/issue-{num}",
                    }
                    if not owned:
                        raise RuntimeError(
                            f"refusing to reset existing branch {branch}: commits absent from every "
                            f"remote ref: {unique}"
                        )
                    _run(["git", "-C", str(canon), "worktree", "add", str(wt), branch])
                    event.update(
                        outcome="reused",
                        cause="branch-resume",
                        unpublished_commits=unique.splitlines(),
                    )
                    return wt
                _run(
                    [
                        "git",
                        "-C",
                        str(canon),
                        "worktree",
                        "add",
                        "-B",
                        branch,
                        str(wt),
                        f"origin/{base}",
                    ]
                )
                event.update(outcome="reclaimed", cause="branch-reset")
        else:
            _add_opener_worktree(canon, wt, branch, base)
    return wt


def provision(target: str, lane: str, branch: str | None = None) -> Path:
    """Provision a checkout and record exactly one result, including caller-visible failures."""
    event = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "target": target,
        "lane": lane,
        "outcome": "ok",
        "cause": "provision-error",
        "holder_path": None,
    }
    try:
        wt = (
            _provision(target, lane, event, branch=branch)
            if branch is not None
            else _provision(target, lane, event)
        )
        if event["outcome"] == "ok" and event["cause"] == "provision-error":
            event["cause"] = "new-worktree"
        return wt
    except BaseException as exc:
        event["outcome"] = "failed"
        event["error"] = str(exc)[:1000]
        if branch is not None:
            event["requested_branch"] = branch
        if not isinstance(exc, Exception):
            event["cause"] = "interrupted"
        raise
    finally:
        try:
            PROVISION_EVENTS_PATH.parent.mkdir(parents=True, exist_ok=True)
            with PROVISION_EVENTS_PATH.open("a", encoding="utf-8") as ledger:
                ledger.write(json.dumps(event) + "\n")
        except OSError as exc:
            # A full disk must not hide the actual provisioning error from dispatcher.py.
            print(
                f"provision: cannot append event to {PROVISION_EVENTS_PATH}: {exc}", file=sys.stderr
            )


def report(days: int) -> None:
    """Count the measured window; an absent instrument is never a measured zero."""
    summary = f"provision: failed(branch-held|branch-exists) = {{}} over {days}d"
    if not PROVISION_EVENTS_PATH.exists():
        print("unmeasured: no ledger")
        print("provision: malformed_lines=0")
        print(summary.format("unmeasured: no ledger"))
        return
    since = datetime.now(timezone.utc) - timedelta(days=days)
    counts: dict[tuple[str, str], int] = {}
    malformed_lines = 0
    with PROVISION_EVENTS_PATH.open(encoding="utf-8") as ledger:
        for line in ledger:
            try:
                event = json.loads(line)
                ts = datetime.fromisoformat(event["ts"])
                key = (event["outcome"], event["cause"])
                if ts.tzinfo is None or not all(isinstance(value, str) for value in key):
                    raise ValueError("invalid event fields")
            except (ValueError, TypeError, KeyError):
                malformed_lines += 1
                continue
            if since <= ts <= datetime.now(timezone.utc):
                counts[key] = counts.get(key, 0) + 1
    print(f"provision: malformed_lines={malformed_lines}")
    for outcome in ("ok", "reused", "reclaimed", "failed"):
        print(f"provision: {outcome} = {sum(n for (o, _), n in counts.items() if o == outcome)}")
    for (outcome, cause), count in sorted(counts.items()):
        print(f"provision: {outcome}({cause}) = {count}")
    print(
        summary.format(
            sum(counts.get(("failed", cause), 0) for cause in ("branch-held", "branch-exists"))
        )
    )


# ---------------------------------------------------------------------------
def _selftest() -> None:
    assert parse_target("stranske/Repo#123") == ("stranske/Repo", 123)
    assert parse_target("stranske/Repo") == ("stranske/Repo", None)
    assert parse_target("o/r#abc") == ("o/r", None)  # non-numeric => None
    assert repo_slug("stranske/Trend_Model_Project") == "stranske__Trend_Model_Project"
    assert (
        worktree_name("stranske/Counter_Risk#42", "closer") == "stranske__Counter_Risk__42__closer"
    )
    assert worktree_name("stranske/Workflows#7", "opener") == "stranske__Workflows__7__opener"
    assert worktree_path("o/r#1", "closer").name == "o__r__1__closer"
    assert canonical_path("stranske/Counter_Risk").name == "stranske__Counter_Risk"
    assert _existing_worktree_reuse_error(Path("/definitely/not/a/worktree")) is not None
    # Trend follows its live default. Prove the fallback is consulted instead of pinning the current
    # name into BASE_BRANCH_OVERRIDES, where a future default-branch rename could strand dispatch.
    trend_repo = "stranske/Trend_Model_Project"
    assert trend_repo not in BASE_BRANCH_OVERRIDES
    with mock.patch.object(sys.modules[__name__], "default_branch", return_value="main") as queried:
        assert base_branch(trend_repo) == "main"
        queried.assert_called_once_with(trend_repo)
    print(
        "provision.py selftest: OK (target parse, slug, worktree naming/paths, "
        "Trend live-default fallback) — live clone/worktree covered by --smoke"
    )


def _smoke(target: str, lane: str) -> None:
    """Provision one target live, prove the worktree is a real git dir on normal fs, clean up."""
    repo, num = parse_target(target)
    print(f"smoke: provisioning {target} ({lane})")
    wt = provision(target, lane)
    assert (wt / ".git").exists(), f"worktree not created: {wt}"
    # prove it's a usable, writable, normal-fs checkout (git status works; not on Dropbox)
    st = _run(["git", "-C", str(wt), "status", "--porcelain"], check=False)
    assert st.returncode == 0, f"git status failed in worktree: {st.stderr}"
    assert "CloudStorage/Dropbox" not in str(
        wt.resolve()
    ), "worktree must be on local disk, not Dropbox"
    branch = _run(
        ["git", "-C", str(wt), "rev-parse", "--abbrev-ref", "HEAD"], check=False
    ).stdout.strip()
    print(f"  OK worktree={wt}")
    print(
        f"  branch={branch}  (normal-fs: worktree add succeeded — no Dropbox 'Operation not permitted')"
    )
    # cleanup so the smoke leaves no junk branch/worktree
    canon = canonical_path(repo)
    _run(["git", "-C", str(canon), "worktree", "remove", "--force", str(wt)], check=False)
    if lane != "closer" and num is not None:
        _run(["git", "-C", str(canon), "branch", "-D", f"orchestrator/issue-{num}"], check=False)
    print("  cleaned up (worktree removed, opener branch deleted)")


def main(argv: list[str]) -> int:
    if argv and argv[0] == "--report":
        parser = argparse.ArgumentParser()
        parser.add_argument("--report", action="store_true")
        parser.add_argument("--days", type=int, default=7)
        args = parser.parse_args(argv)
        if args.days <= 0:
            parser.error("--days must be positive")
        report(args.days)
        return 0
    if "--selftest" in argv:
        _selftest()
        return 0
    if argv and argv[0] == "--smoke":
        _smoke(argv[1], argv[2] if len(argv) > 2 else "opener")
        return 0
    if argv and argv[0] == "provision":
        print(provision(argv[1], argv[2] if len(argv) > 2 else "opener"))
        return 0
    print(
        "usage: provision.py --selftest | --report --days N | --smoke <owner/repo#N> <opener|closer> | provision <target> <lane>",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
