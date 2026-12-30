"""Issue #2256: PR #2062's root-report guard must not charge an extra git-family skip in the exec mirror.

Advisory panel (gemini) reported `mirror_skipped_max` 22 > 21 after `test_no_generated_reports_in_the
root` called `require_git()` and pytest-skipped in the flat copy. `verify.py` enforces the ceiling
through `_ceiling_problems` / `_ceiling_report` with shape `exec mirror` and key `mirror_skipped_max`
(see verify.py selftest and `scripts/verify_before_sync.sh`, which runs `verify.py` on the tree built
by `scripts/build_exec_mirror.sh`).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

import paths
import verify

ROOT_GUARD = Path(__file__).resolve().parent / "test_root_is_clean.py"
BUILDER = paths.REPO_ROOT / "scripts" / "build_exec_mirror.sh"
PRESYNC = paths.REPO_ROOT / "scripts" / "verify_before_sync.sh"
CI_YML = paths.REPO_ROOT / ".github/workflows/ci.yml"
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


def test_ci_exec_mirror_job_runs_verify_before_sync_on_build_exec_mirror():
    """Acceptance #2256: CI's flat exec-mirror path is `build_exec_mirror.sh` → `verify_before_sync.sh`."""
    ci = CI_YML.read_text(encoding="utf-8")
    assert "verify_before_sync.sh" in ci and "build_exec_mirror.sh" in ci
    presync = PRESYNC.read_text(encoding="utf-8")
    assert "verify.py" in presync
    assert "VERIFY_BEFORE_SYNC_TREE" in presync


