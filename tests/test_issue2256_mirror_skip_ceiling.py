"""Issue #2256: PR #2062's root-report guard must not charge an extra git-family skip in the exec mirror.

Advisory panel (gemini) reported `mirror_skipped_max` 22 > 21 after `test_no_generated_reports_in_the
root` called `require_git()` and pytest-skipped in the flat copy. `verify.py` enforces the ceiling
through `_ceiling_problems` / `_ceiling_report` with shape `exec mirror` and key `mirror_skipped_max`
(see verify.py selftest and `scripts/verify_before_sync.sh`, which runs `verify.py` on the tree built
by `scripts/build_exec_mirror.sh`).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

import env_prereq
import paths
import verify

ROOT_GUARD = Path(__file__).resolve().parent / "test_root_is_clean.py"
BUILDER = paths.REPO_ROOT / "scripts" / "build_exec_mirror.sh"
FLOOR = paths.REPO_ROOT / ".verify-floor.json"


def test_mirror_skipped_max_ceiling_is_twenty_one_for_exec_mirror_shape():
    floor = {"mirror_skipped_max": 21}
    at_limit = {key: 0 for key, _ in verify.CEILINGS}
    at_limit["skipped_max"] = 21
    problems = verify._ceiling_problems(floor, at_limit, shape=verify.EXEC_MIRROR)
    assert problems == []

    one_over = {**at_limit, "skipped_max": 22}
    over = verify._ceiling_problems(floor, one_over, shape=verify.EXEC_MIRROR)
    assert len(over) == 1
    assert "`mirror_skipped_max`" in over[0]
    assert "22/21" in over[0] or "22 skipped" in over[0]


def test_root_report_guard_does_not_call_require_git():
    """PR #2062's skip came from `require_git()` at the top of the mirror-facing test."""
    text = ROOT_GUARD.read_text(encoding="utf-8")
    assert "def require_git" not in text
    assert "    require_git()" not in text
    assert "_root_report_offenders" in text


def test_verify_floor_mirror_skipped_max_is_twenty_one():
    """Same agreement `verify.py` enforces for `verify.EXEC_MIRROR` via `_ceiling_problems`."""
    floor = json.loads(FLOOR.read_text(encoding="utf-8"))
    assert floor["mirror_skipped_max"] == 21


def test_verify_py_reports_mirror_skip_ceiling_on_exec_mirror_shape():
    """Code path `verify_before_sync.sh` uses: shape EXEC MIRROR → `_ceiling_report` / `mirror_skipped_max`."""
    floor = json.loads(FLOOR.read_text(encoding="utf-8"))
    assert verify.shape_key("skipped_max", verify.EXEC_MIRROR) == "mirror_skipped_max"
    at_21 = {key: 0 for key, _ in verify.CEILINGS}
    at_21["skipped_max"] = 21
    ok, rendered = verify._ceiling_report(floor, at_21, shape=verify.EXEC_MIRROR)
    assert ok == []
    assert rendered["skipped_max"] == "21/21 max [mirror_skipped_max]"
    pr2062 = {**at_21, "skipped_max": 22}
    over, _ = verify._ceiling_report(floor, pr2062, shape=verify.EXEC_MIRROR)
    assert len(over) == 1
    assert "`mirror_skipped_max`" in over[0]
    assert "22" in over[0] and "21" in over[0]


def test_no_generated_reports_passes_in_built_exec_mirror_not_skipped(tmp_path):
    """`scripts/verify_before_sync.sh` runs verify.py on `build_exec_mirror.sh` output (#2062 skip)."""
    absent = env_prereq.git_repo_absent()
    if absent:
        pytest.skip(absent)
    mirror = tmp_path / "mirror"
    subprocess.run(
        ["bash", str(BUILDER), str(paths.REPO_ROOT), str(mirror)],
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
            "tests/test_root_is_clean.py::test_no_generated_reports_in_the_root",
            "-v",
            "-p",
            "no:cacheprovider",
        ],
        cwd=mirror,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "test_no_generated_reports_in_the_root SKIPPED" not in out, out
    assert "test_no_generated_reports_in_the_root PASSED" in out, out
