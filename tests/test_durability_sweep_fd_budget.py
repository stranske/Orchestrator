"""The durability sweep's open-file count does not grow with the rows it reads.

THE DEFECT (2026-10-30 .. 2026-12-12). Every Brain connection the sweep opened stayed open until a
cycle-collector pass (`feedback._conn`, fixed in #1768), so the open-file count grew with the rows
a run read, against the launchd tick's 256-file limit. It surfaced in two places:

- the POST-MERGE RECHECK loop opens a lock file, a `gh` pipe and a Brain connection per candidate.
  Its `except Exception` turned each `[Errno 24] Too many open files` into one entry of
  `runtime_ac_post_merge.errors` and the run still exited 0: 229 candidates on 2026-10-30, 227 on
  11-05, 87 on 12-09 and 160 on 12-10 were never rechecked, and nothing alerted;
- the JUDGING loop opens a `gh` pipe and Brain connections per pending row. Once the backlog grew,
  the tick runs of 2026-12-12 06:40Z, 13:40Z and 20:40Z died there, in `subprocess`'s `os.pipe()`.

`test_brain_conn_lifecycle` pins `_conn` itself. These tests pin the SWEEP: each runs one loop over
far more rows than the open-file limit they set, with the cycle collector off, so any handle a row
keeps (a connection, a pipe, a lock file, a log) fails the run instead of waiting for a GC pass.
"""

from __future__ import annotations

import datetime as dt
import gc
import json
import os
import resource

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


NOW = 1_790_000_000  # 2026-09-21T14:13:20Z
DAY = 86400
ROWS = 150  # several times the headroom below, so one handle per row cannot fit
HEADROOM = 40


def _open_files() -> int:
    return len(os.listdir("/dev/fd"))


@pytest.fixture
def small_fd_limit():
    """Cap open files just above what is open now, with the cycle collector off."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    gc.collect()
    gc.disable()  # the collector is what used to free leaked connections, late
    resource.setrlimit(resource.RLIMIT_NOFILE, (min(_open_files() + HEADROOM, hard), hard))
    try:
        yield
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))
        gc.enable()


@pytest.fixture
def brain(monkeypatch, tmp_path):
    monkeypatch.setattr(feedback, "DB_PATH", tmp_path / "brain.db")
    monkeypatch.setenv("ORCH_STATE_DIR", str(tmp_path))
    # Revert and fix searches answer "nothing found, search complete".
    monkeypatch.setattr(durability_sweep, "_run_json", lambda *_a, **_kw: [])
    monkeypatch.setattr(durability_sweep, "_gh_throttle", lambda *_a: None)
    return tmp_path


def _iso(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_judging_many_rows_keeps_the_open_file_count_flat(brain, monkeypatch, small_fd_limit):
    monkeypatch.delenv("ORCH_RUN_RUNTIME_AC", raising=False)  # this test is the judging loop
    for n in range(1, ROWS + 1):
        feedback.record_run(f"run-{n}", f"o/r#{n}", "implement", "codex", mode="remote")
        feedback.record_outcome(
            f"run-{n}", adjudicated_verdict="PASS", merged=True, durability="pending"
        )

    def gh(args, **_kw):
        if args[1:3] == ["pr", "view"]:
            number = int(args[3])
            return {
                "number": number,
                "state": "MERGED",
                "mergedAt": _iso(NOW - 20 * DAY),
                "mergeCommit": {"oid": f"{number:040x}"},
                "baseRefName": "main",
                "headRefName": f"head-{number}",
                "files": [{"path": "src/app.py"}],
            }, None
        raise AssertionError(f"unexpected gh call: {args}")

    before = _open_files()
    res = durability_sweep.sweep_durability(
        _gh=gh, _now=NOW, _verifier_fetch_fn=lambda _repo, _nums: {}
    )
    assert (res["checked"], res["judged"], res["durable"]) == (ROWS, ROWS, ROWS)
    assert _open_files() <= before


def test_post_merge_rechecks_keep_the_open_file_count_flat(brain, monkeypatch, small_fd_limit):
    """Each candidate reaches its Brain read; a zero budget stops it before any execution."""
    root = brain / "specs"
    root.mkdir()
    for n in range(1, ROWS + 1):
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
        lambda: {("owner/repo", n): {"fixture"} for n in range(1, ROWS + 1)},
    )

    def no_execution(*_a, **_kw):
        raise AssertionError("a zero budget runs nothing")

    monkeypatch.setattr(provision, "temporary_exact_head_worktree", no_execution)

    def gh(args, **_kw):
        if args[1:3] == ["pr", "view"]:
            number = int(args[3])
            return {
                "state": "MERGED",
                "mergeCommit": {"oid": f"{number:040x}"},
                "closingIssuesReferences": [{"number": number + 1000}],
            }, None
        raise AssertionError(f"unexpected gh call: {args}")

    before = _open_files()
    summary = durability_sweep._post_merge_rechecks(dry_run=False, gh=gh, now=NOW, spec_dir=root)
    assert (summary["rechecked"], summary["errors"], summary["error_classes"]) == (0, [], {})
    assert (summary["attempted"], summary["deferred"], summary["budget"]) == (ROWS, ROWS, 0)
    assert _open_files() <= before
