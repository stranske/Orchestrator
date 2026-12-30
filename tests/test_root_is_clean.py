"""Generated rail-exercise reports and EVIDENCE_*.md memos must not live at the repo root.

The scar: seven `rail-exercise-report.<tag>.json` snapshots and two `EVIDENCE_*.md` files sat
TRACKED at the checkout root until #1992. Rail-exercise output belongs under state or
`docs/evidence/`; keeping it at root widens every PR diff and invites re-commit on the next
local exercise run.

The check asks Git which root-level paths are tracked. A flat mirror has no Git
index, so it skips this check.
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


def require_git() -> None:
    env_prereq.require(env_prereq.git_repo_absent())


def test_no_generated_reports_in_the_root():
    """No tracked checkout-root file matches the generated report name families."""
    require_git()
    offenders = [name for name in _tracked_root_files() if _matches_root_report_pattern(name)]
    assert not offenders, (
        f"tracked generated report(s) at repo root: {offenders}. Move exercise output under "
        "`docs/evidence/` or untrack with `git rm --cached`; keep `/rail-exercise-report*.json` "
        "and `/EVIDENCE_*.md` in .gitignore so local runs do not re-stage debris."
    )
