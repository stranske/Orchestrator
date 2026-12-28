"""Tests for lane-seat.yml workflow security constraints (issue #2002).

These tests verify that:
1. No job-level env value reads a secret
2. The pip and npm install steps have no secrets in their env
3. The npm install line names an exact version, no older than the release last shown to answer the judges
4. A shadow pass fails when its log holds a judge failure (issue #2066)
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
LANE_SEAT_WORKFLOW = REPO_ROOT / ".github/workflows/lane-seat.yml"

# The oldest claude-code release shown to answer the lane judges on the hosted seat (issue #2066): shadow runs
# 51540964508, 51546067639 and 51551163173 installed 2.1.358 and logged 0 'no valid answer from any judge
# backend' lines; 51556704883, 51561618193 and 51571438949 installed 1.0.32 and logged 6, 8 and 6.
JUDGE_CAPABLE_CLI_FLOOR = (2, 1, 358)
JUDGE_FAILURE_LINE = "no valid answer from any judge backend"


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
    - The npm install command should use a pinned version (e.g., @2.1.358)
    and issue #2066: the pin is never below JUDGE_CAPABLE_CLI_FLOOR.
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

    assert "@anthropic-ai/claude-code@" in run_command, run_command
    assert (
        "env.CLAUDE_CODE_VERSION" in run_command
    ), "npm install must read the pinned version from workflow env CLAUDE_CODE_VERSION"

    workflow_env = _load_workflow().get("env") or {}
    version = workflow_env.get("CLAUDE_CODE_VERSION")
    assert isinstance(version, str) and version.count(".") >= 2, version
    parts = tuple(int(p) for p in version.split("."))
    assert parts >= JUDGE_CAPABLE_CLI_FLOOR, (
        f"CLAUDE_CODE_VERSION {version} is older than "
        f"{'.'.join(map(str, JUDGE_CAPABLE_CLI_FLOOR))}, the oldest release shown to answer the lane "
        "judges (issue #2066)"
    )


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


def _seat_steps() -> list[dict]:
    return _load_workflow()["jobs"]["seat"]["steps"]


def _judge_check_step() -> dict:
    matches = [
        s for s in _seat_steps() if s.get("name") == "Check the shadow pass for judge failures"
    ]
    assert len(matches) == 1, matches
    return matches[0]


def _run_judge_check(tmp_path: Path, log_text: str | None) -> subprocess.CompletedProcess[str]:
    log = tmp_path / "seat-pass.log"
    if log_text is not None:
        log.write_text(log_text, encoding="utf-8")
    return subprocess.run(
        ["bash", "-e", "-c", _judge_check_step()["run"]],
        env={"PATH": "/usr/bin:/bin", "SEAT_PASS_LOG": str(log), "CLAUDE_CODE_VERSION": "test"},
        capture_output=True,
        text=True,
        check=False,
    )


def test_judge_check_runs_on_every_shadow_pass_and_reads_the_pass_log():
    """The check is wired: it runs on shadow passes and reads the file the pass writes."""
    step = _judge_check_step()
    condition = step["if"]
    assert "steps.decide.outputs.run == 'true'" in condition and "env.MODE == 'shadow'" in condition
    run_pass = [s for s in _seat_steps() if s.get("name") == "Run one pass"]
    assert len(run_pass) == 1
    assert run_pass[0]["env"]["SEAT_PASS_LOG"] == step["env"]["SEAT_PASS_LOG"]
    assert "pipefail" in run_pass[0]["run"] and 'tee "$SEAT_PASS_LOG"' in run_pass[0]["run"]
    names = [s.get("name") for s in _seat_steps()]
    assert names.index("Run one pass") < names.index("Check the shadow pass for judge failures")


def test_judge_check_fails_a_pass_with_judge_failures(tmp_path: Path):
    """A pass shaped like the 1.0.32 runs (rc=0, judge-failed lines) turns the check red."""
    log = (
        "closer-core rc=0: closer-core scope=fleet apply=no: targets 7; errors 6\n"
        f"  item stranske/Workflows#6036 | judge-failed | {JUDGE_FAILURE_LINE}\n"
        f"  item stranske/Orchestrator#1947 | judge-failed | {JUDGE_FAILURE_LINE}\n"
    )
    result = _run_judge_check(tmp_path, log)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "judge failures in this shadow pass: 2 (must be 0)" in result.stdout


def test_judge_check_passes_and_prints_zero_on_a_clean_pass(tmp_path: Path):
    """The drained state is reachable and says so: zero failures prints 0 and exits 0."""
    log = "closer-core rc=0: closer-core scope=fleet apply=no: judged 4 (strong 2); errors 0\n"
    result = _run_judge_check(tmp_path, log)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "judge failures in this shadow pass: 0 (must be 0)" in result.stdout


def test_judge_check_treats_a_missing_log_as_unmeasured(tmp_path: Path):
    """No log is not zero failures: it fails and says the count was not measured."""
    result = _run_judge_check(tmp_path, None)
    assert result.returncode == 1
    assert "UNMEASURED" in result.stdout


def test_pull_requests_do_not_share_the_scheduled_queue():
    """Verify that pull_request events use a unique queue group different from schedule/workflow_dispatch."""
    workflow = _load_workflow()
    concurrency = workflow.get("concurrency", {})

    group_expr = concurrency.get("group")
    assert group_expr is not None, "Workflow should have a concurrency group"

    # The group expression should be conditional based on event_name
    assert "github.event_name" in group_expr, (
        f"Concurrency group should check event_name, got: {group_expr}"
    )

    # For pull_request events, the group should include the PR number
    assert "github.event.pull_request.number" in group_expr, (
        f"Pull request group should include PR number, got: {group_expr}"
    )

    # The expression should use 'lane-seat' as the default for non-PR events
    # and a unique group for PR events
    assert "lane-seat-pr-" in group_expr or "'lane-seat'" in group_expr, (
        f"Group should differentiate between PR and scheduled groups, got: {group_expr}"
    )

    # Verify cancel-in-progress remains false
    assert concurrency.get("cancel-in-progress") is False, (
        "cancel-in-progress should remain false for scheduled runs"
    )

    # Parse the expression to verify the logic:
    # For pull_request: should produce lane-seat-pr-<number>
    # For schedule/workflow_dispatch: should produce lane-seat
    # We'll check the structure contains both patterns
    assert "lane-seat" in group_expr, f"Default group should contain 'lane-seat', got: {group_expr}"