def test_verify_py_selftest_is_skip_ceiling_gate_for_verify_before_sync():
    """`verify_before_sync.sh` delegates mirror skip ceilings to verify.py (`_ceiling_report` pins)."""
    proc = subprocess.run(
        [sys.executable, str(paths.MODULE_DIR / "verify.py"), "--selftest"],
        cwd=str(paths.REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    joined = proc.stdout + proc.stderr
    assert proc.returncode == 0, joined
    low = joined.lower()
    assert "skip ceiling" in low and "mirror" in low


@pytest.mark.checkout_only
def test_checkout_only_regressions_not_collected_in_built_exec_mirror(tmp_path):
    """verify.py must not see checkout-only skips (+1 git-family) inside the flat copy (#2256)."""
    mirror = tmp_path / "mirror"
    subprocess.run(
        ["bash", str(BUILDER), str(paths.REPO_ROOT), str(mirror)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    # `git archive` ships tests/ at HEAD; this checkout may be ahead until committed.
    for rel in (
        "tests/conftest.py",
        "tests/test_root_is_clean.py",
        "tests/test_issue2256_mirror_skip_ceiling.py",
    ):
        shutil.copy2(paths.REPO_ROOT / rel, mirror / rel)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "tests/test_root_is_clean.py",
            "tests/test_issue2256_mirror_skip_ceiling.py",
            "--collect-only",
            "-q",
        ],
        cwd=mirror,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    for name in (
        "test_root_report_guard_pytest_passes_in_built_exec_mirror",
        "test_regression_root_guard_fails_pre_fix_skip_in_built_exec_mirror",
        "test_pre_fix_require_git_made_root_guard_skip_in_built_exec_mirror",
        "test_no_generated_reports_passes_in_built_exec_mirror_not_skipped",
    ):
        assert name not in out, out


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


PRE_FIX_ROOT_GUARD_FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "issue2256_pre_fix_test_root_is_clean.py"
)


def _pytest_root_guard_in_mirror(mirror: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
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


def _assert_root_guard_passed_without_git_skip(proc: subprocess.CompletedProcess[str]) -> None:
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "test_no_generated_reports_in_the_root SKIPPED" not in out, out
    assert "test_no_generated_reports_in_the_root PASSED" in out, out


@pytest.mark.checkout_only
def test_regression_root_guard_fails_pre_fix_skip_in_built_exec_mirror(tmp_path):
    """Post-fix regression: restoring `require_git()` skips the mirror test (would fail 22/21)."""
    mirror = tmp_path / "mirror"
    subprocess.run(
        ["bash", str(BUILDER), str(paths.REPO_ROOT), str(mirror)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    (mirror / "tests" / "test_root_is_clean.py").write_text(
        PRE_FIX_ROOT_GUARD_FIXTURE.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    proc = _pytest_root_guard_in_mirror(mirror)
    out = proc.stdout + proc.stderr
    assert proc.returncode == 0, out
    assert "test_no_generated_reports_in_the_root SKIPPED" in out, out
    with pytest.raises(AssertionError):
        _assert_root_guard_passed_without_git_skip(proc)


@pytest.mark.checkout_only
def test_pre_fix_require_git_made_root_guard_skip_in_built_exec_mirror(tmp_path):
    """Deliberate-break receipt for PR #2062: `require_git()` skipped the mirror test (+1 → 22/21)."""
    old = PRE_FIX_ROOT_GUARD_FIXTURE.read_text(encoding="utf-8")
    assert "require_git()" in old
    mirror = tmp_path / "mirror"
    subprocess.run(
        ["bash", str(BUILDER), str(paths.REPO_ROOT), str(mirror)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    (mirror / "tests" / "test_root_is_clean.py").write_text(old, encoding="utf-8")
    proc = _pytest_root_guard_in_mirror(mirror)
    out = proc.stdout + proc.stderr
    assert "test_no_generated_reports_in_the_root SKIPPED" in out, out
    # One counted git-family skip at the mirror ceiling is exactly the advisory 22/21 finding.
    floor = json.loads(FLOOR.read_text(encoding="utf-8"))
    at_limit = {key: 0 for key, _ in verify.CEILINGS}
    at_limit["skipped_max"] = 21
    assert verify._ceiling_problems(floor, at_limit, shape=verify.EXEC_MIRROR) == []
    at_limit["skipped_max"] = 22
    breach = verify._ceiling_problems(floor, at_limit, shape=verify.EXEC_MIRROR)
    assert len(breach) == 1 and "`mirror_skipped_max`" in breach[0]


@pytest.mark.checkout_only
def test_acceptance_pre_fix_skip_breaks_post_fix_contract_in_mirror(tmp_path):
    """Acceptance #2256: pre-fix `require_git()` SKIPPED (+1 → 22/21); post-fix guard PASSED."""
    mirror = tmp_path / "mirror"
    subprocess.run(
        ["bash", str(BUILDER), str(paths.REPO_ROOT), str(mirror)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    shutil.copy2(
        paths.REPO_ROOT / "tests" / "test_root_is_clean.py",
        mirror / "tests" / "test_root_is_clean.py",
    )
    _assert_root_guard_passed_without_git_skip(_pytest_root_guard_in_mirror(mirror))

    (mirror / "tests" / "test_root_is_clean.py").write_text(
        PRE_FIX_ROOT_GUARD_FIXTURE.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    proc = _pytest_root_guard_in_mirror(mirror)
    assert "test_no_generated_reports_in_the_root SKIPPED" in proc.stdout + proc.stderr
    with pytest.raises(AssertionError):
        _assert_root_guard_passed_without_git_skip(proc)


@pytest.mark.checkout_only
def test_no_generated_reports_passes_in_built_exec_mirror_not_skipped(tmp_path):
    """`scripts/verify_before_sync.sh` runs verify.py on `build_exec_mirror.sh` output (#2062 skip)."""
    mirror = tmp_path / "mirror"
    subprocess.run(
        ["bash", str(BUILDER), str(paths.REPO_ROOT), str(mirror)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    _assert_root_guard_passed_without_git_skip(_pytest_root_guard_in_mirror(mirror))


def test_built_exec_mirror_verify_selftest_passes_mirror_skip_ceiling_pins(tmp_path):
    """`verify_before_sync.sh` runs `verify.py` in the flat copy; selftest pins mirror skip ceilings."""
    mirror = tmp_path / "mirror"
    subprocess.run(
        ["bash", str(BUILDER), str(paths.REPO_ROOT), str(mirror)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    env = {**os.environ, "CI": "true"}
    proc = subprocess.run(
        [sys.executable, "verify.py", "--selftest"],
        cwd=mirror,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    joined = proc.stdout + proc.stderr
    assert proc.returncode == 0, joined
    low = joined.lower()
    assert "skip ceiling" in low and "mirror" in low
