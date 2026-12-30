"""A durability verdict never removes a merged PR from the post-merge runtime-AC recheck.

THE DEFECT (traced 2026-12-14). The recheck took its candidates from the verifier claims alone
(`_verifier_claims`). A non-keepalive run is a claim only while its note reads `PR #N merged`, and
the durability verdict REPLACES that note ("durability_sweep: held 7d; ..."). An issue target kept
its PR in the verdict's `; judged #N (...)` marker, but the claims never read that marker, and a
direct PR target carried no marker at all. So once a run was judged, its PR left the recheck for
good. Counter_Risk#1256 (run `remote:stranske/Counter_Risk#1256:cursor`) was one: its timed-out
`tool_error` receipt could never get the re-run #1828 added. On 2026-12-16 the live Brain held 52
merged verifier PRs with a spec and no receipt that no sweep could reach, and 26 more with a
receipt.

THE RULE. The recheck's population is `post_merge_candidates()`: the claims, then the PR each merged
row is looked up by (`_state_lookup_target`). The claims are not touched, because they assign run
credit (`verifier_candidate_run_ids`, `_missing_verifier_runs`); a test below holds them fixed.
Every note the sweep writes keeps the PR the row's previous note named (`_keep_named_pr`), which
the unjudgeable close and the truncated and bare-reference re-checks used to drop.

No real API: gh is an injected fake that answers by argv; revert and fix reads find nothing.
"""

from __future__ import annotations

import datetime as dt
import json

import pytest

import backlog
import capabilities
import durability_sweep
import feedback
import provision
import runtime_ac_gate


@pytest.fixture(autouse=True)
def _runtime_ac_restored(monkeypatch):
    """These tests cover the check as it runs when restored; its retirement (2026-12-30) has its own
    file, test_runtime_ac_checks_retired.py."""
    monkeypatch.delitem(capabilities.DECLARED_RETIREMENTS, "runtime-ac-checks", raising=False)


NOW = 1_796_900_000  # 2026-12-10
DAY = 86400
SHA = "a" * 40


