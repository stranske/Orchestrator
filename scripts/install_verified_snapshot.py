#!/usr/bin/env python3
"""Install only the deployment-owned bytes from a verified flat-mirror snapshot.

The ordinary copy script builds the snapshot.  This installer deliberately does not read the
mutable source checkout or fetch the Workflows registry again: the bytes it installs are the bytes
that ``verify_before_sync.sh`` hashed and verified.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
try:
    from source_snapshot_digest import snapshot_digest as _shared_snapshot_digest
except ModuleNotFoundError:  # legacy verified snapshots predate the pure helper
    _shared_snapshot_digest = None


# These trees and root-level *.py/*.sh files are deployment-owned in full. Merged
# trees own only their manifest leaves; named files own no siblings or parent trees.
REPLACED_TREES = ("tests", "scripts", ".github")
MERGED_TREES = ("docs",)
OWNED_FILES = (
    ".docs-shipped.txt",
    ".gitignore",
    ".verify-floor.json",
    ".coveragerc",
    "pyproject.toml",
    "ruff.toml",
    "CLAUDE.md",
    # The copy contract (scripts/build_exec_mirror.sh) ships these two for the terminal
    # merge-contract test, and an unowned file is never installed, so the live mirror kept stale
    # copies. tests/test_build_exec_mirror.py fails any shipped file this tuple does not own.
    "AGENTS.md",
    "ORCHESTRATOR.md",
    "FEEDBACK_LOOP.md",  # read by tests/test_docs_retired_capabilities.py
    "IMPROVEMENT_BACKLOG.md",
    "orchestrator-loop.svg",  # read by tests/test_orchestrator_loop_svg.js
    "ARCHITECTURE.md",  # read by tests/test_required_reading_is_current.py
    "PLANNING.md",  # read by tests/test_required_reading_is_current.py
    "README.md",  # read by tests/test_required_reading_is_current.py and test_documented_capability_commands.py
    "repo_review_registry.json",
    # Optional source snapshots remain sealed; live registries default outside this tree.
    "experiments/hypotheses.json",
    "experiments/features.json",
    "experiments/repo_knowledge.json",
    "data/feedback-snapshot.json",
    "config/coverage-baseline.json",
    "config/test-shards.json",
    "config/model_epochs.json",
    "closer_role_selection.json",
    "tools/make_test_shards.py",
)
GENERATED_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", "htmlcov"}


def _walk_error(error: OSError) -> None:
    raise error


def _add_digest_field(digest: hashlib._Hash, value: bytes) -> None:
    digest.update(struct.pack(">Q", len(value)))
    digest.update(value)


def _tree_entries(root: Path, relative: str) -> list[Path]:
    base = root / relative
    if not base.is_dir() or base.is_symlink():
        return []
    entries: list[Path] = [Path(relative)]
    for directory, dirnames, filenames in os.walk(base, followlinks=False, onerror=_walk_error):
        here = Path(directory)
        dirnames[:] = sorted(name for name in dirnames if name not in GENERATED_DIRS)
        for name in dirnames:
            entries.append((here / name).relative_to(root))
        for name in sorted(filenames):
            if name.startswith(".coverage") or name.endswith((".pyc", ".pyo")):
                continue
            entries.append((here / name).relative_to(root))
    return entries


def owned_entries(snapshot: Path) -> list[Path]:
    """Return the exact source-owned paths the legacy copier deploys, in stable order."""

    entries: set[Path] = set()
    for pattern in ("*.py", "*.sh"):
        entries.update(path.relative_to(snapshot) for path in snapshot.glob(pattern))
    for tree in REPLACED_TREES:
        entries.update(_tree_entries(snapshot, tree))
    for tree in MERGED_TREES:
        for relative in _shipped_docs(snapshot / f".{tree}-shipped.txt"):
            entries.add(relative)
            parent = relative.parent
            while parent != Path("."):
                entries.add(parent)
                parent = parent.parent
    for owned_file in OWNED_FILES:
        path = snapshot / owned_file
        if path.exists() or path.is_symlink():
            entries.add(Path(owned_file))
    return sorted(entries, key=lambda path: (len(path.parts), os.fsencode(str(path))))


def snapshot_digest(snapshot: Path) -> str:
    """Hash path, kind, permissions, symlink target, and bytes for every deployed entry."""

    if _shared_snapshot_digest is not None:
        return _shared_snapshot_digest(snapshot, installer_name=Path(__file__).name)
    snapshot = snapshot.resolve()
    _validate_snapshot(snapshot)
    digest = hashlib.sha256()
    for relative in owned_entries(snapshot):
        path = snapshot / relative
        metadata = path.lstat()
        _add_digest_field(digest, os.fsencode(relative))
        _add_digest_field(digest, oct(stat.S_IMODE(metadata.st_mode)).encode())
        if path.is_symlink():
            _add_digest_field(digest, b"symlink")
            _add_digest_field(digest, os.fsencode(os.readlink(path)))
        elif path.is_dir():
            _add_digest_field(digest, b"directory")
        elif path.is_file():
            _add_digest_field(digest, b"file")
            _add_digest_field(digest, path.read_bytes())
        else:
            raise ValueError(f"unsupported snapshot entry: {relative}")
    return digest.hexdigest()


def _validate_snapshot(snapshot: Path) -> None:
    snapshot = snapshot.resolve()
    if not snapshot.is_dir():
        raise ValueError(f"snapshot is not a directory: {snapshot}")
    if not (snapshot / "orchestrate.sh").is_file():
        raise ValueError(f"snapshot has no orchestrate.sh: {snapshot}")
    if not list(snapshot.glob("*.py")):
        raise ValueError(f"snapshot has no flat Python modules: {snapshot}")
    installer = snapshot / "scripts" / Path(__file__).name
    if not installer.is_file():
        raise ValueError(f"snapshot has no verified installer: {installer}")
    # A structural symlink would make enumeration omit a tree or copy bytes outside the
    # payload. Leaf symlinks are retained as links, including their exact target metadata.
    for tree in (*REPLACED_TREES, *MERGED_TREES):
        path = snapshot / tree
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f"snapshot tree is not a real directory: {tree}")
    for relative in owned_entries(snapshot):
        path = snapshot / relative
        for parent in relative.parents:
            if (snapshot / parent).is_symlink():
                raise ValueError(f"snapshot entry has a symlink parent: {relative}")
        mode = path.lstat().st_mode
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            raise ValueError(f"unsupported snapshot entry: {relative}")
        if stat.S_ISLNK(mode):
            target = Path(os.readlink(path))
            if target.is_absolute() or not path.resolve().is_relative_to(snapshot):
                raise ValueError(f"snapshot symlink is not payload-relative: {relative}")
        if str(relative) in OWNED_FILES and stat.S_ISDIR(mode):
            raise ValueError(f"snapshot owned file is a directory: {relative}")
        if len(relative.parts) == 1 and relative.suffix in (".py", ".sh"):
            if stat.S_ISDIR(mode):
                raise ValueError(f"snapshot module or script is a directory: {relative}")


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)


def _remove_owned_file(path: Path) -> None:
    """Remove a deployment leaf without recursively deleting runtime-owned children."""

    # unlink refuses a directory, including one created after the ownership preflight.
    # A symlink is removed as a leaf without following its runtime-owned target.
    if path.is_dir() and not path.is_symlink():
        raise IsADirectoryError(f"refusing to remove runtime directory: {path}")
    path.unlink(missing_ok=True)


def _validate_mirror_ownership(
    payload: Path, mirror: Path, entries: list[Path], prior_docs: list[Path]
) -> None:
    """Fail before publication if a deployment leaf would consume a runtime directory."""

    leaves = set(prior_docs) | {Path(name) for name in OWNED_FILES}
    leaves.update(
        path.relative_to(mirror) for pattern in ("*.py", "*.sh") for path in mirror.glob(pattern)
    )
    directories: set[Path] = set()
    for relative in entries:
        if relative.parts[0] in REPLACED_TREES:
            continue
        source = payload / relative
        if source.is_dir() and not source.is_symlink():
            directories.add(relative)
        else:
            leaves.add(relative)
    for relative in leaves:
        directories.update(parent for parent in relative.parents if parent != Path("."))
    # Do not follow mirror-local symlinks into runtime storage when installing or
    # removing owned files. Check shallow parents before inspecting any child.
    for relative in sorted(directories, key=lambda path: (len(path.parts), str(path))):
        path = mirror / relative
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f"deployment parent is not a real directory: {relative}")
    for relative in leaves:
        path = mirror / relative
        if path.is_dir() and not path.is_symlink():
            raise ValueError(f"deployment file would remove a runtime directory: {relative}")


def _copy_entry(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.is_symlink():
        _remove_owned_file(destination)
        destination.symlink_to(os.readlink(source))
        shutil.copystat(source, destination, follow_symlinks=False)
    elif source.is_dir():
        destination.mkdir(parents=True, exist_ok=True)
    else:
        _remove_owned_file(destination)
        shutil.copy2(source, destination, follow_symlinks=False)


def _copy_payload(source: Path, destination: Path, entries: list[Path]) -> None:
    for relative in entries:
        _copy_entry(source / relative, destination / relative)
    # Apply directory permissions last, so a read-only shipped directory can still be built.
    for relative in reversed(entries):
        path = source / relative
        if path.is_dir() and not path.is_symlink():
            shutil.copystat(path, destination / relative, follow_symlinks=False)


def _shipped_docs(manifest: Path) -> list[Path]:
    """Read the copier's prior docs manifest without permitting path traversal."""

    if manifest.is_symlink():
        raise ValueError(f"shipped-doc manifest must not be a symlink: {manifest}")
    if not manifest.exists():
        return []
    if not manifest.is_file():
        raise ValueError(f"shipped-doc manifest is not a file: {manifest}")
    paths: list[Path] = []
    for line in manifest.read_text(encoding="utf-8").splitlines():
        relative = Path(line)
        if (
            not line.startswith("docs/")
            or relative.is_absolute()
            or ".." in relative.parts
            or str(relative) != line
            or relative in paths
        ):
            raise ValueError(f"unsafe shipped-doc path in {manifest}: {line!r}")
        paths.append(relative)
    return paths


