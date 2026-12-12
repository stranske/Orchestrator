"""FAIL truth counts only a failure visible at merge time (owner decision, 2026-12-10).

A durability FAIL grades the adjudicator only when the PR that states it repairs the merge changes
lines the merge wrote. Real git repositories, real blame: the rule is a fact about history.
"""

from __future__ import annotations

import sqlite3
import subprocess

import pytest

import adjudicator_live as live

SHA = "a" * 40


def _git(repo, *args):
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t", *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return out.stdout.strip()


def _commit(repo, text, message):
    (repo / "f.py").write_text(text)
    _git(repo, "add", "f.py")
    _git(repo, "commit", "-qm", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def history(tmp_path):
    """base (lines a..e) -> reviewed squash merge (rewrites c, appends f) -> repairs on top."""
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "a\nb\nc\nd\ne\n", "base")
    reviewed = _commit(repo, "a\nb\nC\nd\ne\nf\n", "reviewed squash merge")
    return repo, reviewed


def test_repair_of_a_line_the_merge_wrote_is_visible(history):
    repo, reviewed = history
    repair = _commit(repo, "a\nb\nC2\nd\ne\nf\n", "repair rewrites C")
    result = live.repair_touches_reviewed_lines(repo, reviewed, repair)
    assert result["visible"] is True and result["hits"] == ["f.py:3"]


def test_repair_of_lines_the_merge_never_wrote_is_not_visible(history):
    repo, reviewed = history
    repair = _commit(repo, "A\nb\nC\nd\ne\nf\n", "repair rewrites a")
    result = live.repair_touches_reviewed_lines(repo, reviewed, repair)
    assert result["visible"] is False and result["lines_checked"] == 1


def test_an_insertion_beside_a_line_the_merge_wrote_is_visible(history):
    repo, reviewed = history
    repair = _commit(repo, "a\nb\nC\nd\ne\nf\ng\n", "repair appends after f")
    assert live.repair_touches_reviewed_lines(repo, reviewed, repair)["visible"] is True


def test_a_merge_commit_counts_the_commits_it_brought_in(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, "a\nb\nc\n", "base")
    _git(repo, "checkout", "-qb", "feature")
    _commit(repo, "a\nB\nc\n", "feature rewrites b")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "a\nb\nc\nz\n", "main moves on")
    _git(repo, "merge", "-q", "--no-ff", "-m", "merge feature", "feature")
    reviewed = _git(repo, "rev-parse", "HEAD")
    repair = _commit(repo, "a\nB2\nc\nz\n", "repair rewrites B")
    # Blame names the feature commit, not the merge commit: it must still count as the reviewed PR's.
    assert live.repair_touches_reviewed_lines(repo, reviewed, repair)["visible"] is True


def _row(visibility=None, decision="uphold_blocker"):
    row = {
        "run_id": "r1",
        "target": "o/r#1",
        "decision": decision,
        "later_truth": "FAIL",
        "packet": {"ground_truth_evidence": {"merge_sha": SHA}},
        "certification": {"status": "certified"},
    }
    if visibility is not None:
        row["fail_visibility"] = visibility
    return row


@pytest.fixture
def no_db(monkeypatch):
    monkeypatch.setattr(live.retro, "_refresh_saved_verdicts", lambda rows, db=None: None)
    monkeypatch.setattr(live, "acceptance_truths", lambda shas, db=None: {})
    monkeypatch.setattr(live, "scaffold_only_merge", lambda row: False)


# The visible-at-merge label (owner, 2026-12-10), selected explicitly since `named` became the default.
VISIBLE = {"ORCH_ADJUDICATOR_TRUTH": "visible"}


