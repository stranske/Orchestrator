"""Local pytest test-job installs must track PYTEST_XDIST_VERSION, not a drifting literal."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import env_prereq
import paths
import runtime_ac_gate as gate

HERE = paths.REPO_ROOT
WORKFLOW_DIR = HERE / ".github" / "workflows"
TEST_JOB_INSTALL_WORKFLOWS = (
    (WORKFLOW_DIR / "ci.yml", 5),
    (WORKFLOW_DIR / "whole-suite.yml", 1),
    (WORKFLOW_DIR / "delivered-verifier.yml", 1),
)

HARDCODED_XDIST = re.compile(r"pytest-xdist==(\d+\.\d+\.\d+)")
XDIST_FROM_ENV = "${PYTEST_XDIST_VERSION}"
SOURCE_CI_PYTHON = "source .github/workflows/ci-python-versions.env"
SOURCE_AUTOFIX = "source .github/workflows/autofix-versions.env"
INSTALL_RUN_HEADER = re.compile(
    r"- name: Install dependencies\n(?P<prefix>(?:        [^\n]+\n)*?)        run: ",
    re.MULTILINE,
)


def require_checkout() -> None:
    env_prereq.require(env_prereq.repo_files_absent(".github/workflows", "docs", "scripts"))


def _declared_pytest_xdist_version(root: Path = HERE) -> str:
    pins = gate._ci_test_tool_pins(root)
    for spec in pins:
        if spec.startswith("pytest-xdist=="):
            return spec.split("==", 1)[1]
    pytest.fail("PYTEST_XDIST_VERSION is not declared under .github/workflows")


def _install_run_blocks(workflow_text: str) -> list[tuple[int, str]]:
    blocks: list[tuple[int, str]] = []
    for match in INSTALL_RUN_HEADER.finditer(workflow_text):
        start_line = workflow_text[: match.start()].count("\n") + 1
        prefix = match.group("prefix")
        remainder = workflow_text[match.end() :]
        if remainder.startswith("|"):
            body_lines: list[str] = []
            for line in remainder.splitlines()[1:]:
                if line.strip() and not line.startswith("          "):
                    break
                body_lines.append(line.removeprefix("          "))
            blocks.append((start_line, prefix + "\n".join(body_lines)))
        else:
            line = remainder.split("\n", 1)[0]
            blocks.append((start_line, prefix + line))
    return blocks


def workflow_test_job_pytest_xdist_violations(
    workflow_text: str, *, workflow_label: str = "workflow", expected_steps: int = 1
) -> list[str]:
    """A stale literal or a missing pin-file source is one violation per install block."""
    violations: list[str] = []
    examined = 0
    for start_line, block in _install_run_blocks(workflow_text):
        if "pip install --quiet pytest" not in block or "pytest-xdist" not in block:
            continue
        examined += 1
        label = f"{workflow_label}:{start_line}"
        if HARDCODED_XDIST.search(block):
            found = HARDCODED_XDIST.search(block)
            assert found is not None
            violations.append(
                f"{label}: hard-coded pytest-xdist=={found.group(1)}; "
                "source ci-python-versions.env and autofix-versions.env, then install "
                f"pytest-xdist=={XDIST_FROM_ENV}"
            )
            continue
        if XDIST_FROM_ENV not in block:
            violations.append(
                f"{label}: pytest-xdist install must reference {XDIST_FROM_ENV} "
                "after sourcing the pin files"
            )
            continue
        for required in (SOURCE_CI_PYTHON, SOURCE_AUTOFIX):
            if required not in block:
                violations.append(f"{label}: missing `{required}` before pip install")
    if examined != expected_steps:
        violations.append(
            f"{workflow_label}: examined {examined} pytest-xdist installs, expected {expected_steps}"
        )
    return violations


def test_workflow_test_jobs_install_declared_pytest_xdist_pin():
    """Acceptance check for #2007 — run this from a normal PR checkout."""
    require_checkout()
    violations: list[str] = []
    for path, expected_steps in TEST_JOB_INSTALL_WORKFLOWS:
        text = path.read_text(encoding="utf-8")
        violations.extend(
            workflow_test_job_pytest_xdist_violations(
                text, workflow_label=path.name, expected_steps=expected_steps
            )
        )
    assert not violations, "pytest-xdist literal contract:\n  " + "\n  ".join(violations)


@pytest.mark.parametrize("xdist_version", ["3.8.0", "3.9.0"])
@pytest.mark.parametrize("install_layout", ["normal", "blank-line", "coverage-upgrade"])
def test_workflow_pin_tracks_declared_version(
    tmp_path: Path, xdist_version: str, install_layout: str
):
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci-python-versions.env").write_text(
        f"PYTEST_XDIST_VERSION={xdist_version}\n", encoding="utf-8"
    )
    (workflows / "autofix-versions.env").write_text("PYTEST_VERSION=9.2.0\n", encoding="utf-8")
    good = (
        "- name: Install dependencies\n"
        "        shell: bash\n"
        "        run: |\n"
        "          set -a\n"
        f"          {SOURCE_CI_PYTHON}\n"
        f"          {SOURCE_AUTOFIX}\n"
        "          set +a\n"
        f'          python -m pip install --quiet pytest "pytest-xdist=={XDIST_FROM_ENV}" '
        "pytest-cov==7.0.0 coverage -r requirements.lock\n"
    )
    if install_layout == "blank-line":
        good = good.replace("          python -m pip", "\n          python -m pip")
    if install_layout == "coverage-upgrade":
        good = good.replace("pytest-cov==7.0.0", "pytest-cov==7.1.0")
    assert workflow_test_job_pytest_xdist_violations(good) == []
    assert _declared_pytest_xdist_version(tmp_path) == xdist_version

    stale_literal = "3.9.0" if xdist_version == "3.8.0" else "3.8.0"
    stale = good.replace(
        f'"pytest-xdist=={XDIST_FROM_ENV}"',
        f'"pytest-xdist=={stale_literal}"',
    )
    stale_violations = workflow_test_job_pytest_xdist_violations(stale)
    assert stale_violations, xdist_version
    assert "hard-coded pytest-xdist" in stale_violations[0]