def _validate_payload(payload: Path) -> None:
    """Validate the complete copy, before any deployment-owned live entry is removed."""

    _validate_snapshot(payload)
    registry = payload / "repo_review_registry.json"
    if registry.is_file():
        json.loads(registry.read_text(encoding="utf-8"))
    snapshot_docs = _shipped_docs(payload / ".docs-shipped.txt")
    if set(snapshot_docs) != {
        path.relative_to(payload)
        for path in (payload / "docs").rglob("*")
        if path.is_file() or path.is_symlink()
    }:
        raise ValueError("snapshot docs do not match .docs-shipped.txt")


def _deployment_owned_relative(relative: Path, entries: set[Path]) -> bool:
    # Bytecode is derived executable state, never shared runtime storage. A cache
    # from the old tree may still pass Python's timestamp/size validation for a
    # changed module, or resurrect a removed module through a root-level .pyc.
    # Retain it with the old reader's tree, but let each new generation build its own.
    if "__pycache__" in relative.parts or relative.suffix in (".pyc", ".pyo"):
        return True
    if relative in entries:
        return True
    if relative.parts and relative.parts[0] in REPLACED_TREES:
        return True
    if len(relative.parts) == 1 and relative.suffix in (".py", ".sh"):
        return True
    if str(relative) in OWNED_FILES:
        return True
    return False


