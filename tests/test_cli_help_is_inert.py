"""CLI entry points must answer -h/--help with usage and exit 0 without side effects.

Verified regression (#1982): `router.py --help` fell through to live planning and wrote
`routing-decision.json`; `orchestrate.sh --help` ran a shadow tick; `orchestrate-seat.sh --help`
treated the flag as a cycle prompt; `repo_knowledge.py --help` and `feedback.py --help` initialized
state files and printed no usage.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import paths


def _scratch_env(home: Path) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("ORCH_") and key != "HANDOFF_DIR"
    }
    env["HOME"] = str(home)
    env["ORCH_CAPABILITY_HEARTBEATS"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _entry_points() -> list[tuple[str, list[str]]]:
    return [
        ("orchestrate.sh", ["bash", str(paths.REPO_ROOT / "orchestrate.sh")]),
        ("orchestrate-seat.sh", ["bash", str(paths.REPO_ROOT / "orchestrate-seat.sh")]),
        ("router.py", [sys.executable, str(paths.MODULE_DIR / "router.py")]),
        ("repo_knowledge.py", [sys.executable, str(paths.MODULE_DIR / "repo_knowledge.py")]),
        ("feedback.py", [sys.executable, str(paths.MODULE_DIR / "feedback.py")]),
    ]


def test_help_exits_zero_and_writes_nothing(tmp_path: Path) -> None:
    for name, command in _entry_points():
        for flag in ("-h", "--help"):
            home = tmp_path / f"{name}-{flag.lstrip('-')}"
            home.mkdir()
            proc = subprocess.run(
                [*command, flag],
                env=_scratch_env(home),
                cwd=str(home),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert proc.returncode == 0, (name, flag, proc.returncode, proc.stdout, proc.stderr)
            assert "usage:" in proc.stdout.lower(), (name, flag, proc.stdout, proc.stderr)
            created = sorted(path.relative_to(home).as_posix() for path in home.rglob("*"))
            assert created == [], (name, flag, created)


def test_router_rejects_an_unknown_flag(tmp_path: Path) -> None:
    home = tmp_path / "router-unknown-flag"
    home.mkdir()
    proc = subprocess.run(
        [sys.executable, str(paths.MODULE_DIR / "router.py"), "--definitely-not-a-flag"],
        env=_scratch_env(home),
        cwd=str(home),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 2, (proc.returncode, proc.stdout, proc.stderr)
    assert "usage:" in proc.stderr.lower(), proc.stderr
    created = sorted(path.relative_to(home).as_posix() for path in home.rglob("*"))
    assert created == [], created


def test_help_starts_nothing(tmp_path: Path) -> None:
    targets = ("tick.py", "capability_targets.py", "research_scheduler.py", "shard_plan.py")
    for name in targets:
        for flag in ("--help", "-h"):
            state = tmp_path / f"{name}-{flag.lstrip('-')}"
            state.mkdir()
            env = _scratch_env(state)
            env["ORCH_STATE_DIR"] = str(state)
            env["ORCH_LOCAL_RUNTIME"] = str(state)
            env["HANDOFF_DIR"] = str(state)
            proc = subprocess.run(
                [sys.executable, str(paths.MODULE_DIR / name), flag],
                env=env,
                cwd=str(state),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            assert proc.returncode == 0, (name, flag, proc.returncode, proc.stdout, proc.stderr)
            assert "usage:" in proc.stdout.lower(), (name, flag, proc.stdout, proc.stderr)
            created = sorted(path.relative_to(state).as_posix() for path in state.rglob("*"))
            assert created == [], (name, flag, created)
