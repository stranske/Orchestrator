"""Issue #2256: account for the root-report guard when Git tracking is unavailable."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from test_build_exec_mirror import _build, _env, _git

import paths
import verify

PRESYNC = paths.REPO_ROOT / "scripts" / "verify_before_sync.sh"
CI_YML = paths.REPO_ROOT / ".github/workflows/ci.yml"
GIT_CHECKS = ("tests/test_repo_artifact_hygiene.py", "tests/test_root_is_clean.py")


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


def test_verify_py_reports_mirror_skip_ceiling_on_exec_mirror_shape():
    floor = verify.load_floor()
    assert verify.shape_key("skipped_max", verify.EXEC_MIRROR) == "mirror_skipped_max"
    at_limit = {key: 0 for key, _ in verify.CEILINGS}
    at_limit["skipped_max"] = 22
    ok, rendered = verify._ceiling_report(floor, at_limit, shape=verify.EXEC_MIRROR)
    assert ok == []
    assert rendered["skipped_max"] == "22/22 max [mirror_skipped_max]"


@pytest.fixture
def synthetic_checkout_and_mirror(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "source"
    modules = source / "src"
    modules.mkdir(parents=True)
    _git(source, "init", "-q")
    for module in paths.MODULE_DIR.glob("*.py"):
        shutil.copy2(module, modules)
    (source / "tests").mkdir()
    for name in (
        *GIT_CHECKS,
        ".gitignore",
        ".verify-floor.json",
        "pyproject.toml",
        "orchestrate.sh",
    ):
        shutil.copy2(paths.REPO_ROOT / name, source / name)
    _git(source, "add", "-f", ".")
    _git(source, "commit", "-q", "-m", "synthetic verification inputs")
    mirror = tmp_path / "mirror"
    result = _build(source, mirror)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (mirror / ".git").exists()
    return source, mirror


def _git_checks(tree: Path) -> dict:
    result = subprocess.run(
        [sys.executable, "-m", "pytest", *GIT_CHECKS, "-q", "-rs", "-p", "no:cacheprovider"],
        cwd=tree,
        env=_env(PYTEST_ADDOPTS="", GIT_CEILING_DIRECTORIES=str(tree.parent)),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    return verify.parse_pytest_output(output)


def test_regression_root_guard_fails_pre_fix_skip_in_built_exec_mirror(
    synthetic_checkout_and_mirror: tuple[Path, Path],
):
    source, mirror = synthetic_checkout_and_mirror
    for tree in (source, mirror):
        (tree / "rail-exercise-report.local.json").write_text("{}\n", encoding="utf-8")
        (tree / "EVIDENCE_local.md").touch()

    checkout = _git_checks(source)
    flat = _git_checks(mirror)
    assert checkout["collected"] == flat["collected"] == 22
    assert checkout["passed"] == flat["skipped"] == 22
    assert "not a git" in flat["output"].lower()

    measured = {key: 0 for key, _ in verify.CEILINGS}
    measured["skipped_max"] = flat["skipped"]
    floor = verify.load_floor_at(mirror / ".verify-floor.json")
    pre_fix_floor = {**floor, "mirror_skipped_max": 21}
    problems = verify._ceiling_problems(pre_fix_floor, measured, shape=verify.EXEC_MIRROR)
    assert len(problems) == 1 and "`mirror_skipped_max`" in problems[0]
    assert verify._ceiling_problems(floor, measured, shape=verify.EXEC_MIRROR) == []


def test_built_exec_mirror_verify_selftest_passes_mirror_skip_ceiling_pins(
    synthetic_checkout_and_mirror: tuple[Path, Path],
):
    _, mirror = synthetic_checkout_and_mirror
    proc = subprocess.run(
        [sys.executable, "verify.py", "--selftest"],
        cwd=mirror,
        env=_env(CI="true"),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    joined = proc.stdout + proc.stderr
    assert proc.returncode == 0, joined
    low = joined.lower()
    assert "skip ceiling" in low and "mirror" in low
