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

import json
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


def test_reconcile_runs_on_push_or_a_reverify_dispatch_on_main_only():
    cond = _reconcile()["if"]
    assert "pull_request" not in cond and "schedule" not in cond
    assert "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')" in cond
    assert "github.ref == 'refs/heads/main'" in cond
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
FLOOR = "c" * 40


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
    job = flow["jobs"]["whole-suite"]
    assert "permissions" not in job, "the suite job must inherit read-only permissions"
    for job_name, job_cfg in flow["jobs"].items():
        job_perms = job_cfg.get("permissions") or {}
        assert job_perms.get("contents") != "write", f"{job_name} must never write the floor"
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


# ---- 2026-12-11: re-verify a red main head on a CRITERION (a ci.yml run completing), no clock ----

REVERIFY = CI.parent / "ci-reverify.yml"
SCRIPT = CI.parents[2] / "scripts" / "ci_reverify.sh"


def _reverify_flow() -> dict:
    return yaml.safe_load(REVERIFY.read_text(encoding="utf-8"))


def _run_reverify(
    tmp_path: Path,
    *,
    conclusion: str = "failure",
    head: str | None = SHA,
    runs_json: str | None = '[{"status":"completed","conclusion":"failure"}]',
    head_subject: str = "feat: ordinary merge",
    head_parent: str = OTHER,
    head_runs_json: str | None = None,
    head_commit_fail: bool = False,
    head_runs_fail: bool = False,
    dispatch_rc: int = 0,
    self_run_id: str | None = None,
    runs_json_without_branch: str | None = None,
    script: Path = SCRIPT,
) -> tuple[int, str, list[str]]:
    """Execute the real decision script with a fake `gh`. `head`/`runs_json` None = that call fails.

    `self_run_id` set = the caller is ci.yml's `reverify-dispatched` job inside its own run.
    If `runs_json_without_branch` is set, the fake gh returns `runs_json` when the query includes
    `branch=main`, otherwise returns `runs_json_without_branch` (models an in-flight run on another branch).
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    q_calls = shlex.quote(str(calls))

    # The fake serves RAW GitHub-API-shaped bodies and applies the caller's own `--jq`, as the
    # real `gh api --jq` does, so a wrong field in the script's projection reaches these tests.
    def _fixture(name: str, body: object | None) -> str:
        if body is None:
            return "exit 1"
        path = tmp_path / f"{name}.json"
        path.write_text(json.dumps(body), encoding="utf-8")
        return f"emit {shlex.quote(str(path))}"

    def _runs(projected: str | None) -> object | None:
        return None if projected is None else {"workflow_runs": json.loads(projected)}

    head_body = _fixture("head", None if head is None else {"sha": head})
    runs_body_with = _fixture("runs_with", _runs(runs_json))
    runs_body_without = _fixture(
        "runs_without",
        _runs(runs_json if runs_json_without_branch is None else runs_json_without_branch),
    )
    head_runs_body = _fixture(
        "head_runs",
        None if head_runs_fail else _runs(runs_json if head_runs_json is None else head_runs_json),
    )
    commit = {"sha": head, "commit": {"message": head_subject}, "parents": [{"sha": head_parent}]}
    commit_body = _fixture("commit", None if head_commit_fail else commit)
    head_pat = head or "no-head"
    (bin_dir / "gh").write_text(
        "#!/bin/bash\n"
        f'echo "$*" >> {q_calls}\n'
        'jqx=""; prev=""\n'
        'for a in "$@"; do [ "$prev" = "--jq" ] && jqx="$a"; prev="$a"; done\n'
        'emit() { if [ -n "$jqx" ]; then jq -r "$jqx" "$1"; else cat "$1"; fi; }\n'
        'case "$*" in\n'
        f"  *commits/main*) {head_body} ;;\n"
        f"  *commits/*) {commit_body} ;;\n"
        "  *actions/workflows/ci.yml/runs*)\n"
        '    if [[ "$*" == *"branch=main"* ]]; then\n'
        f"      {runs_body_with}\n"
        "    else\n"
        f'      case "$*" in *head_sha={head_pat}*) {head_runs_body} ;; *) {runs_body_without} ;; esac\n'
        "    fi\n"
        "    ;;\n"
        f"  *'workflow run'*) exit {dispatch_rc} ;;\n"
        "  *) exit 9 ;;\n"
        "esac\n"
    )
    (bin_dir / "gh").chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
        "RUN_SHA": SHA,
        "RUN_CONCLUSION": conclusion,
        "GITHUB_REPOSITORY": "o/r",
    }
    if self_run_id is not None:
        env["SELF_RUN_ID"] = self_run_id
    done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    made = calls.read_text().splitlines() if calls.exists() else []
    return done.returncode, done.stdout + done.stderr, [c for c in made if "workflow run" in c]


def test_the_trigger_is_a_run_completing_on_main_never_a_clock():
    flow = _reverify_flow()
    on = flow["on" if "on" in flow else True]
    assert set(on) == {"workflow_run"}, on
    assert on["workflow_run"] == {"workflows": ["CI"], "types": ["completed"], "branches": ["main"]}
    assert _workflow()["name"] == "CI", "workflow_run matches the workflow by its name"
    assert "schedule" not in _workflow()[True], "the clock trigger of #1723 must stay gone"


def test_a_green_completion_does_nothing_and_says_so(tmp_path):
    rc, log, dispatched = _run_reverify(tmp_path, conclusion="success")
    assert rc == 0 and not dispatched and "blocking 0, drainable 0" in log


def test_a_red_head_with_one_red_run_is_reverified_once(tmp_path):
    rc, log, dispatched = _run_reverify(tmp_path)
    assert rc == 0 and "blocking 1, drainable 1" in log
    assert dispatched == ["workflow run ci.yml --repo o/r --ref main -f reverify=true"]


def test_a_red_that_repeats_after_its_reverify_is_reported_not_looped(tmp_path):
    rc, log, dispatched = _run_reverify(
        tmp_path,
        runs_json='[{"status":"completed","conclusion":"failure"},'
        '{"status":"completed","conclusion":"failure"}]',
    )
    assert rc == 0 and not dispatched and "drainable 0" in log


def test_a_commit_that_is_no_longer_main_s_head_is_left_to_its_successor(tmp_path):
    rc, log, dispatched = _run_reverify(tmp_path, head=OTHER)
    assert rc == 0 and not dispatched and "no longer main's head" in log


def test_a_floor_commit_without_a_run_is_dispatched(tmp_path):
    rc, log, dispatched = _run_reverify(
        tmp_path,
        head=FLOOR,
        head_subject="chore(floor): reconcile the collection floor on main",
        head_parent=SHA,
        head_runs_json="[]",
    )
    assert rc == 0 and "blocking 1, drainable 1" in log
    assert dispatched == ["workflow run ci.yml --repo o/r --ref main"]
    assert "reverify" not in (dispatched[0] if dispatched else "")


def test_a_wrong_metadata_projection_disables_floor_recovery(tmp_path):
    # The fake applies the script's own --jq to raw API bodies, so breaking the projection's
    # field must change the verdict; were the fake to return pre-projected JSON, it could not.
    good = SCRIPT.read_text(encoding="utf-8")
    needle = "msg: .commit" + ".message"
    assert good.count(needle) == 1, needle
    broken = tmp_path / "ci_reverify_broken.sh"
    broken.write_text(good.replace(needle, "msg: .commit.msg"), encoding="utf-8")
    rc, _, dispatched = _run_reverify(
        tmp_path,
        head=FLOOR,
        head_subject="chore(floor): reconcile the collection floor on main",
        head_parent=SHA,
        head_runs_json="[]",
        script=broken,
    )
    assert dispatched != ["workflow run ci.yml --repo o/r --ref main"], (rc, dispatched)


def test_a_new_merge_without_a_run_yet_is_left_alone(tmp_path):
    rc, log, dispatched = _run_reverify(
        tmp_path,
        head=OTHER,
        head_subject="feat: merge something",
        head_parent=SHA,
        head_runs_json="[]",
    )
    assert rc == 0 and not dispatched and "no longer main's head" in log


def test_a_floor_head_with_unreadable_commit_metadata_fails_without_dispatch(tmp_path):
    rc, log, dispatched = _run_reverify(
        tmp_path,
        head=FLOOR,
        head_subject="chore(floor): reconcile the collection floor on main",
        head_parent=SHA,
        head_commit_fail=True,
    )
    assert rc != 0 and not dispatched and "cannot read commit" in log


def test_a_floor_head_with_unreadable_run_list_fails_without_dispatch(tmp_path):
    rc, log, dispatched = _run_reverify(
        tmp_path,
        head=FLOOR,
        head_subject="chore(floor): reconcile the collection floor on main",
        head_parent=SHA,
        head_runs_fail=True,
    )
    assert rc != 0 and not dispatched and "cannot read ci.yml runs" in log


def test_a_green_or_in_flight_run_on_the_head_means_no_reverify(tmp_path):
    green = '[{"status":"completed","conclusion":"failure"},{"status":"completed","conclusion":"success"}]'
    (tmp_path / "g").mkdir()
    _, _, dispatched = _run_reverify(tmp_path / "g", runs_json=green)
    assert not dispatched
    flight = (
        '[{"status":"completed","conclusion":"failure"},{"status":"in_progress","conclusion":null}]'
    )
    (tmp_path / "f").mkdir()
    rc, log, dispatched = _run_reverify(tmp_path / "f", runs_json=flight)
    assert rc == 0 and not dispatched and "in flight" in log


def test_unreadable_state_fails_loudly_and_never_dispatches_blind(tmp_path):
    (tmp_path / "h").mkdir()
    rc, log, dispatched = _run_reverify(tmp_path / "h", head=None)
    assert rc != 0 and not dispatched and "cannot read main's head" in log
    (tmp_path / "r").mkdir()
    rc, log, dispatched = _run_reverify(tmp_path / "r", runs_json=None)
    assert rc != 0 and not dispatched and "cannot read ci.yml runs" in log


def test_a_refused_dispatch_fails_the_job(tmp_path):
    rc, _, dispatched = _run_reverify(tmp_path, dispatch_rc=1)
    assert rc != 0 and dispatched


def test_only_a_reverify_dispatch_reconciles_so_the_reconcile_commit_cannot_loop():
    flow = _workflow()
    assert flow[True]["workflow_dispatch"]["inputs"]["reverify"]["default"] is False
    cond = _reconcile()["if"]
    assert "(github.event_name == 'push' || inputs.reverify)" in cond
    # The reconcile job's own dispatch never sets reverify.
    step = _step("Verify the reconcile commit (dispatch ci.yml on main)")
    assert "reverify" not in step["run"]


def test_verify_is_strict_only_on_a_plain_dispatch():
    """Owner 2026-12-11: a push (or a re-verify) is green once its own reconcile job writes the
    drift; that job fails if it cannot. A plain dispatch verifies the reconcile commit: strict."""
    step = next(
        s for s in _workflow()["jobs"]["verify"]["steps"] if "src/verify.py" in str(s.get("run"))
    )
    run = step["run"]
    assert (
        '[ "${{ github.event_name }}" != "workflow_dispatch" ] || [ "${{ inputs.reverify }}" = "true" ]'
        in run
    )
    lag, strict = run.split("else", 1)
    assert "--floor-may-lag" in lag and "--floor-may-lag" not in strict


# ---- 2026-12-12: a DISPATCHED run raises no workflow_run, so ci.yml re-verifies itself ----
# Measured: reconcile commit 3a69bbbc's dispatched run 48924120182 completed and no
# "CI re-verify (main)" run followed. Both callers run ONE script, so they cannot disagree.


def _decide_step(steps: list[dict]) -> dict:
    return next(s for s in steps if s.get("name") == "Decide and dispatch")


def test_both_callers_run_the_one_decision_script():
    runs = [
        _decide_step(_reverify_flow()["jobs"]["reverify"]["steps"])["run"],
        _decide_step(_workflow()["jobs"]["reverify-dispatched"]["steps"])["run"],
    ]
    assert runs == ["bash scripts/ci_reverify.sh"] * 2, runs
    assert SCRIPT.is_file()


def test_every_dispatched_main_run_ends_with_the_decision_after_its_verdict_jobs():
    job = _workflow()["jobs"]["reverify-dispatched"]
    cond = job["if"]
    assert "always()" in cond, "a red run must still reach the decision"
    assert "github.event_name == 'workflow_dispatch'" in cond
    assert "github.ref == 'refs/heads/main'" in cond
    # Every other job is one the verdict rests on, so the decision waits for all of them.
    others = set(_workflow()["jobs"]) - {"reverify-dispatched"}
    assert set(job["needs"]) == others, sorted(others - set(job["needs"]))
    env = _decide_step(job["steps"])["env"]
    assert env["SELF_RUN_ID"] == "${{ github.run_id }}"
    assert env["RUN_SHA"] == "${{ github.sha }}"
    assert "contains(needs.*.result, 'failure')" in env["RUN_CONCLUSION"]
    assert "contains(needs.*.result, 'cancelled')" in env["RUN_CONCLUSION"]


def test_a_red_reconcile_commit_run_reverifies_itself_once(tmp_path):
    # The 12-11 case: the reconcile commit's only run is this one, still in progress, and red.
    rc, log, dispatched = _run_reverify(
        tmp_path,
        self_run_id="77",
        runs_json='[{"id":77,"status":"in_progress","conclusion":null}]',
    )
    assert rc == 0 and "blocking 1, drainable 1" in log
    assert dispatched == ["workflow run ci.yml --repo o/r --ref main -f reverify=true"]


def test_a_red_reverify_run_reports_the_repeat_and_stops(tmp_path):
    rc, log, dispatched = _run_reverify(
        tmp_path,
        self_run_id="78",
        runs_json='[{"id":77,"status":"completed","conclusion":"failure"},'
        '{"id":78,"status":"in_progress","conclusion":null}]',
    )
    assert rc == 0 and not dispatched and "blocking 1, drainable 0" in log


def test_a_green_dispatched_run_says_drained(tmp_path):
    rc, log, dispatched = _run_reverify(
        tmp_path,
        conclusion="success",
        self_run_id="77",
        runs_json='[{"id":77,"status":"in_progress","conclusion":null}]',
    )
    assert rc == 0 and not dispatched and "blocking 0, drainable 0" in log


def test_a_run_on_another_branch_does_not_stop_the_reverify(tmp_path):
    """Without &branch=main in the query, an in-flight run on another branch would stop the reverify.
    With &branch=main, only runs on main count, so the reverify is dispatched."""
    rc, log, dispatched = _run_reverify(
        tmp_path,
        runs_json_without_branch='[{"status":"completed","conclusion":"failure"},{"status":"in_progress","conclusion":null}]',
    )
    assert rc == 0 and "blocking 1, drainable 1" in log
    assert dispatched == ["workflow run ci.yml --repo o/r --ref main -f reverify=true"]
