"""The floor-reconcile commit gets its own ci.yml verdict, without a reconcile loop.

A GITHUB_TOKEN push starts no workflow, so the reconcile commit used to have no CI run, and the
CI-gated mirror deploy (green ci.yml on main's exact HEAD) could not take main after any PR that
added tests (2026-11-09: #1269 at af0bedc, reconcile 3815ef1). The reconcile job now dispatches
ci.yml after its push; the dispatched run is `workflow_dispatch`, which the reconcile job skips.

2026-12-10: the reconcile job reads the SAME shard evidence the gate reads (a whole-suite-only
failure held main red for 31.6 h by blocking the write), main runs never cancel, so several runs
may reconcile at once and only the one whose commit is still main's head pushes, and the
whole-suite shape runs in its own workflow whose red touches neither the floor nor ci.yml.
"""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path

import yaml

CI = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "ci.yml"


def _workflow() -> dict:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))


def _reconcile() -> dict:
    return _workflow()["jobs"]["reconcile-floor"]


def _step(name_prefix: str) -> dict:
    return next(s for s in _reconcile()["steps"] if str(s.get("name", "")).startswith(name_prefix))


def test_ci_can_be_dispatched():
    triggers = _workflow()[True]  # PyYAML reads the bare `on:` key as boolean True
    assert "workflow_dispatch" in triggers


def test_reconcile_never_runs_on_dispatch_so_the_dispatched_run_cannot_loop():
    cond = _reconcile()["if"]
    assert "workflow_dispatch" not in cond and "pull_request" not in cond
    assert "(github.event_name == 'push' || github.event_name == 'schedule')" in cond
    assert "github.ref == 'refs/heads/main'" in cond
    # A skipped guard job (every push) must not skip the reconcile through implicit success().
    assert "needs.pytest-shards.result == 'success'" in cond


def test_reconcile_dispatches_ci_on_main_after_it_pushes():
    job = _reconcile()
    assert job["permissions"] == {"contents": "write", "actions": "write"}
    names = [s.get("name") for s in job["steps"]]
    commit = names.index("Commit the reconciled floor")
    dispatch = names.index("Verify the reconcile commit (dispatch ci.yml on main)")
    assert dispatch == commit + 1
    step = job["steps"][dispatch]
    assert step["if"] == "steps.commit.outputs.pushed == 'true'"
    assert job["steps"][commit]["id"] == "commit"
    assert step["run"].strip() == 'gh workflow run ci.yml --repo "$GITHUB_REPOSITORY" --ref main'
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"
    assert "|| true" not in step["run"], "a refused dispatch must fail the job"


SHA = "a" * 40
OTHER = "b" * 40


def _run_commit_step(
    tmp_path: Path,
    *,
    floor_changed: bool,
    push_rc: int = 0,
    main_before: str = SHA,
    main_after_push: str | None = None,
) -> tuple[int, str, str]:
    """Execute the real commit step against a scratch repo and a fake `git push`/`ls-remote`.

    `main_before` is main's head as `ls-remote` reports it before any push attempt;
    `main_after_push` is what it reports once a push has been attempted (a race lost mid-step).
    """
    repo = tmp_path / "repo"
    repo.mkdir()

    def run(*args: str) -> None:
        subprocess.run(args, cwd=repo, check=True, capture_output=True, text=True)

    run("git", "init", "-q")
    run("git", "config", "user.email", "t@example.invalid")
    run("git", "config", "user.name", "t")
    (repo / ".verify-floor.json").write_text('{"collected": 1}\n')
    run("git", "add", ".")
    run("git", "commit", "-qm", "base")
    if floor_changed:
        (repo / ".verify-floor.json").write_text('{"collected": 2}\n')
    output = tmp_path / "github_output"
    output.write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    marker = tmp_path / "push-attempted"
    q_marker = shlex.quote(str(marker))
    after = main_before if main_after_push is None else main_after_push
    real_git = subprocess.run(["which", "git"], capture_output=True, text=True).stdout.strip()
    (bin_dir / "git").write_text(
        "#!/bin/bash\n"
        f'if [ "$1" = push ]; then touch {q_marker}; exit {push_rc}; fi\n'
        'if [ "$1" = ls-remote ]; then\n'
        f'  if [ -e {q_marker} ]; then h="{after}"; else h="{main_before}"; fi\n'
        '  [ -n "$h" ] && printf "%s\\trefs/heads/main\\n" "$h"; exit 0\n'
        "fi\n"
        f'exec {real_git} "$@"\n'
    )
    (bin_dir / "git").chmod(0o755)
    script = _step("Commit the reconciled floor")["run"]
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_SHA": SHA,
        "HOME": str(tmp_path),
    }
    done = subprocess.run(["bash", "-c", script], cwd=repo, env=env, capture_output=True, text=True)
    return done.returncode, output.read_text(), done.stdout + done.stderr