def _merge_runtime_content(
    live: Path,
    staging: Path,
    entries: set[Path],
    prior_docs: list[Path],
    retained: Path,
) -> None:
    """Bring mirror-local runtime output into a staged generation without touching deployment leaves."""

    if not live.exists():
        return
    retired_shipped_docs = set(prior_docs) - set(_shipped_docs(staging / ".docs-shipped.txt"))
    shared_directories: list[Path] = []
    protected = (
        entries
        | set(prior_docs)
        | {Path(name) for name in OWNED_FILES}
        | {Path(name) for name in MERGED_TREES}
    )
    for path in sorted(
        live.rglob("*"), key=lambda candidate: (len(candidate.parts), str(candidate))
    ):
        relative = path.relative_to(live)
        if any(parent == relative or parent in relative.parents for parent in shared_directories):
            continue
        if path.is_dir() and not path.is_symlink():
            if not _deployment_owned_relative(relative, entries) and not any(
                relative == owned or relative in owned.parents for owned in protected
            ):
                destination = staging / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.symlink_to(retained / relative, target_is_directory=True)
                shared_directories.append(relative)
            continue
        if not path.is_file() and not path.is_symlink():
            continue
        relative = path.relative_to(live)
        if _deployment_owned_relative(relative, entries):
            continue
        if relative in retired_shipped_docs:
            continue
        destination = staging / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            if destination.exists():
                destination.unlink()
            destination.symlink_to(os.readlink(path))
            shutil.copystat(path, destination, follow_symlinks=False)
        else:
            # Follow the retained directory entry, not just its current inode:
            # writers may atomically replace a runtime marker via an open parent
            # directory descriptor after transfer or even after publication.
            # The old directory lands at retained in the same atomic exchange.
            destination.symlink_to(retained / relative)


def _under_runtime_symlink(staging: Path, relative: Path) -> bool:
    current = staging
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _merge_residual_runtime_content(
    live: Path,
    staging: Path,
    entries: set[Path],
    prior_docs: list[Path],
    retained: Path,
) -> None:
    """Merge runtime leaves that appeared on live after the primary merge pass."""

    if not live.exists():
        return
    retired_shipped_docs = set(prior_docs) - set(_shipped_docs(staging / ".docs-shipped.txt"))
    for path in sorted(
        live.rglob("*"), key=lambda candidate: (len(candidate.parts), str(candidate))
    ):
        relative = path.relative_to(live)
        if path.is_dir() and not path.is_symlink():
            continue
        if not path.is_file() and not path.is_symlink():
            continue
        if _deployment_owned_relative(relative, entries):
            continue
        if relative in retired_shipped_docs:
            continue
        if _under_runtime_symlink(staging, relative):
            continue
        destination = staging / relative
        if destination.exists() or destination.is_symlink():
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        if path.is_symlink():
            destination.symlink_to(os.readlink(path))
            shutil.copystat(path, destination, follow_symlinks=False)
        else:
            destination.symlink_to(retained / relative)


def _exchange_directories(left: Path, right: Path) -> None:
    """Exchange two existing directory entries (including symlinks) atomically.

    A two-rename fallback exposes a missing live path. Unsupported platforms or
    filesystems therefore fail before changing the live generation.
    """

    library = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        exchange = getattr(library, "renamex_np", None)
        if exchange is None:
            raise OSError(errno.ENOTSUP, "atomic directory exchange is unavailable")
        exchange.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        exchange.restype = ctypes.c_int
        result = exchange(os.fsencode(left), os.fsencode(right), 0x00000002)  # RENAME_SWAP
    elif sys.platform.startswith("linux"):
        exchange = getattr(library, "renameat2", None)
        if exchange is None:
            raise OSError(errno.ENOTSUP, "atomic directory exchange is unavailable")
        exchange.argtypes = [
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        ]
        exchange.restype = ctypes.c_int
        result = exchange(-100, os.fsencode(left), -100, os.fsencode(right), 2)
        # AT_FDCWD=-100; RENAME_EXCHANGE=2.
    else:
        raise OSError(errno.ENOTSUP, "atomic directory exchange is unavailable")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(left))


