"""Frozen pre-#2256 `tests/test_root_is_clean.py` (parent of a3a4bd16).

PR #2062's fix removed `require_git()` from the mirror-facing root-report test; this copy
records the deliberate-break receipt for CI, which uses shallow checkouts that cannot
`git show` the parent commit.
"""

from __future__ import annotations

import fnmatch
import subprocess

import env_prereq
import paths

HERE = paths.REPO_ROOT

ROOT_REPORT_PATTERNS = (
    "rail-exercise-report.*.json",
    "EVIDENCE_*.md",
)


def require_git() -> None:
    env_prereq.require(env_prereq.git_repo_absent())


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


def test_no_generated_reports_in_the_root():
    """No tracked checkout-root file matches the generated report name families."""
    require_git()
    offenders = [name for name in _tracked_root_files() if _matches_root_report_pattern(name)]
    assert not offenders, (
        f"tracked generated report(s) at repo root: {offenders}. Move exercise output under "
        "`docs/evidence/` or untrack with `git rm --cached`; keep `/rail-exercise-report*.json` "
        "and `/EVIDENCE_*.md` in .gitignore so local runs do not re-stage debris."
    )
