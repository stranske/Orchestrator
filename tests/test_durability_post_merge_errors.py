"""The post-merge recheck's errors reach the sweep's summary line and, past a bound, its exit code.

THE DEFECT (2026-10-30 .. 2026-12-10). A Brain connection leak (fixed in #1768) put
`[Errno 24] Too many open files` into `runtime_ac_post_merge.errors`: 229 candidates on 10-30, 227
on 11-05, 87 on 12-09 and 160 on 12-10. Every run exited 0 and the summary `line` printed nothing
about the recheck, so the cadence's `_mark_fail` and ALERT never fired. The failure stayed silent
for 40 days, until it killed the judging loop on 2026-12-12.

These tests pin the line (what the recheck drained beside what still blocks, errors grouped by
class), the three distinct states (off, drained, failing), and the exit code.
"""

from __future__ import annotations

import errno
import json
import subprocess
from contextlib import contextmanager

import pytest

import backlog
import capabilities
import durability_sweep
import feedback
import provision
import runtime_ac
import runtime_ac_gate


@pytest.fixture(autouse=True)
def _runtime_ac_restored(monkeypatch):
    """These tests cover the check as it runs when restored; its retirement (2026-12-30) has its own
    file, test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)


NOW = 1_790_000_000  # 2026-09-21T14:13:20Z
CANDIDATES = 5


@pytest.fixture
def recheck(monkeypatch, tmp_path):
    """Five merged candidates with specs, the recheck switched on, and no execution budget."""
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(durability_sweep, "_run_json", lambda *_a, **_kw: [])
    monkeypatch.setattr(durability_sweep, "_gh_throttle", lambda *_a: None)
    root = tmp_path / "specs"
    root.mkdir()
    monkeypatch.setenv("ORCH_RUNTIME_AC_SPEC_DIR", str(root))
    for n in range(1, CANDIDATES + 1):
        runtime_ac_gate.spec_path(f"owner/repo#{n}", spec_dir=root).write_text(
            json.dumps(
                {
                    "verification": {
                        "target": f"owner/repo#{n}",
                        "source_issue": f"owner/repo#{n + 1000}",
                    }
                }
            )
        )
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setenv(runtime_ac_gate.SHADOW_BUDGET_FLAG, "0")
    monkeypatch.setattr(backlog, "SUPPORTED_REPOS", ["owner/repo"])
    monkeypatch.setattr(
        durability_sweep,
        "_merged_verifier_candidates",
        lambda: {("owner/repo", n): {"fixture"} for n in range(1, CANDIDATES + 1)},
    )

    def no_execution(*_a, **_kw):
        raise AssertionError("a zero budget runs nothing")

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", no_execution)
    return root


def _merged(number: int):
    return {
        "state": "MERGED",
        "mergeCommit": {"oid": f"{number:040x}"},
        "closingIssuesReferences": [{"number": number + 1000}],
    }, None


def _sweep(root, gh):
    return durability_sweep.sweep_durability(
        _gh=gh, _now=NOW, _verifier_fetch_fn=lambda _repo, _nums: {}, _spec_dir=root
    )


def test_emfile_in_the_recheck_is_printed_and_fails_the_run(recheck, monkeypatch):
    """The 2026-10-30 run, in small: every candidate's `gh` pipe fails with EMFILE."""

    def gh(args, **_kw):
        if args[1:3] == ["pr", "view"]:
            raise OSError(errno.EMFILE, "Too many open files")
        raise AssertionError(f"unexpected gh call: {args}")

    res = _sweep(recheck, gh)
    post = res["runtime_ac_post_merge"]
    assert post["error_classes"] == {"OSError/EMFILE": CANDIDATES}
    assert post["errors"][0] == "owner/repo#1: [Errno 24] Too many open files"
    drained = (
        "; review-followup backfill fully drained, re-read 0 "
        "(broke_later 0, confirmed 0, closed 0, waiting 0, unread 0, role runs 0)"
    )
    segment = (
        "; post-merge rechecked 0 of budget 0, deferred 0, errors 5 of 5 attempted "
        "(OSError/EMFILE 5), FAILING: post-merge recheck hit resource exhaustion "
        f"(OSError/EMFILE 5){drained}; pending 0, fully drained"
    )
    assert res["line"].endswith(segment), res["line"]

    # The exit code is what reaches the tick's `_mark_fail` and its ALERT.
    monkeypatch.setattr(durability_sweep, "sweep_durability", lambda **_kw: res)
    assert durability_sweep.main([]) == 1