@pytest.mark.parametrize(
    "visibility, env, expected",
    [
        ({"visible": True}, VISIBLE, "FAIL"),
        ({"visible": False}, VISIBLE, None),
        ({"unknown": "gh down"}, VISIBLE, None),
        (None, VISIBLE, None),
        ({"visible": False}, {"ORCH_ADJUDICATOR_TRUTH": "acceptance"}, "FAIL"),
        (None, {"ORCH_ADJUDICATOR_TRUTH": "acceptance"}, "FAIL"),
    ],
)
def test_durability_fail_is_graded_only_when_visible(no_db, visibility, env, expected):
    rows = [_row(visibility)]
    live.refresh_truth(rows, env=env)
    assert rows[0]["later_truth"] == expected
    assert rows[0]["durability_truth"] == "FAIL"
    assert (rows[0].get("truth_basis") == live.DURABILITY_FAIL_TRUTH_BASIS) is (expected == "FAIL")


def test_runtime_ac_fail_is_visible_by_construction(monkeypatch, no_db):
    monkeypatch.setattr(
        live, "acceptance_truths", lambda shas, db=None: {SHA: {"truth": "FAIL", "event_id": 1}}
    )
    rows = [_row({"visible": False})]
    live.refresh_truth(rows, env=VISIBLE)
    assert rows[0]["later_truth"] == "FAIL"
    assert rows[0]["truth_basis"] == live.ACCEPTANCE_TRUTH_BASIS


def test_the_visible_mode_is_one_switch_away_and_the_switch_goes_back():
    # The default moved to `named` on 2026-12-11 (test_adjudicator_named_truth.py).
    assert live.truth_mode(VISIBLE) == live.VISIBLE_TRUTH_MODE
    assert live.truth_mode({"ORCH_ADJUDICATOR_TRUTH": "acceptance"}) == "acceptance"
    assert live.truth_mode({"ORCH_ADJUDICATOR_TRUTH": "durability"}) == "durability"


@pytest.fixture
def outcomes(tmp_path):
    db = tmp_path / "brain.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE outcomes (run_id TEXT, durability TEXT, notes TEXT)")
    return db


def _outcome(db, durability, notes):
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO outcomes VALUES ('r1', ?, ?)", (durability, notes))


def test_resolver_follows_the_stated_repair(outcomes, history):
    repo, reviewed = history
    repair = _commit(repo, "a\nb\nC2\nd\ne\nf\n", "repair")
    _outcome(
        outcomes,
        "broke_later",
        'durability_sweep: later fix PR #7 states it repairs this change: "x"',
    )
    row = _row()
    row["packet"]["ground_truth_evidence"]["merge_sha"] = reviewed
    asked = []
    live.resolve_fail_visibility(
        [row],
        outcomes,
        repair_merge_sha=lambda repo_name, n: asked.append((repo_name, n)) or repair,
        clone_for=lambda name: repo,
    )
    assert asked == [("o/r", 7)]
    assert row["fail_visibility"]["visible"] is True and row["fail_visibility"]["repair_pr"] == 7
    # A settled answer is never re-read.
    live.resolve_fail_visibility(
        [row],
        outcomes,
        repair_merge_sha=lambda *_: pytest.fail("re-read"),
        clone_for=lambda _: repo,
    )


def test_resolver_unknown_is_retried_and_other_classes_are_not_visible(outcomes):
    _outcome(
        outcomes, "broke_later", "later fix PR #7 mentions this change without stating a repair"
    )
    row = _row()
    live.resolve_fail_visibility([row], outcomes, repair_merge_sha=lambda *_: None, clone_for=str)
    assert "visible" not in row["fail_visibility"] and "unknown" in row["fail_visibility"]
    with sqlite3.connect(outcomes) as conn:
        conn.execute("UPDATE outcomes SET durability='reverted'")
    live.resolve_fail_visibility([row], outcomes, repair_merge_sha=lambda *_: None, clone_for=str)
    assert row["fail_visibility"]["visible"] is False


def test_summary_names_the_fails_left_out(no_db):
    rows = [_row({"visible": False}), _row({"unknown": "x"}), _row({"visible": True})]
    live.refresh_truth(rows, env=VISIBLE)
    summary = live.live_summary(rows)
    assert summary["graded_truth_fail"] == 1
    assert summary["fail_not_visible"] == 1 and summary["fail_visibility_unknown"] == 1