def _publish_generation(
    payload: Path,
    mirror: Path,
    entries: list[Path],
    expected_digest: str,
    prior_docs: list[Path],
) -> str | None:
    """Publish a link to a complete, permanently named executable generation.

    Only initial migration exchanges a real directory. Later publications replace
    the live symlink, never the directory a pinned reader is using. All previously
    published directories remain available for readers and runtime backing links.
    Returns the superseded retained tree name, if any.
    """

    entries_set = set(entries)
    _validate_mirror_ownership(payload, mirror, entries, prior_docs)
    mirror.parent.mkdir(parents=True, exist_ok=True)

    staging = mirror.parent / f"{mirror.name}.next-{expected_digest[:12]}"
    generation = mirror.parent / f"{mirror.name}.generation-{uuid.uuid4().hex}"
    retired = mirror.parent / f"{mirror.name}.retired-{uuid.uuid4().hex}"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)

    # During migration the real directory will land at retired. Once migrated,
    # runtime links can point directly to the old, permanently named generation.
    backing = mirror.resolve() if mirror.is_symlink() else retired
    superseded: Path | None = None
    if mirror.is_symlink():
        incumbent_name = Path(os.readlink(mirror)).name
        if _generation_pattern(mirror).fullmatch(incumbent_name):
            candidate = mirror.parent / incumbent_name
            if candidate.is_dir() and not candidate.is_symlink():
                superseded = candidate
    elif mirror.exists():
        superseded = retired
    try:
        _copy_payload(payload, staging, entries)
        _merge_runtime_content(mirror, staging, entries_set, prior_docs, backing)
        _merge_residual_runtime_content(mirror, staging, entries_set, prior_docs, backing)
        installed_digest = snapshot_digest(staging)
        if installed_digest != expected_digest:
            raise RuntimeError(
                f"staged generation digest {installed_digest} != verified snapshot {expected_digest}"
            )
        staging.rename(generation)
        retired.symlink_to(generation.name, target_is_directory=True)
        if mirror.is_symlink() or not mirror.exists():
            # Keep the mirror's logical name intact: resolving it before locking
            # would overwrite an old generation and acquire the wrong lock.
            retired.replace(mirror)
        else:
            # A single exchange keeps the initial live path present and puts the
            # old runtime directory at its backing path in that same operation.
            _exchange_directories(mirror, retired)
        # Record supersession time on the superseded directory so subsequent
        # reclamation passes (including standalone --reclaim) preserve it for
        # post-install rollback and the reader unlock-to-exec grace window.
        if superseded is not None and superseded.is_dir() and not superseded.is_symlink():
            recorded_at = time.time()
            try:
                os.utime(superseded, None)
            except OSError:
                _record_supersession(mirror, superseded.name, recorded_at=recorded_at)
        return superseded.name if superseded is not None else None
    finally:
        if staging.exists():
            shutil.rmtree(staging)
        if retired.is_symlink():
            # This is only a private publication link, never the old real tree.
            retired.unlink()
        # Completed generations and retired real trees are retained even when an
        # exception arrives just after the publication syscall. Reclamation must
        # establish absence of both reader and runtime references; do not guess.


# Reclamation of retained generations.
#
# Every publication leaves the previous generation in place, because a reader may still run from
# it and later generations link runtime storage back into it. Nothing removed them: by 2026-12-24
# one machine held 503 generations (75 GB by du, real copies, about two new ones an hour) and the
# disk reached 2 GB free. Reclamation removes a generation only when every reference below is
# established absent. Anything that cannot be measured keeps everything and says so.
#
# A generation is KEPT when it is
#   live      the mirror symlink's target;
#   newest    one of the RECLAIM_KEEP_NEWEST most recently created (the sync's health check
#             rolls back to the previous generation after install);
#   grace     superseded less than RECLAIM_GRACE_SECONDS ago (a reader selects the live
#             generation under the shared lock and then execs it; the grace covers that gap);
#   process   named in a running process's argv or environment (ORCH_PUBLICATION_GENERATION),
#             or in an open file or working directory (lsof);
#   evidence  named in a small text file under the evidence directories (stored proofs cite
#             generation paths; deleting the tree would orphan them);
#   linked    reachable through symlinks from any kept generation, transitively (runtime-only
#             directories in newer generations point into the generation that first held them).
#
# A tree kept ONLY as `linked` is reduced to its data. Newer trees link to the runtime output it holds
# (experiment results that exist nowhere else), never to its code: `_merge_runtime_content` links no
# deployment-owned path. On 2026-12-30, 118 trees held 17.4 GB of code and shipped documents, which
# git has too, and 0.26 GB of data.
RECLAIM_KEEP_NEWEST = 3
RECLAIM_GRACE_SECONDS = 6 * 3600
EVIDENCE_DIRS_ENV = "ORCH_GENERATION_EVIDENCE_DIRS"
EVIDENCE_SUFFIXES = (".json", ".jsonl", ".md", ".txt", ".log")
EVIDENCE_MAX_BYTES = 2 * 1024 * 1024
# Folders of automatic audit units, below an evidence directory. They hold copies of agent logs, and a
# log that only printed a listing of the trees is no proof about any of them: one such folder named 91
# of 118 trees on 2026-12-30, and would have kept them for as long as it exists.
EVIDENCE_SKIPPED = ("research-program/unitdirs",)
KEEP_REASONS = ("live", "newest", "grace", "process", "evidence", "linked")


class ReclaimUnmeasurable(RuntimeError):
    """A reference source could not be read; reclaiming would be a guess."""


def _generation_pattern(mirror: Path) -> re.Pattern[str]:
    return re.compile(re.escape(mirror.name) + r"\.(?:generation|retired)-[0-9a-f]{32}")


def _retained_trees(mirror: Path) -> list[Path]:
    pattern = _generation_pattern(mirror)
    return sorted(
        entry
        for entry in mirror.parent.iterdir()
        if pattern.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink()
    )


def _created(path: Path) -> float:
    status = path.stat()
    return getattr(status, "st_birthtime", status.st_mtime)


def _last_active(path: Path) -> float:
    status = path.stat()
    return max(getattr(status, "st_birthtime", status.st_mtime), status.st_mtime)


def _superseded_record_path(mirror: Path) -> Path:
    return mirror.parent / f".{mirror.name}.superseded.json"