@pytest.mark.parametrize(
    ("stage", "code"),
    [
        ("checkout", errno.EMFILE),
        ("verification", errno.EMFILE),
        ("verification", errno.ENFILE),
        ("verification", errno.ENOMEM),
        ("verification", errno.ENOSPC),
        ("command", errno.EMFILE),
        ("command", errno.ENFILE),
        ("command", errno.ENOMEM),
        ("command", errno.ENOSPC),
        ("wrapped-verification", errno.EMFILE),
        ("cleanup", errno.EMFILE),
    ],
)
def test_checkout_exhaustion_reaches_the_alarm(recheck, monkeypatch, capsys, stage, code):
    monkeypatch.setenv(runtime_ac_gate.SHADOW_BUDGET_FLAG, "1")
    monkeypatch.setattr(
        durability_sweep, "_merged_verifier_candidates", lambda: {("owner/repo", 1): {"fixture"}}
    )
    merged, _ = _merged(1)
    sha = merged["mergeCommit"]["oid"]
    error = OSError(code, "resource exhausted")
    failing = True
    checkouts = []
    cleanup = provision.WorktreeCleanupError("cannot remove checkout", str(recheck))

    @contextmanager
    def checkout(target, head):
        checkouts.append((target, head))
        if failing and stage == "checkout":
            raise error
        try:
            yield recheck
        except OSError as exc:
            if stage == "wrapped-verification":
                # Match the exception chain emitted by temporary_exact_head_worktree.
                raise cleanup from exc
            raise
        if failing and stage == "cleanup":
            raise error

    def verify(*_args, **_kwargs):
        if failing and stage in {"verification", "wrapped-verification"}:
            raise error
        return {
            "gate": {"verdict": "PASS"},
            "check_results": [{"id": "check", "type": "pytest", "status": "PASS"}],
        }

    def gh(args, **_kwargs):
        if args[1:3] == ["pr", "view"]:
            return merged, None
        assert args[1:3] == ["api", "graphql"]
        return {}, None

    def run_command(args, **_kwargs):
        if args == ["git", "--version"]:
            if failing:
                raise error
            return subprocess.CompletedProcess(args, 0, stdout="git version 2.50\n", stderr="")
        assert args == ["git", "-C", str(recheck), "rev-parse", "HEAD"]
        return subprocess.CompletedProcess(args, 0, stdout=sha + "\n")

    def receipts():
        with feedback._conn() as conn:
            rows = conn.execute(
                "SELECT payload_json FROM completion_events WHERE phase='post_merge_recheck'"
            ).fetchall()
        return [json.loads(raw)["runtime_ac_post_merge"] for (raw,) in rows]

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", checkout)
    monkeypatch.setattr(runtime_ac_gate, "_worktree_interpreter", lambda _: None)
    monkeypatch.setattr(durability_sweep.subprocess, "run", run_command)
    if stage == "command":
        monkeypatch.setenv(runtime_ac_gate.POST_MERGE_COMMANDS_FLAG, "1")
        monkeypatch.setenv(runtime_ac.CHILD_NOFILE_ENV, "0")
        spec = runtime_ac._valid_spec()
        spec["verification"].update(target="owner/repo#1", source_issue="owner/repo#1001")
        spec["acceptance_criteria"] = [
            {
                "id": "AC1",
                "statement": "Git is available.",
                "evidence_required": ["command_output"],
                "checks": [
                    {
                        "id": "AC1-CMD",
                        "type": "command",
                        "name": "Git version",
                        "command": "git --version",
                        "expected": "exit_0",
                    }
                ],
            }
        ]
        spec["non_regression"] = []
        spec["verdict_policy"].update(
            require_runtime_evidence=False,
            require_deliberate_break_for_tests=False,
            required_check_ids=["AC1-CMD"],
        )
        runtime_ac_gate.spec_path("owner/repo#1", spec_dir=recheck).write_text(json.dumps(spec))
        other_caller = runtime_ac_gate.recheck_merged(spec, recheck)
        assert other_caller["reason"] == "incomplete", other_caller
    else:
        monkeypatch.setattr(runtime_ac, "run_verification", verify)
    if stage == "verification":
        other_caller = runtime_ac_gate.recheck_merged({}, recheck)
        assert other_caller["reason"] == "tool_error"
        assert other_caller["transcript"] == str(error)

    run_sweep = durability_sweep.sweep_durability
    monkeypatch.setattr(
        durability_sweep,
        "sweep_durability",
        lambda **kwargs: run_sweep(
            **kwargs, _gh=gh, _now=NOW, _verifier_fetch_fn=lambda *_: {}, _spec_dir=recheck
        ),
    )
    exit_code = durability_sweep.main([])
    printed = capsys.readouterr()
    post = json.loads(printed.out)["runtime_ac_post_merge"]
    error_class = f"OSError/{errno.errorcode[code]}"
    diagnostic = f"owner/repo#1: {error}"
    assert exit_code == 1, (post, receipts())
    assert post["error_classes"] == {error_class: 1}
    if stage == "wrapped-verification":
        diagnostic = f"owner/repo#1: {cleanup} (caused by {error})"
    assert post["errors"] == [diagnostic]
    assert f"post-merge recheck hit resource exhaustion ({error_class} 1)" in printed.err
    stored = receipts()
    if stage == "cleanup":
        assert post["cleanup_errors"] == [diagnostic]
        assert post["rechecked"] == 1
        (receipt,) = stored
        assert receipt["result"] == "PASS"
        assert receipt["cleanup_error"] == str(error)
        assert receipt["delivery_complete"] is True
    else:
        assert post["rechecked"] == 0
        assert stored == []
        assert list(recheck.glob("post-merge-*.txt")) == []

    failing = False
    assert durability_sweep.main([]) == 0
    assert checkouts == [("owner/repo#1", sha)] * (1 if stage == "cleanup" else 2)
    (receipt,) = receipts()
    assert receipt["result"] == "PASS"


