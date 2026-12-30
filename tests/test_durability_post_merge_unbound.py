"""A merged PR that does not close its spec's source issue is asked about once a week, not per sweep.

THE DEFECT (to 2026-12-15). `_post_merge_rechecks` refuses a candidate whose source issue is not
among the merged PR's closing references (a FAIL would reopen an issue the PR did not close), and
since #1857 counts it as `unbound`. The refusal wrote nothing, so every sweep asked GitHub the same
question again: 54 PRs in the 2026-12-14 tick run, whose issues GitHub shows closed by another PR or
by hand. A merged PR's closing references do not move.

These tests pin the drain of the record that replaces the repeat: it ages out, a changed binding is
read at once, a confirmed binding drops it, and the line says how many were skipped.
"""

from __future__ import annotations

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


NOW = 1_790_000_000
CANDIDATES = 3


@pytest.fixture
def recheck(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(durability_sweep, "_run_json", lambda *_a, **_kw: [])
    monkeypatch.setattr(durability_sweep, "_gh_throttle", lambda *_a: None)
    root = tmp_path / "specs"
    root.mkdir()
    for n in range(1, CANDIDATES + 1):
        _write_spec(root, n, n + 1000)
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


def _write_spec(root, number, issue):
    runtime_ac_gate.spec_path(f"owner/repo#{number}", spec_dir=root).write_text(
        json.dumps(
            {
                "verification": {
                    "target": f"owner/repo#{number}",
                    "source_issue": f"owner/repo#{issue}",
                }
            }
        )
    )


class Gh:
    """Counts `gh pr view` calls; `closes` maps PR number -> the issue numbers it closes."""

    def __init__(self, closes):
        self.closes = closes
        self.views = []

    def __call__(self, args, **_kw):
        number = int(args[3])
        self.views.append(number)
        return {
            "state": "MERGED",
            "mergeCommit": {"oid": f"{number:040x}"},
            "closingIssuesReferences": [{"number": n} for n in self.closes.get(number, [])],
        }, None


def _run(root, gh, now):
    return durability_sweep._post_merge_rechecks(dry_run=False, gh=gh, now=now, spec_dir=root)


def test_an_unbound_pr_is_asked_once_then_skipped_until_its_entry_ages(recheck):
    gh = Gh({})  # no PR closes its source issue
    not_closed = durability_sweep.UNBOUND_NOT_CLOSED
    first = _run(recheck, gh, NOW)
    assert gh.views == [1, 2, 3]
    assert (first["errors"], len(first["unbound"][not_closed])) == ([], 3)
    assert "unbound_from_record" not in first

    gh.views.clear()
    second = _run(recheck, gh, NOW + 3600)
    assert gh.views == []  # nothing was asked again
    # Counted exactly as a read refusal is, so the line's unbound total does not move.
    assert (second["errors"], len(second["unbound"][not_closed])) == ([], 3)
    assert second["unbound_from_record"] == 3
    line = durability_sweep.post_merge_line(second)
    assert line.endswith(
        ", unbound 3 (pr does not close its source issue 3), 3 unbound from record "
        "(re-read after 7 d)"
    ), line

    # The drain: an entry as old as the re-read horizon is read again.
    gh.views.clear()
    third = _run(recheck, gh, NOW + durability_sweep.POST_MERGE_UNBOUND_RECHECK_S)
    assert gh.views == [1, 2, 3]
    assert "unbound_from_record" not in third


def test_a_changed_binding_is_read_at_once_and_a_confirmed_one_drops_its_entry(recheck):
    gh = Gh({})
    _run(recheck, gh, NOW)
    _write_spec(recheck, 2, 9002)  # spec now names another issue, which PR 2 does close
    gh.closes = {2: [9002]}
    gh.views.clear()
    res = _run(recheck, gh, NOW + 60)
    assert gh.views == [2]
    assert res["unbound_from_record"] == 2
    assert res["deferred"] == 1  # confirmed, owed a recheck, zero budget
    stored = json.loads(durability_sweep._post_merge_unbound_path().read_text())
    assert sorted(stored) == ["owner/repo#1", "owner/repo#3"]


def test_a_fresh_entry_is_honoured_and_old_or_malformed_entries_are_forgotten(recheck):
    path = durability_sweep._post_merge_unbound_path()
    path.write_text(
        json.dumps(
            {
                "owner/repo#1": {"issue": "owner/repo#1001", "checked_at": NOW},
                "owner/repo#9": {
                    "issue": "owner/repo#1009",
                    "checked_at": NOW - durability_sweep.POST_MERGE_UNBOUND_FORGET_S,
                },
                "owner/repo#8": "malformed",
            }
        )
    )
    gh = Gh({1: [1001], 2: [1002], 3: [1003]})
    res = _run(recheck, gh, NOW + 60)
    assert gh.views == [2, 3]  # #1 skipped on its fresh entry
    assert res["unbound_from_record"] == 1
    assert durability_sweep._load_post_merge_unbound(NOW + 60) == {
        "owner/repo#1": {"issue": "owner/repo#1001", "checked_at": NOW}
    }


def test_an_unreadable_record_only_asks_github_again(recheck):
    durability_sweep._post_merge_unbound_path().write_text("{not json")
    gh = Gh({})
    _run(recheck, gh, NOW)
    assert gh.views == [1, 2, 3]