def test_a_reconcile_that_pushes_requests_the_dispatch(tmp_path):
    rc, out, _ = _run_commit_step(tmp_path, floor_changed=True)
    assert rc == 0 and "pushed=true" in out


def test_nothing_to_reconcile_dispatches_nothing(tmp_path):
    rc, out, _ = _run_commit_step(tmp_path, floor_changed=False)
    assert rc == 0 and "pushed=true" not in out


def test_a_refused_push_fails_the_step_and_requests_no_dispatch(tmp_path):
    rc, out, _ = _run_commit_step(tmp_path, floor_changed=True, push_rc=1)
    assert rc != 0 and "pushed=true" not in out


# ---- 2026-12-10: concurrent main runs, and the drain's population -------------------------------


def test_an_older_run_does_not_push_when_main_already_moved(tmp_path):
    rc, out, log = _run_commit_step(tmp_path, floor_changed=True, main_before=OTHER)
    assert rc == 0 and "pushed=true" not in out
    assert "main moved to bbbbbbbb" in log


def test_a_push_lost_to_a_newer_merge_stops_quietly_without_dispatch(tmp_path):
    rc, out, log = _run_commit_step(tmp_path, floor_changed=True, push_rc=1, main_after_push=OTHER)
    assert rc == 0 and "pushed=true" not in out
    assert "main moved to bbbbbbbb" in log


def test_an_unreadable_main_head_is_an_error_never_moved(tmp_path):
    # Unknown is not "moved": reading it as moved would let the drain stop silently forever.
    rc, out, log = _run_commit_step(tmp_path, floor_changed=True, main_before="")
    assert rc != 0 and "pushed=true" not in out
    assert "cannot read main's head" in log


def test_reconcile_reads_the_same_shard_evidence_the_gate_reads():
    """The latch of 2026-12-09/10: the gate measured the shard aggregate while the drain measured
    the whole suite, so a failure only the drain could see refused the write for 31.6 h."""
    job = _reconcile()
    assert job["needs"] == "pytest-shards"
    download = _step("Download shard evidence")
    assert download["with"]["pattern"] == "pytest-shard-*"
    verify_job = _workflow()["jobs"]["verify"]
    gate_download = next(
        s for s in verify_job["steps"] if s.get("name") == "Download shard evidence"
    )
    assert download["with"]["pattern"] == gate_download["with"]["pattern"]
    run = _step("Reconcile")["run"]
    assert "--aggregate" in run and "--reconcile-floor" in run
    assert run.count("src/verify.py") == 1


def test_main_runs_are_never_cancelled_but_branch_runs_still_are():
    conc = _workflow()["concurrency"]
    assert "github.sha" in conc["group"] and "refs/heads/main" in conc["group"]
    assert conc["cancel-in-progress"] == "${{ github.ref != 'refs/heads/main' }}"


WHOLE = CI.parent / "whole-suite.yml"