def test_a_drained_recheck_prints_errors_zero_and_exits_zero(recheck, monkeypatch):
    """Latched-gate question 4: the drained rendering, reached by construction, compared by ==."""
    res = _sweep(recheck, lambda args, **_kw: _merged(int(args[3])))
    post = res["runtime_ac_post_merge"]
    assert (post["attempted"], post["deferred"], len(post["errors"])) == (5, 5, 0)
    drained = (
        "; review-followup backfill fully drained, re-read 0 "
        "(broke_later 0, confirmed 0, closed 0, waiting 0, unread 0, role runs 0)"
    )
    assert res["line"].endswith(
        # The fixture's budget is 0, so the five owed rechecks have no drain, and since
        # 2026-12-14 the line says so beside `deferred` instead of leaving a bare 5.
        "; post-merge rechecked 0 of budget 0, deferred 5 (drainable 0: budget 0 runs no recheck)"
        f", errors 0 of 5 attempted{drained}; pending 0, fully drained"
    ), res["line"]
    assert durability_sweep.post_merge_alarm(post) is None
    monkeypatch.setattr(durability_sweep, "sweep_durability", lambda **_kw: res)
    assert durability_sweep.main([]) == 0


def test_a_recheck_that_did_not_run_says_so_and_never_reads_as_zero(recheck, monkeypatch):
    monkeypatch.delenv("ORCH_RUN_RUNTIME_AC")
    res = _sweep(recheck, lambda *_a, **_kw: pytest.fail("an off recheck calls nothing"))
    assert "; post-merge recheck off (ORCH_RUN_RUNTIME_AC is not 1);" in res["line"], res["line"]
    assert "errors 0" not in res["line"]
    dry = durability_sweep._post_merge_rechecks(dry_run=True, gh=None, now=NOW, spec_dir=recheck)
    assert durability_sweep.post_merge_line(dry) == "post-merge recheck off (dry run)"