def _load_supersession_record(mirror: Path) -> dict[str, float]:
    path = _superseded_record_path(mirror)
    try:
        with path.open(encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise ReclaimUnmeasurable(f"cannot read supersession record {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ReclaimUnmeasurable(f"corrupt supersession record {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ReclaimUnmeasurable(f"corrupt supersession record {path}: expected object")
    record: dict[str, float] = {}
    for name, value in raw.items():
        if not isinstance(name, str):
            raise ReclaimUnmeasurable(f"corrupt supersession record {path}: bad generation name")
        try:
            record[name] = float(value)
        except (TypeError, ValueError) as exc:
            raise ReclaimUnmeasurable(
                f"corrupt supersession record {path}: bad timestamp for {name!r}"
            ) from exc
    return record


def _write_supersession_record(mirror: Path, record: dict[str, float]) -> None:
    path = _superseded_record_path(mirror)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(record, sort_keys=True).encode()
    temporary = path.with_name(f"{path.name}.tmp-{uuid.uuid4().hex}")
    try:
        temporary.write_bytes(payload)
        os.replace(temporary, path)
    except OSError as exc:
        with suppress(OSError):
            temporary.unlink()
        raise OSError(exc.errno, f"cannot write supersession record {path}: {exc}") from exc


def _record_supersession(mirror: Path, generation_name: str, *, recorded_at: float) -> None:
    valid = {tree.name for tree in _retained_trees(mirror)}
    valid.add(generation_name)
    try:
        record = _load_supersession_record(mirror)
    except ReclaimUnmeasurable:
        record = {}
    record[generation_name] = recorded_at
    cutoff = recorded_at - RECLAIM_GRACE_SECONDS
    record = {
        name: timestamp
        for name, timestamp in record.items()
        if name in valid and timestamp >= cutoff
    }
    _write_supersession_record(mirror, record)


def _unmeasurable_walk_error(context: str):
    def _on_error(error: OSError) -> None:
        location = error.filename or context
        raise ReclaimUnmeasurable(f"cannot scan {context} {location}: {error}") from error

    return _on_error


def _linked_names(tree: Path, pattern: re.Pattern[str]) -> set[str]:
    names: set[str] = set()
    for directory, subdirectories, files in os.walk(
        tree, followlinks=False, onerror=_unmeasurable_walk_error("generation directory")
    ):
        for name in (*subdirectories, *files):
            path = os.path.join(directory, name)
            try:
                mode = os.lstat(path).st_mode
            except OSError as exc:
                raise ReclaimUnmeasurable(f"cannot inspect generation entry {path}: {exc}") from exc
            if not stat.S_ISLNK(mode):
                continue
            try:
                target = os.readlink(path)
            except OSError as exc:
                raise ReclaimUnmeasurable(f"cannot read symlink {path}: {exc}") from exc
            names.update(pattern.findall(target))
            if not os.path.isabs(target):
                names.update(pattern.findall(os.path.normpath(os.path.join(directory, target))))
    return names


def _process_names(pattern: re.Pattern[str]) -> set[str]:
    """Names in running processes' argv, environment, open files and working directories."""
    names: set[str] = set()
    for command in (["ps", "-axwwE", "-o", "args="], ["lsof", "-n", "-w", "-Fn"]):
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, errors="replace", timeout=120
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ReclaimUnmeasurable(f"cannot list processes with {command[0]}: {exc}") from exc
        # lsof exits 1 when some process could not be inspected but still lists the rest.
        if not result.stdout.strip() or result.returncode not in (0, 1):
            raise ReclaimUnmeasurable(
                f"cannot list processes with {command[0]}: exit {result.returncode}, "
                f"{len(result.stdout)} bytes of output"
            )
        names.update(pattern.findall(result.stdout))
    return names


def _evidence_dirs(mirror: Path) -> list[Path]:
    configured = os.environ.get(EVIDENCE_DIRS_ENV)
    if configured is not None:
        return [Path(entry).expanduser() for entry in configured.split(os.pathsep) if entry]
    return [mirror.parent / "automations"]


def _evidence_names(directories: list[Path], pattern: re.Pattern[str]) -> set[str]:
    names: set[str] = set()
    for root in directories:
        try:
            root_stat = root.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            raise ReclaimUnmeasurable(f"cannot inspect evidence directory {root}: {exc}") from exc
        if not stat.S_ISDIR(root_stat.st_mode):
            continue
        skipped = {os.path.join(root, relative) for relative in EVIDENCE_SKIPPED}
        for directory, subdirectories, files in os.walk(
            root, followlinks=False, onerror=_unmeasurable_walk_error("evidence directory")
        ):
            subdirectories[:] = [
                name for name in subdirectories if os.path.join(directory, name) not in skipped
            ]
            for name in files:
                if not name.endswith(EVIDENCE_SUFFIXES):
                    continue
                path = os.path.join(directory, name)
                try:
                    if os.path.getsize(path) > EVIDENCE_MAX_BYTES:
                        continue
                    with open(path, encoding="utf-8", errors="ignore") as handle:
                        names.update(pattern.findall(handle.read()))
                except OSError:
                    # An unreadable small text file could cite a generation: do not guess.
                    raise ReclaimUnmeasurable(f"cannot read evidence file {path}") from None
    return names


def _tree_bytes(tree: Path) -> int:
    total = 0
    for directory, _subdirectories, files in os.walk(tree):
        for name in files:
            with suppress(OSError):
                total += os.lstat(os.path.join(directory, name)).st_blocks * 512
    return total


def _code_files(tree: Path) -> list[Path]:
    """The deployed code and documents of a tree: what git holds too, and no newer tree links to.

    Symlinks stay, and so does every file the deployment does not own. Without a readable list of
    shipped documents all documents stay: one damaged tree must not hold up the others.
    """
    docs: set[Path] = set()
    with suppress(OSError, ValueError):
        docs = set(_shipped_docs(tree / ".docs-shipped.txt"))
    found: list[Path] = []
    for directory, subdirectories, files in os.walk(
        tree, followlinks=False, onerror=_unmeasurable_walk_error("generation directory")
    ):
        if Path(directory) == tree:
            subdirectories[:] = [
                name
                for name in subdirectories
                if name in (*REPLACED_TREES, *MERGED_TREES, "__pycache__")
            ]
        for name in files:
            path = Path(directory, name)
            relative = path.relative_to(tree)
            if relative.parts[0] in MERGED_TREES:
                owned = relative in docs
            elif len(relative.parts) == 1:
                owned = relative.suffix in (".py", ".sh", ".pyc", ".pyo")
            else:
                owned = True
            if owned and not path.is_symlink():
                found.append(path)
    return found


def _reduce_to_data(tree: Path) -> int:
    """Remove a tree's code files; return the bytes. Its age must not change: age decides `newest`."""
    before = tree.stat()
    emptied: set[Path] = set()
    freed = 0
    try:
        for path in _code_files(tree):
            size = path.lstat().st_blocks * 512
            path.unlink()
            freed += size
            emptied.update(parent for parent in path.parents if tree in parent.parents)
        for directory in sorted(emptied, key=lambda path: len(path.parts), reverse=True):
            with suppress(OSError):  # not empty: it still holds data
                directory.rmdir()
    finally:
        os.utime(tree, ns=(before.st_atime_ns, before.st_mtime_ns))
    return freed


class ReclaimPlan(NamedTuple):
    kept: dict[str, str]
    reclaimable: list[Path]
    evidence: set[str]
    links: dict[str, set[str]]


def plan_reclamation(
    mirror: Path,
    *,
    now: float,
    process_names=None,
    evidence_dirs: list[Path] | None = None,
    evidence: set[str] | None = None,
    links: dict[str, set[str]] | None = None,
    superseded: str | None = None,
) -> ReclaimPlan:
    """Decide which retained trees no reference reaches. Read-only.

    ``evidence`` and ``links`` carry a previous pass's slow scans into the confirming pass: a
    published tree's symlinks do not change, and evidence files are written by hand-run proofs.
    ``superseded`` pins the generation the current publication just replaced so post-install
    rollback and the reader unlock-to-exec gap cannot lose it.
    """
    if not mirror.is_symlink():
        raise ReclaimUnmeasurable("the mirror is not a generation symlink")
    process_names = _process_names if process_names is None else process_names
    pattern = _generation_pattern(mirror)
    trees = _retained_trees(mirror)
    by_name = {tree.name: tree for tree in trees}
    links = {} if links is None else links
    kept: dict[str, str] = {}
    live = Path(os.readlink(mirror)).name
    if live in by_name:
        kept[live] = "live"
    activity = {tree.name: _last_active(tree) for tree in trees}
    for name, recorded_at in _load_supersession_record(mirror).items():
        if name in by_name:
            activity[name] = max(activity[name], recorded_at)
    ordered = sorted(trees, key=lambda tree: activity[tree.name])
    for tree in ordered[-RECLAIM_KEEP_NEWEST:]:
        kept.setdefault(tree.name, "newest")
    if superseded is not None and superseded in by_name:
        kept.setdefault(superseded, "grace")
    for older, newer in zip(ordered, ordered[1:]):
        if now - activity[newer.name] < RECLAIM_GRACE_SECONDS:
            kept.setdefault(older.name, "grace")
    for tree in ordered:
        if now - activity[tree.name] < RECLAIM_GRACE_SECONDS:
            kept.setdefault(tree.name, "grace")
    if all(name in kept for name in by_name):
        return ReclaimPlan(kept, [], set() if evidence is None else evidence, links)
    for name in process_names(pattern):
        if name in by_name:
            kept.setdefault(name, "process")
    if evidence is None:
        directories = _evidence_dirs(mirror) if evidence_dirs is None else evidence_dirs
        evidence = _evidence_names(directories, pattern)
    for name in evidence:
        if name in by_name:
            kept.setdefault(name, "evidence")
    pending = list(kept)
    while pending:
        name = pending.pop()
        if name not in links:
            links[name] = _linked_names(by_name[name], pattern)
        for target in links[name]:
            if target in by_name and target not in kept:
                kept[target] = "linked"
                pending.append(target)
    return ReclaimPlan(kept, [tree for tree in trees if tree.name not in kept], evidence, links)


@contextmanager
def _publication_lock(mirror: Path):
    with (mirror.parent / f".{mirror.name}.publish.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def reclaim_generations(
    mirror: Path,
    *,
    dry_run: bool = False,
    now=time.time,
    process_names=None,
    evidence_dirs: list[Path] | None = None,
    superseded: str | None = None,
) -> str:
    """Remove unreferenced generations; return the one status line.

    The caller must NOT hold the publication lock. The slow scans run without it; the lock is
    held only to confirm the plan against fresh live/newest/grace/process facts and to rename the
    doomed trees out of the generation namespace. Readers wait at most 30 s for that lock.
    """
    leftovers = sorted(mirror.parent.glob(f"{mirror.name}.reclaiming-*"))
    if not dry_run:
        for leftover in leftovers:
            shutil.rmtree(leftover, ignore_errors=True)
    first = plan_reclamation(
        mirror,
        now=now(),
        process_names=process_names,
        evidence_dirs=evidence_dirs,
        superseded=superseded,
    )
    doomed: list[Path] = []
    failed = unmoved = 0
    parent = mirror.parent
    linked = [name for name, reason in first.kept.items() if reason == "linked"]
    with_code = {name for name in linked if _code_files(parent / name)}
    if (first.reclaimable or with_code) and not dry_run:
        candidates = {tree.name for tree in first.reclaimable}
        with _publication_lock(mirror):
            confirmed = plan_reclamation(
                mirror,
                now=now(),
                process_names=process_names,
                evidence=first.evidence,
                links=first.links,
                superseded=superseded,
            )
            for tree in confirmed.reclaimable:
                if tree.name not in candidates:
                    continue
                destination = mirror.parent / f"{mirror.name}.reclaiming-{uuid.uuid4().hex}"
                try:
                    tree.rename(destination)
                except OSError as exc:
                    failed += 1
                    unmoved += 1
                    print(f"generations: could not remove {tree.name}: {exc}", file=sys.stderr)
                else:
                    doomed.append(destination)
        kept = confirmed.kept
        # A tree that got another reference since the first pass keeps its code.
        with_code = {name for name in with_code if kept.get(name) == "linked"}
    else:
        kept = first.kept
    counts = ", ".join(
        f"{reason} {sum(1 for value in kept.values() if value == reason)}"
        for reason in KEEP_REASONS
    )
    if dry_run:
        reclaimable_bytes = sum(_tree_bytes(tree) for tree in first.reclaimable)
        freed = 0
    else:
        # Outside the lock: a renamed tree carries no generation name, so no reader selects it,
        # and a removal interrupted here is finished by the next run (the leftovers sweep above).
        reclaimable_bytes = freed = 0
        for tree in doomed:
            size = _tree_bytes(tree)
            reclaimable_bytes += size
            shutil.rmtree(tree, ignore_errors=True)
            if tree.exists():
                failed += 1
                print(f"generations: removal of {tree.name} is incomplete", file=sys.stderr)
            else:
                freed += size
    reduced = code_bytes = 0
    for name in sorted(with_code):
        if dry_run:
            code_bytes += sum(path.lstat().st_blocks * 512 for path in _code_files(parent / name))
            continue
        try:
            code_bytes += _reduce_to_data(parent / name)
            reduced += 1
        except (OSError, ReclaimUnmeasurable) as exc:
            failed += 1
            print(f"generations: could not reduce {name} to its data: {exc}", file=sys.stderr)
    linked_note = (
        f"; of {len(linked)} linked trees {len(with_code)} still held code "
        f"({code_bytes / 1e9:.1f} GB), reduced to their data {reduced}"
        if linked
        else ""
    )
    reclaimed = len(doomed) - sum(1 for tree in doomed if tree.exists())
    reclaimable = len(first.reclaimable) if dry_run else len(doomed) + unmoved
    leftover_note = f", {len(leftovers)} interrupted removals retried" if leftovers else ""
    return (
        f"generations: kept {len(kept)} ({counts}), reclaimable {reclaimable} "
        f"({reclaimable_bytes / 1e9:.1f} GB), reclaimed {reclaimed} ({freed / 1e9:.1f} GB), "
        f"failed {failed}{linked_note}{' [dry run]' if dry_run else ''}{leftover_note}"
    )


def _not_reclaimed_line(mirror: Path, exc: BaseException) -> str:
    try:
        retained = str(len(_retained_trees(mirror)))
    except OSError:
        retained = "unknown"
    return f"generations: NOT RECLAIMED, {retained} retained, reclaimable unknown: {exc}"


def reclaim_after_publication(mirror: Path, *, superseded: str | None = None) -> None:
    """Never fail an installed publication over reclamation; report the reason instead."""
    try:
        print(reclaim_generations(mirror, superseded=superseded))
    except (OSError, ReclaimUnmeasurable) as exc:
        print(_not_reclaimed_line(mirror, exc), file=sys.stderr)


def _write_runtime_registry(registry: Path, runtime_registry: Path) -> None:
    """Durably replace the separate registry using the validated deployment bytes.

    Failures before replace retain the old registry. Failures after replace leave
    the new bytes visible but propagate: durability is unconfirmed until retry.
    """

    runtime_registry.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{runtime_registry.name}.",
        suffix=".tmp",
        dir=runtime_registry.parent,
    )
    temporary = Path(temporary_name)
    try:
        os.close(fd)
        shutil.copy2(registry, temporary)
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        temporary.replace(runtime_registry)
        directory_fd = os.open(runtime_registry.parent, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temporary.unlink(missing_ok=True)


def _generation_token(mirror: Path) -> str:
    """Opaque incumbent identity; caller holds this mirror's publication lock."""
    identity: dict = {"mirror": str(mirror)}
    try:
        leaf = mirror.lstat()
    except FileNotFoundError:
        identity["kind"] = "absent"
    else:
        identity.update(device=leaf.st_dev, inode=leaf.st_ino, mode=leaf.st_mode)
        if mirror.is_symlink():
            identity.update(kind="symlink", link=os.readlink(mirror))
            target = mirror.stat()  # A broken incumbent is not a valid capture.
            identity.update(target_device=target.st_dev, target_inode=target.st_ino)
        elif mirror.is_dir():
            identity["kind"] = "legacy_directory"
        else:
            raise ValueError("mirror incumbent must be a directory or generation symlink")
    return (
        "generation-v1:" + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
    )


def generation_token(mirror: Path) -> str:
    """Capture before automatic verification, serialized with every publisher."""
    mirror = mirror.expanduser().absolute()
    mirror = mirror.parent.resolve() / mirror.name
    mirror.parent.mkdir(parents=True, exist_ok=True)
    with (mirror.parent / f".{mirror.name}.publish.lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        return _generation_token(mirror)


def install(
    snapshot: Path,
    mirror: Path,
    expected_digest: str,
    runtime_registry: Path | None = None,
    *,
    verified: bool = True,
    expected_generation: str | None = None,
) -> int:
    if (
        expected_generation is not None
        and re.fullmatch(r"generation-v1:[0-9a-f]{64}", expected_generation) is None
    ):
        raise ValueError("expected generation must be a captured generation-v1 token")
    snapshot = snapshot.resolve()
    mirror = mirror.expanduser().absolute()
    mirror = mirror.parent.resolve() / mirror.name
    active_root = mirror.resolve()
    _validate_snapshot(snapshot)
    if re.fullmatch(r"[0-9a-f]{64}", expected_digest) is None:
        raise ValueError("expected digest must be exactly 64 lowercase hexadecimal characters")
    if any(
        snapshot == root or snapshot in root.parents or root in snapshot.parents
        for root in (mirror, active_root)
    ):
        raise ValueError("snapshot and mirror must be separate trees")
    if runtime_registry is not None:
        # Resolve the parent, not the leaf: the registry update replaces a leaf symlink
        # rather than following it. A parent alias into either tree still overlaps ownership.
        runtime_registry = runtime_registry.expanduser().absolute()
        runtime_registry = runtime_registry.parent.resolve() / runtime_registry.name
        if any(
            runtime_registry == root or root in runtime_registry.parents
            for root in (snapshot, mirror, active_root)
        ) or any(
            parent.parent == mirror.parent
            and parent.name.startswith((mirror.name + ".generation-", mirror.name + ".retired-"))
            for parent in (runtime_registry, *runtime_registry.parents)
        ):
            raise ValueError("runtime registry must be outside the snapshot and mirror trees")

    entries = owned_entries(snapshot)
    actual_digest = snapshot_digest(snapshot)
    if actual_digest != expected_digest:
        raise ValueError(
            f"retained snapshot digest {actual_digest} != verified payload {expected_digest}"
        )
    _validate_payload(snapshot)
    prior_docs = _shipped_docs(mirror / ".docs-shipped.txt")

    with tempfile.TemporaryDirectory(prefix="orch-deployment-") as temporary_payload:
        payload = Path(temporary_payload)
        _copy_payload(snapshot, payload, entries)
        _validate_payload(payload)
        payload_digest = snapshot_digest(payload)
        if payload_digest != expected_digest:
            raise ValueError(
                f"staged payload digest {payload_digest} != verified payload {expected_digest}"
            )

        # Everything used below comes from the complete, validated private payload, including
        # the separate registry update. Never reopen the retained snapshot after this boundary.
        entries = owned_entries(payload)
        registry = payload / "repo_review_registry.json"
        mirror.parent.mkdir(parents=True, exist_ok=True)
        with (mirror.parent / f".{mirror.name}.publish.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            if expected_generation is not None and _generation_token(mirror) != expected_generation:
                raise ValueError(
                    "mirror generation changed during verification; reconcile ownership and verify again"
                )
            # The previous publisher may have changed the shipped-doc manifest.
            prior_docs = _shipped_docs(mirror / ".docs-shipped.txt")
            superseded = _publish_generation(payload, mirror, entries, expected_digest, prior_docs)
            if runtime_registry is not None and registry.is_file():
                _write_runtime_registry(registry, runtime_registry)

    # After the publication lock is released: reclamation takes it only briefly itself.
    reclaim_after_publication(mirror, superseded=superseded)

    module_count = len(list(mirror.glob("*.py")))
    test_count = len(list((mirror / "tests").glob("*.py")))
    print(
        f"installed {'verified' if verified else 'UNVERIFIED'} snapshot {expected_digest[:12]}: "
        f"{module_count} modules, {test_count} test files -> {mirror}"
    )
    return 0


def reclaim(mirror: Path, *, dry_run: bool = False) -> int:
    """Reclaim without publishing; exit 3 when a reference source cannot be read."""
    mirror = mirror.expanduser().absolute()
    mirror = mirror.parent.resolve() / mirror.name
    try:
        print(reclaim_generations(mirror, dry_run=dry_run))
    except ReclaimUnmeasurable as exc:
        print(_not_reclaimed_line(mirror, exc), file=sys.stderr)
        return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("mirror", type=Path, nargs="?")
    parser.add_argument("--digest", action="store_true")
    parser.add_argument("--expected-digest")
    parser.add_argument("--expected-generation")
    parser.add_argument("--generation-token", action="store_true")
    parser.add_argument(
        "--reclaim",
        action="store_true",
        help="SNAPSHOT is the MIRROR: remove unreferenced retained generations, publish nothing",
    )
    parser.add_argument("--dry-run", action="store_true", help="with --reclaim: report only")
    parser.add_argument("--runtime-registry", type=Path)
    parser.add_argument(
        "--unverified", action="store_true", help="digest is integrity only; no verifier verdict"
    )
    args = parser.parse_args(argv)
    try:
        if args.dry_run and not args.reclaim:
            parser.error("--dry-run applies only to --reclaim")
        if args.reclaim:
            if (
                args.mirror is not None
                or args.runtime_registry is not None
                or args.expected_digest is not None
                or args.expected_generation is not None
                or args.unverified
                or args.digest
                or args.generation_token
            ):
                parser.error("--reclaim accepts only MIRROR and --dry-run")
            return reclaim(args.snapshot, dry_run=args.dry_run)
        if args.generation_token:
            if (
                args.mirror is not None
                or args.runtime_registry is not None
                or args.expected_digest is not None
                or args.expected_generation is not None
                or args.unverified
                or args.digest
            ):
                parser.error("--generation-token accepts only MIRROR")
            print(generation_token(args.snapshot))
            return 0
        if args.digest:
            if (
                args.mirror is not None
                or args.runtime_registry is not None
                or args.expected_digest is not None
                or args.expected_generation is not None
                or args.unverified
            ):
                parser.error("--digest accepts only SNAPSHOT")
            print(snapshot_digest(args.snapshot))
            return 0
        if args.mirror is None:
            parser.error("MIRROR is required unless --digest is used")
        if args.expected_digest is None:
            parser.error("--expected-digest is required when installing")
        return install(
            args.snapshot,
            args.mirror,
            args.expected_digest,
            args.runtime_registry,
            verified=not args.unverified,
            expected_generation=args.expected_generation,
        )
    except (OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"install-verified-snapshot: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