def test_the_whole_suite_shape_is_its_own_red_and_cannot_hold_the_floor():
    flow = yaml.safe_load(WHOLE.read_text(encoding="utf-8"))
    assert flow["on" if "on" in flow else True]["push"]["branches"] == ["main"]
    assert flow["permissions"] == {"contents": "read"}, "it must never be able to write the floor"
    assert flow["concurrency"]["cancel-in-progress"] is False
    (job,) = flow["jobs"].values()
    run = next(s for s in job["steps"] if "verify.py" in str(s.get("run", "")))["run"]
    assert "--floor-may-lag" in run
    assert "--update-floor" not in run and "--reconcile-floor" not in run
    assert "::error title=whole-suite-only failure::" in run
    # No ci.yml job runs the whole suite any more: every verify.py call there is a shard,
    # an aggregate, or the flat-copy wrapper.
    ci_runs = [
        str(s.get("run", ""))
        for j in _workflow()["jobs"].values()
        for s in j["steps"]
        if "src/verify.py" in str(s.get("run", ""))
    ]
    assert ci_runs and all("--pytest-shard" in r or "--aggregate" in r for r in ci_runs), ci_runs


# ---- 2026-12-11: scheduled re-verify guard, and the push run no longer red on a written drift ---


def _guard_step() -> dict:
    (step,) = _workflow()["jobs"]["head-needs-verdict"]["steps"]
    return step


def _run_guard(tmp_path: Path, runs_json: str | None) -> tuple[str, str]:
    """Execute the real guard step with a fake `gh` that returns `runs_json` (None = API failure)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    body = "exit 1" if runs_json is None else f"cat <<'JSON'\n{runs_json}\nJSON"
    (bin_dir / "gh").write_text(f"#!/bin/bash\n{body}\n")
    (bin_dir / "gh").chmod(0o755)
    output = tmp_path / "out"
    output.write_text("")
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_SHA": SHA,
        "GITHUB_RUN_ID": "1",
        "GITHUB_REPOSITORY": "o/r",
    }
    done = subprocess.run(
        ["bash", "-c", _guard_step()["run"]], env=env, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    return output.read_text(), done.stdout + done.stderr


def test_guard_skips_a_head_that_already_has_a_green_run(tmp_path):
    out, log = _run_guard(
        tmp_path,
        '[{"status":"completed","conclusion":"failure"},'
        '{"status":"completed","conclusion":"success"}]',
    )
    assert "needed=false" in out
    assert "blocking 0, drainable 0" in log  # the drained state is reachable and says so


def test_guard_reverifies_a_head_with_only_red_or_cancelled_runs(tmp_path):
    out, log = _run_guard(
        tmp_path,
        '[{"status":"completed","conclusion":"failure"},'
        '{"status":"completed","conclusion":"cancelled"}]',
    )
    assert "needed=true" in out and "blocking 1, drainable 1" in log


def test_guard_reverifies_a_head_with_no_runs_at_all(tmp_path):
    out, _ = _run_guard(tmp_path, "[]")
    assert "needed=true" in out


def test_an_unreadable_run_list_reverifies_rather_than_reading_as_green(tmp_path):
    out, log = _run_guard(tmp_path, None)
    assert "needed=true" in out and "unknown is not green" in log


def test_every_verifying_job_is_gated_by_the_guard_on_a_schedule():
    flow = _workflow()
    assert flow[True]["schedule"], "no schedule: nothing re-verifies a red head between merges"
    assert flow["jobs"]["head-needs-verdict"]["if"] == "github.event_name == 'schedule'"
    for name in ("pytest-shards", "exec-mirror-shards", "verify", "exec-mirror"):
        job = flow["jobs"][name]
        needs = job["needs"] if isinstance(job["needs"], list) else [job["needs"]]
        assert "head-needs-verdict" in needs, name
        assert "github.event_name != 'schedule'" in job["if"], name
        assert "needs.head-needs-verdict.outputs.needed == 'true'" in job["if"], name


def test_verify_forgives_a_lagging_floor_everywhere_but_the_dispatched_run():
    """Owner 2026-12-11: a push to main is green once its own reconcile job writes the drift; that
    job fails if it cannot. The dispatched run verifies the reconcile commit itself: strict."""
    step = next(
        s for s in _workflow()["jobs"]["verify"]["steps"] if "src/verify.py" in str(s.get("run"))
    )
    run = step["run"]
    assert '[ "${{ github.event_name }}" != "workflow_dispatch" ]' in run
    lag, strict = run.split("else", 1)
    assert "--floor-may-lag" in lag and "--floor-may-lag" not in strict