def test_a_pr_that_does_not_close_its_source_issue_is_unbound_not_an_error(recheck, monkeypatch):
    """A PR that says "Refs #N" is refused by design every run; it is never an error (2026-12-14:
    65 of 65 errors were these, the same specs each day)."""

    def gh(args, **_kw):
        number = int(args[3])
        return {**_merged(number)[0], "closingIssuesReferences": []}, None

    res = _sweep(recheck, gh)
    post = res["runtime_ac_post_merge"]
    assert post["errors"] == [] and post["error_classes"] == {}
    assert sorted(post["unbound"]) == [durability_sweep.UNBOUND_NOT_CLOSED]
    assert len(post["unbound"][durability_sweep.UNBOUND_NOT_CLOSED]) == CANDIDATES
    drained = (
        "; review-followup backfill fully drained, re-read 0 "
        "(broke_later 0, confirmed 0, closed 0, waiting 0, unread 0, role runs 0)"
    )
    assert res["line"].endswith(
        "; post-merge rechecked 0 of budget 0, deferred 0, errors 0 of 5 attempted, "
        f"unbound 5 (pr does not close its source issue 5){drained}; pending 0, fully drained"
    ), res["line"]
    assert durability_sweep.post_merge_alarm(post) is None
    monkeypatch.setattr(durability_sweep, "_gh_answer", gh)
    assert durability_sweep.main([]) == 0


def test_a_spec_bound_to_its_own_pr_is_unbound_without_a_github_call(recheck):
    for path in recheck.glob("*.json"):
        spec = json.loads(path.read_text(encoding="utf-8"))
        spec["verification"]["source_issue"] = spec["verification"]["target"]
        path.write_text(json.dumps(spec), encoding="utf-8")
    res = _sweep(recheck, lambda *_a, **_kw: pytest.fail("a self-bound spec needs no PR read"))
    post = res["runtime_ac_post_merge"]
    assert post["errors"] == []
    assert {k: len(v) for k, v in post["unbound"].items()} == {
        durability_sweep.UNBOUND_SELF: CANDIDATES
    }
    assert "unbound 5 (source issue is the pr itself 5)" in res["line"], res["line"]


def test_unbound_reasons_print_largest_first():
    post = {
        "rechecked": 0,
        "errors": [],
        "attempted": 4,
        "deferred": 0,
        "budget": 1,
        "off": None,
        "unbound": {"b reason": ["o/r#1"], "a reason": ["o/r#2", "o/r#3"], "c reason": ["o/r#4"]},
    }
    assert durability_sweep.post_merge_line(post) == (
        "post-merge rechecked 0 of budget 1, deferred 0, errors 0 of 4 attempted, "
        "unbound 4 (a reason 2, b reason 1, c reason 1)"
    )


@pytest.mark.parametrize(
    ("classes", "attempted", "fails"),
    [
        ({"RuntimeError": 3}, 4, True),  # 3 > half of 4
        ({"RuntimeError": 3}, 6, False),  # 3 is not more than half of 6
        ({"RuntimeError": 2}, 2, False),  # below POST_MERGE_ERROR_MIN
        ({"RuntimeError": 2, "ValueError": 9}, 3, False),  # spec defects never count
        ({"OSError/ENOSPC": 1}, 1230, True),  # any resource exhaustion fails
        ({"FileNotFoundError/ENOENT": 1}, 1, False),  # one missing file is one candidate
    ],
)
def test_the_bound(classes, attempted, fails):
    post = {"error_classes": classes, "attempted": attempted}
    assert (durability_sweep.post_merge_alarm(post) is not None) is fails


def test_error_class_names_the_errno():
    assert durability_sweep.post_merge_error_class(OSError(errno.EMFILE, "x")) == "OSError/EMFILE"
    assert durability_sweep.post_merge_error_class(ValueError("x")) == "ValueError"
    assert durability_sweep.post_merge_error_class(OSError("no errno")) == "OSError"


