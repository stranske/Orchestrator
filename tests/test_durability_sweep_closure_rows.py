"""closer-core closure rows are judged by the durability sweep, never stamped `durable` at record time.

THE CONSTANT (measured 2026-12-10). closer_core.record_outcomes wrote `durability='durable'` on every
`issue_closure` row it recorded (738 of 738 in the Brain), with `merged` unset, so this sweep, which
selected `merged=1` rows only, never judged one. The value-chain monitor's closer-core and
opener-core success counts and feature goal G1 read that label as truth.

THE RULE. closer-core leaves the label pending once the installed sweep carries `CLOSURE_NOTE_RE`.
The sweep selects a pending closure row by `feedback.CLOSURE_RUN_PREFIX` with `merged` unset, reads
the PR the note names ("closer-core <disposition> (closed by <who>); PR #N"), and judges it: a merge
by the same classifier as any merge, a PR closed unmerged as `abandoned`. `merged` stays unset, so
the closure never counts the PR a second time in merged-run readers or joins the verifier's PR
claims. `capability_effectiveness._classify` calls a pending closure row `awaiting_sweep` exactly
when the sweep selects it.

No real API: gh is an injected fake that answers by argv; revert and fix searches are stubbed.
"""

from __future__ import annotations

import datetime as dt

import pytest

import capability_effectiveness
import durability_sweep
import feedback

NOW = 1_796_900_000  # 2026-12-10
DAY = 86400


def _iso(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pr(number: int, *, merged_at: int | None, state: str = "MERGED") -> dict:
    return {
        "number": number,
        "state": state,
        "mergedAt": _iso(merged_at) if merged_at else None,
        "closedAt": _iso(merged_at or NOW - 20 * DAY),
        "mergeCommit": {"oid": f"sha{number}"} if merged_at else None,
        "baseRefName": "main",
        "headRefName": f"codex/issue-{number - 1}",
        "title": "t",
        "files": [{"path": "src/app.py"}],
    }


class FakeGh:
    def __init__(self, prs):
        self.prs = prs
        self.calls: list[list[str]] = []

    def __call__(self, args, **_kw):
        self.calls.append(args)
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


def _closure(run_id, issue, pr, *, disposition="met", durability=None, ts=NOW - 20 * DAY):
    """Exactly what closer_core.record_outcomes writes, with the label left pending."""
    feedback.record_run(
        run_id,
        issue,
        "issue_closure",
        "orchestrator",
        mode="deterministic",
        source="orchestrator_local",
        ts=ts,
        rationale=f"closer-core disposition {disposition}: rule",
    )
    feedback.record_outcome(
        run_id,
        adjudicated_verdict="PASS" if disposition == "met" else "CONCERNS",
        durability=durability,
        notes=f"closer-core {disposition} (closed by lane); PR #{pr}",
    )


def _sweep(gh):
    return durability_sweep.sweep_durability(
        _gh=gh, _now=NOW, _verifier_fetch_fn=lambda _repo, _nums: {}
    )


def _outcome(run_id):
    with feedback._conn() as c:
        return c.execute(
            "SELECT durability, merged, failure_class, notes FROM outcomes WHERE run_id=?",
            (run_id,),
        ).fetchone()


def _pending_ids():
    return {r["run_id"] for r in durability_sweep._pending_merged_runs()}


def _classified(run_id):
    durability, merged, failure_class, _notes = _outcome(run_id)
    return capability_effectiveness._classify(
        {
            "run_id": run_id,
            "adjudicated_verdict": "PASS",
            "verifier_verdict": None,
            "durability": durability,
            "merged": merged,
            "failure_class": failure_class,
            "delivery_eligibility": "unknown",
        }
    )


def test_closure_note_format_is_the_one_closer_core_writes():
    note = "closer-core met (closed by github); PR #2020"
    assert durability_sweep.CLOSURE_NOTE_RE.match(note).group("num") == "2020"
    assert not durability_sweep.CLOSURE_NOTE_RE.match("remote keepalive PR #2020 merged")


def test_merged_closure_is_judged_by_the_sweep_from_the_pr_its_note_names(brain):
    _closure("closer-core:a", "o/r#2019", 2020)
    assert "closer-core:a" in _pending_ids()
    assert _classified("closer-core:a") == "awaiting_sweep"
    gh = FakeGh({2020: _pr(2020, merged_at=NOW - 19 * DAY)})
    res = _sweep(gh)
    assert (res["checked"], res["judged"], res["durable"]) == (1, 1, 1), res["line"]
    assert gh.calls[0][:4] == ["gh", "pr", "view", "2020"], "the issue number was looked up"
    durability, merged, failure_class, notes = _outcome("closer-core:a")
    assert durability == "durable" and failure_class is None
    assert notes.startswith("durability_sweep:"), "the label was not written by the sweep"
    assert "judged #2020 (named in the outcome notes)" in notes
    assert merged is None, "a closure row must not count the PR's merge a second time"
    assert _classified("closer-core:a") == "terminal"
    assert "closer-core:a" not in _pending_ids()


def test_closure_whose_pr_closed_unmerged_is_abandoned_not_unjudgeable(brain):
    _closure("closer-core:b", "o/r#30", 31, disposition="obsolete")
    gh = FakeGh({31: _pr(31, merged_at=None, state="CLOSED")})
    res = _sweep(gh)
    assert (res["judged"], res["abandoned"], res[feedback.DURABILITY_UNJUDGEABLE]) == (1, 1, 0)
    durability, merged, failure_class, notes = _outcome("closer-core:b")
    assert (durability, merged, failure_class) == ("abandoned", None, None)
    assert notes.startswith("durability_sweep: closure's PR #31 closed without merging")


def test_young_closure_merge_waits_out_the_grace_window(brain):
    _closure("closer-core:c", "o/r#40", 41, ts=NOW - 2 * DAY)
    res = _sweep(FakeGh({41: _pr(41, merged_at=NOW - 2 * DAY)}))
    assert (res["judged"], res["drains"]["grace"], res["undrainable"]) == (0, 1, 0), res["line"]
    assert _outcome("closer-core:c")[0] == "pending"
    assert _outcome("closer-core:c")[3].startswith("closer-core met"), "the PR reference was lost"


def test_rows_already_labelled_or_written_by_another_closer_are_not_selected(brain):
    _closure("closer-core:legacy", "o/r#50", 51, durability="durable")  # the pre-fix constant
    feedback.record_run(
        "supervisor-close:x", "o/r#60", "issue_closure", "orchestrator", mode="deterministic"
    )
    feedback.record_outcome("supervisor-close:x", adjudicated_verdict="PASS", notes="merge=abc")
    assert _pending_ids() == set()
    assert _classified("supervisor-close:x") == "open"


def test_closure_rows_never_join_the_verifier_pr_claims(brain):
    _closure("closer-core:d", "o/r#70", 71)
    found, inherited = durability_sweep._verifier_claims()
    assert ("o/r", 71) not in found and ("o/r", 71) not in inherited
