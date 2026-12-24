"""Tests for lane-seat.yml workflow security constraints (issue #2002).

These tests verify that:
1. No job-level env value reads a secret
2. The pip and npm install steps have no secrets in their env
3. The npm install line names an exact version
"""

from __future__ import annotations

from pathlib import Path

import yaml

# Path to the workflow file (relative to repo root)
LANE_SEAT_WORKFLOW = Path(".github/workflows/lane-seat.yml")


def _load_workflow() -> dict:
    """Load and parse the lane-seat.yml workflow file."""
    with open(LANE_SEAT_WORKFLOW, encoding="utf-8") as f:
        return yaml.safe_load(f)


def _get_job_env(job: dict) -> dict | None:
    """Get the env dict from a job, or None if not present."""
    return job.get("env")


def _get_step_env(step: dict) -> dict | None:
    """Get the env dict from a step, or None if not present."""
    return step.get("env")


def _is_secret_reference(value: str) -> bool:
    """Check if a value is a GitHub Actions secret reference."""
    return "${{ secrets." in value


def _step_has_secret_in_env(step: dict) -> bool:
    """Check if a step has any secret references in its env."""
    env = _get_step_env(step)
    if env is None:
        return False
    for key, value in env.items():
        if isinstance(value, str) and _is_secret_reference(value):
            return True
    return False


def _step_runs_install(step: dict) -> bool:
    """Check if a step runs pip install or npm install."""
    if "run" not in step:
        return False
    run = step["run"]
    if isinstance(run, str):
        return "pip install" in run or "npm install" in run
    return False


def test_install_steps_receive_no_secrets():
    """Assert that no job-level env value reads a secret and that the pip and npm install steps have none.

    This test verifies issue #2002 requirements:
    - GH_TOKEN and CLAUDE_CODE_OAUTH_TOKEN should NOT be in job-level env
    - Install steps (pip install, npm install) should NOT have secrets in their env
    """
    workflow = _load_workflow()
    jobs = workflow.get("jobs", {})

    # Check that no job-level env contains secrets
    for job_name, job_config in jobs.items():
        job_env = _get_job_env(job_config)
        if job_env is not None:
            for key, value in job_env.items():
                if isinstance(value, str) and _is_secret_reference(value):
                    raise AssertionError(
                        f"Job '{job_name}' has secret reference in job-level env: {key}={value}"
                    )

    # Find the seat job and check its steps
    seat_job = jobs.get("seat")
    assert seat_job is not None, "Expected 'seat' job not found in workflow"

    steps = seat_job.get("steps", [])
    install_steps = [s for s in steps if _step_runs_install(s)]

    # Verify that install steps don't have secrets in their env
    for step in install_steps:
        step_name = step.get("name", "unnamed step")
        if _step_has_secret_in_env(step):
            raise AssertionError(f"Install step '{step_name}' has secret in env. " f"Step: {step}")


def test_cli_install_is_pinned():
    """Assert that the npm install line names an exact version.

    This test verifies issue #2002 requirement:
    - The npm install command should use a pinned version (e.g., @1.0.32)
    """
    workflow = _load_workflow()
    jobs = workflow.get("jobs", {})

    seat_job = jobs.get("seat")
    assert seat_job is not None, "Expected 'seat' job not found in workflow"

    steps = seat_job.get("steps", [])

    # Find the step that installs claude-code
    claude_code_step = None
    for step in steps:
        step_name = step.get("name", "")
        if "claude-code" in step_name.lower() or "classifier CLI" in step_name:
            claude_code_step = step
            break

    assert claude_code_step is not None, "Claude Code install step not found"

    run_command = claude_code_step.get("run", "")
    assert isinstance(run_command, str), "Run command should be a string"

    # Check that the command contains a version pin
    # Should look like: npm install -g @anthropic-ai/claude-code@1.0.32
    # or: npm install -g @anthropic-ai/claude-code@${{ env.CLAUDE_CODE_VERSION }}
    assert "@" in run_command, f"npm install command should contain version pin: {run_command}"

    # Check that it's not just @anthropic-ai/claude-code without a version
    if "@anthropic-ai/claude-code" in run_command:
        # After @anthropic-ai/claude-code, there should be another @ for the version
        parts = run_command.split("@anthropic-ai/claude-code")
        assert len(parts) > 1, "Expected version after @anthropic-ai/claude-code"
        version_part = parts[1]
        # Should have @version or @${{ env.VAR }}
        assert version_part.strip().startswith(
            "@"
        ), f"Expected @version after claude-code reference: {version_part}"


def test_workflow_level_version_variable_exists():
    """Assert that the workflow defines a CLAUDE_CODE_VERSION variable."""
    workflow = _load_workflow()
    workflow_env = workflow.get("env")

    assert workflow_env is not None, "Workflow should have env section"
    assert "CLAUDE_CODE_VERSION" in workflow_env, "Workflow env should define CLAUDE_CODE_VERSION"

    version = workflow_env["CLAUDE_CODE_VERSION"]
    assert isinstance(version, str) and version, "CLAUDE_CODE_VERSION should be a non-empty string"


def test_secrets_only_in_authorized_steps():
    """Assert that GH_TOKEN and CLAUDE_CODE_OAUTH_TOKEN only appear in authorized steps.

    Authorized steps are: Authenticate git for the lanes state branch, Decide, Run one pass.
    """
    workflow = _load_workflow()
    jobs = workflow.get("jobs", {})

    seat_job = jobs.get("seat")
    assert seat_job is not None, "Expected 'seat' job not found in workflow"

    steps = seat_job.get("steps", [])

    authorized_step_names = {
        "Authenticate git for the lanes state branch",
        "Decide",
        "Run one pass",
    }

    # Check each step
    for step in steps:
        step_name = step.get("name", "")
        step_env = _get_step_env(step)

        if step_env is None:
            continue

        has_secret = any(isinstance(v, str) and _is_secret_reference(v) for v in step_env.values())

        if has_secret:
            # This step has secrets, it must be authorized
            assert step_name in authorized_step_names, (
                f"Step '{step_name}' has secrets but is not in authorized list. "
                f"Authorized: {authorized_step_names}"
            )