def test_cleanup_errors_and_timeout_reruns_print_beside_the_errors():
    """Main's two optional keys (#1828) reach the line only when they occurred."""
    base = {"rechecked": 2, "errors": [], "attempted": 2, "deferred": 0, "budget": 3, "off": None}
    assert durability_sweep.post_merge_line(base) == (
        "post-merge rechecked 2 of budget 3, deferred 0, errors 0 of 2 attempted"
    )
    both = dict(base, cleanup_errors=["owner/repo#2: timed out"], timeout_reruns=1)
    assert durability_sweep.post_merge_line(both) == (
        "post-merge rechecked 2 of budget 3, deferred 0, errors 0 of 2 attempted, "
        "cleanup errors 1, timeout reruns 1"
    )
    assert durability_sweep.post_merge_alarm(both) is None


# ---- 2026-12-14: the budget drains the OLDEST delivery first, and the line prints the drain ----
#
# THE DEFECT. Candidates were walked in (repo, PR) order, so with 12 slots a sweep and 539 owed
# (the sweep of 2026-12-14), the first repositories in the alphabet took every slot. Nine timed-out
# rechecks given a re-run on 2026-12-13 waited behind them, and the line printed `deferred 539`
# with nothing beside it to say whether that would ever drain.


def _deliveries(ages: dict[int, int | None]):
    """Brain runs for candidates owner/repo#n, delivered at NOW - age (None: no run row)."""
    for number, age in ages.items():
        if age is not None:
            feedback.record_run(
                f"run-{number}", f"owner/repo#{number}", "implementation", "codex", ts=NOW - age
            )
    return {("owner/repo", n): {f"run-{n}"} for n in ages}


def test_the_budget_goes_to_the_oldest_delivery(recheck, monkeypatch):
    """#5 was delivered first and #1 last: a budget of 2 rechecks #5 and #4, not #1 and #2."""
    candidates = _deliveries({1: 100, 2: 200, 3: 300, 4: 400, 5: 500})
    monkeypatch.setattr(durability_sweep, "_merged_verifier_candidates", lambda: candidates)
    monkeypatch.setenv(runtime_ac_gate.SHADOW_BUDGET_FLAG, "2")
    checkouts = []

    @contextmanager
    def checkout(target, _head):
        checkouts.append(target)
        raise RuntimeError("checkout refused")  # a runner-side tool_error: recorded, not posted
        yield  # pragma: no cover

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", checkout)

    def gh(args, **_kw):
        if args[1:3] == ["pr", "view"]:
            return _merged(int(args[3]))
        raise AssertionError(f"unexpected gh call: {args}")

    res = _sweep(recheck, gh)
    post = res["runtime_ac_post_merge"]
    assert checkouts == ["owner/repo#5", "owner/repo#4"]
    assert (post["rechecked"], post["deferred"]) == (2, 3)
    assert post["oldest_deferred_ts"] == NOW - 300  # #3, the oldest still owed
    assert (
        "deferred 3 (drainable 3 at 2 a sweep, 2 sweeps; oldest delivered 2026-09-21), "
        in res["line"]
    ), res["line"]


def test_a_candidate_without_a_run_time_goes_last_and_stays():
    """Unordered is still drained: no timestamp delays a candidate, never drops it."""
    queue = durability_sweep.post_merge_queue(
        {("b/repo", 1): {"x"}, ("a/repo", 9): {"y"}, ("a/repo", 2): {"z"}}
    )
    assert [key for key, _ts in queue] == [("a/repo", 2), ("a/repo", 9), ("b/repo", 1)]
    assert all(ts is None for _key, ts in queue)


def test_the_drain_segment_is_absent_when_nothing_is_owed():
    base = {"rechecked": 1, "errors": [], "attempted": 1, "deferred": 0, "budget": 12, "off": None}
    assert durability_sweep.post_merge_drain(base) == ""
    owed = dict(base, deferred=539, oldest_deferred_ts=NOW)
    assert durability_sweep.post_merge_drain(owed) == (
        " (drainable 539 at 12 a sweep, 45 sweeps; oldest delivered 2026-09-21)"
    )
