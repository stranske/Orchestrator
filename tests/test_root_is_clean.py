"""Generated rail-exercise reports and EVIDENCE_*.md memos must not live at the repo root.

The scar: seven `rail-exercise-report.<tag>.json` snapshots and two `EVIDENCE_*.md` files sat
TRACKED at the checkout root until #1992. Rail-exercise output belongs under state or
`docs/evidence/`; keeping it at root widens every PR diff and invites re-commit on the next
local exercise run.

In a checkout this module asks GIT which root-level paths are tracked — never a hand-rolled
gitignore parser. In the flat exec mirror there is no repository: the same rule is enforced by
scanning root-level files, so the check runs instead of skipping and charging `mirror_skipped_max`
(#2256, PR #2062's `test_no_generated_reports_in_the_root`).
"""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import sys

import pytest

import env_prereq
import paths

HERE = paths.REPO_ROOT
BUILDER = HERE / "scripts" / "build_exec_mirror.sh"

ROOT_REPORT_PATTERNS = (
    "rail-exercise-report.*.json",
    "EVIDENCE_*.md",
)


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=HERE, capture_output=True, text=True, timeout=60, check=False
    )


def _tracked_root_files() -> list[str]:
    proc = git("ls-files")
    assert proc.returncode == 0, f"git ls-files failed: {proc.stderr.strip()}"
    return [line for line in proc.stdout.splitlines() if line.strip() and "/" not in line]


def _matches_root_report_pattern(name: str) -> bool:
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in ROOT_REPORT_PATTERNS)


def _root_report_offenders() -> list[str]:
    if env_prereq.git_repo_absent() is None:
        return [name for name in _tracked_root_files() if _matches_root_report_pattern(name)]
    return [
        name
        for name in os.listdir(HERE)
        if os.path.isfile(HERE / name) and _matches_root_report_pattern(name)
    ]


def test_no_generated_reports_in_the_root():
    """No tracked checkout-root file matches the generated report name families."""
    offenders = _root_report_offenders()
    assert not offenders, (
        f"tracked generated report(s) at repo root: {offenders}. Move exercise output under "
        "`docs/evidence/` or untrack with `git rm --cached`; keep `/rail-exercise-report*.json` "
        "and `/EVIDENCE_*.md` in .gitignore so local runs do not re-stage debris."
    )


def test_the_root_report_check_runs_in_the_exec_mirror(tmp_path, monkeypatch):
    """PR #2062 added a git skip here and pushed the mirror past `mirror_skipped_max` (22 > 21)."""
    import test_root_is_clean as mod

    mirror = tmp_path / "mirror"
    mirror.mkdir()
    monkeypatch.setattr(mod, "HERE", mirror)
    monkeypatch.setattr(env_prereq, "git_repo_absent", lambda: "not a git repository")
    assert mod._root_report_offenders() == []
    # main's `require_git()` skipped this test in the mirror (+1 git-family skip → 22/21).
    mod.test_no_generated_reports_in_the_root()
    (mirror / "rail-exercise-report.final.json").write_text("{}\n", encoding="utf-8")
    assert mod._root_report_offenders() == ["rail-exercise-report.final.json"]
    with pytest.raises(AssertionError, match="rail-exercise-report.final.json"):
        mod.test_no_generated_reports_in_the_root()


def test_root_report_guard_pytest_passes_in_built_exec_mirror(tmp_path):
    """Flat mirror built by CI's copier must PASS this module, not charge `mirror_skipped_max`.

    verify.py applies the ceiling through `_ceiling_report` / `_ceiling_problems` (selftest pins the
    PR #2062 failure mode: 22 skipped tests vs `mirror_skipped_max` 21 when one extra git-family skip
    appears). Building with `scripts/build_exec_mirror.sh` matches `scripts/verify_before_sync.sh`.
    """
    absent = env_prereq.git_repo_absent()
    if absent:
        pytest.skip(absent)
    mirror = tmp_path / "mirror"
    subprocess.run(
        ["bash", str(BUILDER), str(HERE), str(mirror)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_root_is_clean.py",
            "-q",
            "-p",
            "no:cacheprovider",
            # This module's third test requires a git checkout; exclude it so the mirror run
            # measures only the root-report guards that must execute there (zero skips).
            "-k",
            "not test_root_report_guard_pytest_passes_in_built_exec_mirror",
        ],
        cwd=mirror,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    tally = re.search(
        r"(?P<n>\d+) passed(?:, (?P<skipped>\d+) skipped)?"
        r"(?:, (?P<deselected>\d+) deselected)? in ",
        out,
    )
    assert tally, f"pytest pass tally missing from:\n{out}"
    assert tally.group("n") == "2", out
    assert tally.group("skipped") is None, out