def _iso(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr(number: int, *, closes: int | None = None) -> dict:
    return {
        "number": number,
        "state": "MERGED",
        "mergedAt": _iso(NOW - 19 * DAY),
        "closedAt": _iso(NOW - 19 * DAY),
        "mergeCommit": {"oid": SHA},
        "baseRefName": "main",
        "headRefName": f"cursor/issue-{closes or number}",
        "title": "t",
        "files": [{"path": "src/app.py"}],
        "closingIssuesReferences": [{"number": closes}] if closes else [],
    }


class FakeGh:
    def __init__(self, prs):
        self.prs = prs

    def __call__(self, args, **_kw):
        if args[1:3] == ["pr", "view"]:
            number = int(args[3])
            if number in self.prs:
                return self.prs[number], None
            return None, f"GraphQL: Could not resolve to a PullRequest with the number of {number}."
        raise AssertionError(f"unexpected gh call: {args}")


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(durability_sweep, "_run_json", lambda args, **_kw: [])
    return tmp_path


def _merged_run(run_id, target, notes, *, source="orchestrator_remote"):
    feedback.record_run(
        run_id, target, "implement", "cursor", mode="remote", source=source, ts=NOW - 20 * DAY
    )
    feedback.record_outcome(
        run_id, adjudicated_verdict="PASS", merged=True, durability="pending", notes=notes
    )


def _notes(run_id):
    with feedback._conn() as c:
        return c.execute("SELECT notes FROM outcomes WHERE run_id=?", (run_id,)).fetchone()[0]


def _sweep(gh):
    return durability_sweep.sweep_durability(
        _gh=gh, _now=NOW, _verifier_fetch_fn=lambda _repo, _nums: {}
    )


def _claims():
    found, inherited = durability_sweep._verifier_claims()
    return {k: set(v) for k, v in found.items()}, {k: set(v) for k, v in inherited.items()}


# The Counter_Risk#1256 shape: a remote delegation whose target IS the PR it merged.
DIRECT = "remote:o/r#1256:cursor"
DIRECT_NOTE = "remote delegation's PR #1256 merged (cursor/issue-1253); attributed; pending sweep"
# A local run on the source issue whose note names the PR it delivered.
ISSUE = "local-issue-run"
ISSUE_NOTE = "local delegate PR #31 merged on the branch this run pushed (orchestrator/issue-30)"


def test_a_judged_direct_pr_target_stays_a_recheck_candidate(brain):
    _merged_run(DIRECT, "o/r#1256", DIRECT_NOTE)
    key = ("o/r", 1256)
    assert durability_sweep.post_merge_candidates()[key] == {DIRECT}
    res = _sweep(FakeGh({1256: _pr(1256, closes=1253)}))
    assert (res["judged"], res["durable"]) == (1, 1), res["line"]
    assert _notes(DIRECT).startswith("durability_sweep: held"), "the verdict did not run"
    # The verdict replaced the note: the claim is gone, exactly as before this change.
    assert key not in _claims()[0] and key not in _claims()[1]
    # ... and the recheck still reaches the PR, through the target the verdict was judged on.
    assert durability_sweep.post_merge_candidates()[key] == {DIRECT}


def test_a_judged_issue_target_stays_a_recheck_candidate_through_its_marker(brain):
    _merged_run(ISSUE, "o/r#30", ISSUE_NOTE, source="orchestrator_local")
    res = _sweep(FakeGh({31: _pr(31, closes=30)}))
    assert res["durable"] == 1, res["line"]
    assert "; judged #31 (named in the outcome notes)" in _notes(ISSUE)
    candidates = durability_sweep.post_merge_candidates()
    assert candidates[("o/r", 31)] == {ISSUE}
    assert ("o/r", 30) not in candidates, "the issue number is not the delivery"


def test_the_post_merge_recheck_attempts_a_judged_pr_with_a_spec(brain, monkeypatch):
    """End to end: the judged CR#1256 shape with a spec is attempted and owed, not invisible."""
    _merged_run(DIRECT, "o/r#1256", DIRECT_NOTE)
    gh = FakeGh({1256: _pr(1256, closes=1253)})
    _sweep(gh)
    root = brain / "specs"
    root.mkdir()
    runtime_ac_gate.spec_path("o/r#1256", spec_dir=root).write_text(
        json.dumps({"verification": {"target": "o/r#1256", "source_issue": "o/r#1253"}})
    )
    monkeypatch.setenv("ORCH_RUN_RUNTIME_AC", "1")
    monkeypatch.setenv(runtime_ac_gate.SHADOW_BUDGET_FLAG, "0")  # budget 0: owed, never run
    monkeypatch.setattr(backlog, "SUPPORTED_REPOS", ["o/r"])

    def no_execution(*_a, **_kw):
        raise AssertionError("a zero budget runs nothing")

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", no_execution)
    out = durability_sweep._post_merge_rechecks(dry_run=False, gh=gh, now=NOW, spec_dir=root)
    assert (out["attempted"], out["deferred"], out["errors"]) == (1, 1, []), out


def test_an_unjudgeable_close_keeps_the_pr_its_note_named(brain):
    _merged_run(ISSUE, "o/r#30", ISSUE_NOTE, source="orchestrator_local")
    run = next(r for r in durability_sweep._pending_merged_runs() if r["run_id"] == ISSUE)
    summary = {feedback.DURABILITY_UNJUDGEABLE: 0, "details": []}
    durability_sweep._close_unjudgeable(summary, run, "a reason", dry_run=False)
    assert _notes(ISSUE) == (
        "durability_sweep: unjudgeable: a reason; judged #31 (named in the outcome notes)"
    )
    assert ("o/r", 31) in durability_sweep.post_merge_candidates()


def test_a_close_keeps_the_pr_its_own_lookup_found_on_the_run_branch(brain):
    _merged_run(ISSUE, "o/r#30", "remote keepalive PR merged", source="orchestrator_local")
    run = next(r for r in durability_sweep._pending_merged_runs() if r["run_id"] == ISSUE)
    summary = {feedback.DURABILITY_UNJUDGEABLE: 0, "details": []}
    how = "the one merge on orchestrator/issue-30"
    durability_sweep._close_unjudgeable(summary, run, "r", dry_run=False, pr_number=31, how=how)
    assert _notes(ISSUE).endswith(f"; judged #31 ({how})")


X = "durability_sweep: x"
KEPT = "; judged #9 (named in the outcome notes)"


@pytest.mark.parametrize(
    ("target", "previous", "new", "kwargs", "expected"),
    [
        # The target is the PR: nothing to keep, whatever the caller passed.
        ("o/r#9", "remote PR #9 merged", X, {}, X),
        ("o/r#9", "", X, {"pr_number": 9}, X),
        ("o/r#8", "", X, {"pr_number": 9, "how": "direct PR target"}, X),
        # The previous note named it (a claim, or an earlier verdict's marker): kept.
        ("o/r#8", "PR #9 merged", X, {}, X + KEPT),
        ("o/r#8", "durability_sweep: y; judged #9 (h)", X, {}, X + KEPT),
        # The new note already carries it: not written twice.
        ("o/r#8", "PR #9 merged", X + "; judged #9 (h)", {}, X + "; judged #9 (h)"),
        # This write's own lookup found it: kept with the lookup's words.
        ("o/r#8", "", X, {"pr_number": 9, "how": "h"}, X + "; judged #9 (h)"),
        # Nothing named it and nothing found it: nothing invented.
        ("o/r#8", "remote keepalive PR merged", X, {}, X),
    ],
)
def test_keep_named_pr(target, previous, new, kwargs, expected):
    run = {"run_id": "r", "target": target, "notes": previous, "task_type": "implement"}
    assert durability_sweep._keep_named_pr(run, new, **kwargs) == expected


def test_the_marker_never_reads_as_a_merged_pr_claim():
    """Keeping the marker can never add a run to `_verifier_claims`, which assigns credit."""
    note = "durability_sweep: unjudgeable: r; judged #31 (named in the outcome notes)"
    assert durability_sweep._explicit_merged_pr_target("o/r#30", note) is None
    assert durability_sweep._judged_pr_target("o/r#30", note) == "o/r#31"


def test_recovered_prs_change_no_credit_reader(brain):
    """A claimed PR keeps exactly its claimants; a recovered PR only joins the recheck."""
    _merged_run("claim", "o/r#40", "local delegate PR #41 merged", source="orchestrator_local")
    _merged_run("judged-other", "o/r#41", "durability_sweep: held 9d; revert status: none")
    _merged_run(DIRECT, "o/r#1256", "durability_sweep: held 7d; revert status: none")
    before = _claims()
    refresh = durability_sweep._missing_verifier_runs()
    unique = durability_sweep.verifier_candidate_run_ids("o/r", 41)
    candidates = durability_sweep.post_merge_candidates()
    assert _claims() == before
    assert durability_sweep._missing_verifier_runs() == refresh
    assert durability_sweep.verifier_candidate_run_ids("o/r", 41) == unique == {"claim"}
    assert durability_sweep.verifier_candidate_run_ids("o/r", 1256) == set()
    assert candidates[("o/r", 41)] == {"claim"}, "a recovered run joined a claimed PR"
    assert candidates[("o/r", 1256)] == {DIRECT}


def test_the_bare_reference_recheck_keeps_an_issue_targets_pr(brain):
    """The re-check rebuilt the note from `classify_durability`'s words, so an issue target's
    marker, the only place its PR lived, went with the old note. Both the re-judged verdict and an
    unstated close keep it now."""
    from test_durability_fix_search_coverage import NOW as SEARCH_NOW
    from test_durability_fix_search_coverage import _row
    from test_durability_fix_search_coverage import _sweep as _sweep_with_fix_reads
    from test_durability_stated_repair import SIBLING_1534, SIBLING_1561, _search, _view

    for case in (SIBLING_1534, SIBLING_1561):
        repo, named, fix = case[:3]
        run_id = f"issue-{named}"
        feedback.record_run(
            run_id,
            f"{repo}#{named - 500}",
            "implement",
            "codex",
            mode="full",
            ts=SEARCH_NOW - 41 * DAY,
        )
        feedback.record_outcome(
            run_id,
            adjudicated_verdict="PASS",
            merged=True,
            durability="broke_later",
            notes=(
                f"durability_sweep: later fix PR #{fix} names this change; held 1d before that"
                f"; judged #{named} (named in the outcome notes)"
            ),
        )
        with feedback._conn() as c:
            c.execute(
                "UPDATE outcomes SET durability_checked_ts=? WHERE run_id=?",
                (SEARCH_NOW - 30 * DAY, run_id),
            )
    cases = (SIBLING_1534, SIBLING_1561)
    res = _sweep_with_fix_reads(
        _view(*cases, merged_at=SEARCH_NOW - 40 * DAY),
        _search(*cases, merged_at=SEARCH_NOW - 39 * DAY),
    )
    assert (res["restated"]["durable"], res["restated"]["closed"]) == (1, 1), res["line"]
    durable, _class, notes = _row("issue-1561")
    assert durable == "durable" and "was broke_later on a bare reference" in notes, notes
    assert notes.endswith("; judged #1561 (named in the outcome notes)"), notes
    closed, _class, notes = _row("issue-1534")
    assert closed == feedback.DURABILITY_UNJUDGEABLE, notes
    assert notes.endswith("; judged #1534 (named in the outcome notes)"), notes
    tpp = SIBLING_1534[0].lower()
    candidates = durability_sweep.post_merge_candidates()
    assert candidates[(tpp, 1561)] == {"issue-1561"} and candidates[(tpp, 1534)] == {"issue-1534"}
