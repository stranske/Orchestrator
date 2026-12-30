#!/usr/bin/env python3
"""Resolve the pytest shard partition: pinned entries plus a registration-free remainder.

`config/test-shards.json` lists test modules per shard. It used to be the ONLY source, so every PR
that added a test module edited the end of a shared list: two such PRs conflicted in git whenever
the other merged first (#1793 and #1805, 2026-12-13), and #1796 and #1805 failed CI for forgetting
the entry. Same coupling as `.verify-floor.json` (CLAUDE.md section 1, "prefer a REGISTRATION-FREE
design over a pin").

Now the file holds PINS (timing-balanced placements the planner wrote, and anything that must stay
on one shard). Every test module under `tests/` that no pin names is assigned by a stable hash of
its path, so a new test file needs no edit to any shared file, and adding one never moves another.

The guarantees `verify_sharding` pins are unchanged, and none of them is weakened by this:
  * every discovered module is in exactly ONE shard (a pin wins; the hash only places the rest);
  * a module in two pins is an error, never a silent pick;
  * a module pytest collects that this discovery does not reach stays unassigned, and the
    partition test (`test_shard_lists_partition_every_collected_test_exactly_once`) and the
    collection-floor equality both fail loudly on it. Nothing in this file can make a test vanish
    quietly: discovery only ADDS modules.

Latched-gate answers (this is a gate on what runs):
  1. What decrements it?  A new module is placed on arrival; there is no backlog to drain. The
     planner (`tools/make_test_shards.py`) may fold hashed modules into balanced pins at any time.
  2. Can that run while closed?  There is no closed state: resolution never refuses a new file.
  3. Same window?  One function (`discover_modules`) feeds shard runner, aggregate and the PR
     gate's matrix, so they cannot disagree about which files exist.
  4. Printed when fully drained?  `--summary` prints `0 unpinned` for a fully pinned plan, and the
     test below calls it on one.
"""

from __future__ import annotations

import hashlib
import json
import os
import pathlib
import sys

CONFIG = "config/test-shards.json"
TEST_DIR = "tests"

# pytest's own default `norecursedirs`, so discovery agrees with collection.
_SKIP_DIRS = frozenset(
    {"CVS", "_darcs", "build", "dist", "node_modules", "venv", "{arch}", "__pycache__"}
)


def _is_test_module(name: str) -> bool:
    # pytest's default python_files.
    return name.endswith(".py") and (name.startswith("test_") or name.endswith("_test.py"))


def discover_modules(root: pathlib.Path) -> list[str]:
    """Every test module under `tests/`, as sorted POSIX paths relative to `root`."""
    base = root / TEST_DIR
    if not base.is_dir():
        return []
    found: list[str] = []
    for current, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d not in _SKIP_DIRS)
        for name in files:
            if _is_test_module(name):
                found.append((pathlib.Path(current) / name).relative_to(root).as_posix())
    return sorted(found)


def hash_shard(module: str, count: int) -> int:
    """Stable, process-independent placement (never `hash()`, which is salted per process)."""
    digest = hashlib.sha256(module.encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") % count


def validate_pins(pins: object) -> list[list[str]]:
    if (
        not isinstance(pins, list)
        or not pins
        or any(not isinstance(shard, list) or not shard for shard in pins)
    ):
        raise ValueError("test-shards.json must contain nonempty shards")
    modules = [module for shard in pins for module in shard]
    if any(
        not isinstance(module, str)
        or not module.endswith(".py")
        or pathlib.PurePosixPath(module).is_absolute()
        or ".." in pathlib.PurePosixPath(module).parts
        # Canonical spelling only: `tests/./test_a.py` and `tests//test_a.py` name a module the
        # discovery returns as `tests/test_a.py`, so they would run it twice (once pinned, once
        # hashed) and defeat the duplicate check.
        or pathlib.PurePosixPath(module).as_posix() != module
        for module in modules
    ) or len(modules) != len(set(modules)):
        raise ValueError("test-shards.json contains invalid or duplicate modules")
    return pins


def resolve(root: pathlib.Path, pins: object | None = None) -> list[list[str]]:
    """Pinned modules where pinned, hashed placement for every other discovered module."""
    if pins is None:
        pins = json.loads((root / CONFIG).read_text(encoding="utf-8"))["shards"]
    plan = [list(shard) for shard in validate_pins(pins)]
    pinned = {module for shard in plan for module in shard}
    for module in discover_modules(root):
        if module not in pinned:
            plan[hash_shard(module, len(plan))].append(module)
    # Pinned modules keep the pinned file's order and unpinned ones follow, sorted by discovery.
    # Re-sorting would reorder every shard against what ran before this module existed, and a
    # `-n` run schedules by order: shard 5's open-file-limit tests failed in CI under a sorted
    # order that main's pinned order never produced (2026-12-15, #1853).
    return plan


def unpinned(root: pathlib.Path, pins: object | None = None) -> list[str]:
    """Discovered modules placed by hash (the drainable count: fold them into pins to clear)."""
    if pins is None:
        pins = json.loads((root / CONFIG).read_text(encoding="utf-8"))["shards"]
    pinned = {module for shard in validate_pins(pins) for module in shard}
    return [module for module in discover_modules(root) if module not in pinned]


def identity(plan: list[list[str]]) -> str:
    """Digest of the RESOLVED plan: every shard job must have judged the same partition."""
    return hashlib.sha256(json.dumps(plan, separators=(",", ":")).encode("utf-8")).hexdigest()


def summary(root: pathlib.Path) -> str:
    plan = resolve(root)
    placed = unpinned(root)
    sizes = ", ".join(str(len(shard)) for shard in plan)
    return (
        f"{sum(len(s) for s in plan)} modules in {len(plan)} shards ({sizes}); "
        f"{len(placed)} unpinned (placed by path hash)"
    )


_USAGE = "usage: shard_plan.py [-h | --help] | [--root DIR] [--summary]"


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    for arg in args:
        if arg == "--":
            break
        if arg in ("-h", "--help"):
            print(_USAGE)
            return 0
    root = pathlib.Path.cwd()
    if "--root" in args:
        root = pathlib.Path(args[args.index("--root") + 1]).resolve()
    if "--summary" in args:
        print(summary(root))
    else:
        print(json.dumps(resolve(root)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
